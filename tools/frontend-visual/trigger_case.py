#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读的事件 → 前后快照映射（不截图、不启动浏览器）。

用法（服务器上）：
    python3 tools/frontend-visual/trigger_case.py \
      --event-id web:chat:20261126T112104Z-2e5c5eda \
      --events-dir /var/lib/deepseek-webwatch/events \
      --snapshots-root /var/lib/deepseek-webwatch/bundle-vault/snapshots

为什么可以精确映射：旧链路事件 id 是 web:<来源>:<快照时间戳>-<事件哈希>，
快照目录名是 <快照时间戳>-<提交号>。两者时间戳逐字相同，所以「事件 → 改动后快照」
是直接命中，不需要按时间就近猜；同一来源按名称排序后的前一个目录就是改动前快照。
映射结果还会和事件里的提交号（payload.commit_id / changes 里的 old、new）核对。

本工具只回答「这条事件对应哪两个快照、该用哪个用例」，不判断页面是否真的可见变化；
能不能截出差异要跑 visual_case.py 才知道。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

EVENT_ID_RE = re.compile(r"^web:(?P<source>[a-z]+):(?P<ts>\d{8}T\d{6}Z)-(?P<hash>[0-9a-f]+)$")
SNAPSHOT_RE = re.compile(r"^(?P<ts>\d{8}T\d{6}Z)-(?P<commit>[0-9a-zA-Z]+)$")

# 来源 → 截图用例。只有这里列出的来源才自动给出可执行的对照命令。
CASE_BY_SOURCE = {
    "chat": {"case": "chat-home", "mode": "scenario", "scenario": "chat-home"},
    "platform": {"case": "platform-home", "mode": "scenario", "scenario": "platform-home"},
    "harness": {"case": "harness-home", "mode": "static", "scenario": ""},
    "homepage": {"case": "homepage", "mode": "static", "scenario": ""},
    "docs": {"case": "docs-page", "mode": "static", "scenario": ""},
}

STATE_EXACT = "mapped_exact"
STATE_UNVERIFIED = "mapped_unverified"
STATE_COMMIT_MISMATCH = "mapped_commit_mismatch"
STATE_MISSING_AFTER = "missing_after_snapshot"
STATE_MISSING_BEFORE = "missing_before_snapshot"
STATE_UNSUPPORTED = "unsupported_event_id"
STATE_NO_SNAPSHOTS = "no_snapshot_dir"


def parse_event_id(event_id: str) -> dict | None:
    """拆出旧链路事件 id 的来源、快照时间戳和事件哈希；不认识的 id 返回 None。"""
    match = EVENT_ID_RE.match((event_id or "").strip())
    if not match:
        return None
    return match.groupdict()


def list_snapshots(snapshots_root: Path, source: str) -> list[Path]:
    """按名称升序列出某个来源的快照目录（忽略非快照目录）。"""
    base = Path(snapshots_root) / source
    if not base.is_dir():
        return []
    items = []
    for child in base.iterdir():
        if child.is_dir() and SNAPSHOT_RE.match(child.name):
            items.append(child)
    return sorted(items, key=lambda p: p.name)


def _commit_of(snapshot: Path) -> str:
    match = SNAPSHOT_RE.match(snapshot.name)
    return match.group("commit") if match else ""


def _payload_of(event: dict) -> dict:
    payload = event.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = {}
    return payload if isinstance(payload, dict) else {}


def event_commits(event: dict) -> dict:
    """从事件里取「改动前 / 改动后」提交号；取不到就留空，不猜。"""
    payload = _payload_of(event)
    new = str(payload.get("commit_id") or "").strip()
    old = ""
    for change in payload.get("changes") or []:
        if not isinstance(change, dict) or change.get("kind") != "commit":
            continue
        old = str(change.get("old") or "").strip() or old
        new = str(change.get("new") or "").strip() or new
    return {"old": old, "new": new}


def visible_change_count(event: dict) -> int:
    analysis = _payload_of(event).get("analysis") or {}
    changes = analysis.get("visible_changes")
    return len(changes) if isinstance(changes, list) else 0


def map_event(event: dict, snapshots_root: Path) -> dict:
    """把一条事件映射成「改动前 / 改动后快照 + 用例」。不读写业务数据。"""
    event_id = str(event.get("id") or "")
    parsed = parse_event_id(event_id)
    result = {
        "event_id": event_id,
        "source": str(event.get("source") or ""),
        "title": str(event.get("title") or ""),
        "level": event.get("level"),
        "changed_at": str(event.get("changed_at") or ""),
        "visible_change_count": visible_change_count(event),
        "state": STATE_UNSUPPORTED,
        "before": None,
        "after": None,
        "commits": {"old": "", "new": "", "match": False},
        "case": None,
        "gap_hours": 0.0,
        "suggested_command": "",
    }
    if not parsed:
        result["reason"] = "只支持旧链路 web:<来源>:<时间戳>-<哈希> 形式的事件 id"
        return result

    source = parsed["source"]
    result["source"] = source
    snapshots = list_snapshots(snapshots_root, source)
    if not snapshots:
        result["state"] = STATE_NO_SNAPSHOTS
        result["reason"] = "快照根目录下没有 %s 来源的快照：%s" % (source, Path(snapshots_root) / source)
        return result

    after = next((p for p in snapshots if p.name.startswith(parsed["ts"] + "-")), None)
    if after is None:
        result["state"] = STATE_MISSING_AFTER
        result["reason"] = "没有时间戳为 %s 的快照；已有 %d 个" % (parsed["ts"], len(snapshots))
        return result
    index = snapshots.index(after)
    before = snapshots[index - 1] if index > 0 else None
    if before is None:
        result["state"] = STATE_MISSING_BEFORE
        result["reason"] = "该来源最早的一条快照就是 %s，没有改动前快照" % after.name
        result["after"] = {"snapshot": after.name, "path": str(after), "commit": _commit_of(after)}
        return result

    commits = event_commits(event)
    after_commit, before_commit = _commit_of(after), _commit_of(before)
    matched = bool(commits["new"]) and commits["new"] == after_commit
    old_matched = bool(commits["old"]) and commits["old"] == before_commit
    result["before"] = {"snapshot": before.name, "path": str(before), "commit": before_commit}
    result["after"] = {"snapshot": after.name, "path": str(after), "commit": after_commit}
    result["commits"] = {
        "old": commits["old"],
        "new": commits["new"],
        "match": matched,
        "before_match": old_matched,
    }
    if not commits["new"]:
        result["state"] = STATE_UNVERIFIED
        result["reason"] = "事件里没有提交号，快照只能按时间戳对上，构建是否一致无法核对"
    elif matched and (not commits["old"] or old_matched):
        result["state"] = STATE_EXACT
        result["reason"] = "事件时间戳与提交号都对上快照"
    elif matched:
        result["state"] = STATE_COMMIT_MISMATCH
        result["reason"] = "改动后快照对得上，但改动前快照的提交号（%s）和事件里的 %s 不一致" % (
            before_commit, commits["old"])
    else:
        result["state"] = STATE_COMMIT_MISMATCH
        result["reason"] = "快照提交号（%s）和事件里的 %s 不一致" % (after_commit, commits["new"])

    result["gap_hours"] = _gap_hours(before.name, after.name)
    case = CASE_BY_SOURCE.get(source)
    if case:
        result["case"] = dict(case)
        result["suggested_command"] = _suggest_command(result, case)
    else:
        result["reason"] += "；该来源还没有固定用例，需要人工指定"
    return result


def _gap_hours(before_name: str, after_name: str) -> float:
    """前后快照相隔多少小时；相隔太久时，差异可能混进别的改动。"""
    from datetime import datetime

    def parse(name: str):
        match = SNAPSHOT_RE.match(name)
        return datetime.strptime(match.group("ts"), "%Y%m%dT%H%M%SZ") if match else None

    start, end = parse(before_name), parse(after_name)
    if start is None or end is None:
        return 0.0
    return round((end - start).total_seconds() / 3600.0, 1)


def _suggest_command(result: dict, case: dict) -> str:
    parts = [
        "bash tools/frontend-visual/run_case_linux.sh",
        "--before %s" % result["before"]["path"],
        "--after %s" % result["after"]["path"],
        "--case %s" % case["case"],
        "--mode %s" % case["mode"],
    ]
    if case["mode"] == "scenario":
        parts.append("--scenario %s" % case["scenario"])
        if case["scenario"] == "platform-home":
            parts.append("--host localhost")
    return " ".join(parts)


def load_event(event_id: str, events_dir: Path | None, event_file: Path | None) -> dict:
    if event_file is not None:
        return json.loads(Path(event_file).read_text(encoding="utf-8"))
    if events_dir is None:
        raise SystemExit("需要 --events-dir 或 --event-file")
    for path in sorted(Path(events_dir).glob("*.json")):
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(event.get("id") or "") == event_id:
            return event
    raise SystemExit("在 %s 里没找到事件 %s" % (events_dir, event_id))


def render_text(result: dict) -> str:
    lines = [
        "事件：%s" % result["event_id"],
        "来源：%s　级别：%s　可见变化条数：%d" % (
            result["source"] or "-", result["level"], result["visible_change_count"]),
        "标题：%s" % (result["title"] or "-"),
        "映射状态：%s（%s）" % (result["state"], result.get("reason") or "-"),
    ]
    if result["before"]:
        lines.append("改动前：%s" % result["before"]["snapshot"])
    if result["after"]:
        lines.append("改动后：%s" % result["after"]["snapshot"])
    if result.get("gap_hours"):
        lines.append("前后快照相隔：%.1f 小时" % result["gap_hours"])
    if result["commits"]["old"] or result["commits"]["new"]:
        lines.append("提交号：%s → %s（对得上：%s）" % (
            result["commits"]["old"] or "?", result["commits"]["new"] or "?",
            "是" if result["commits"]["match"] else "否"))
    if result["case"]:
        lines.append("用例：%s（%s%s）" % (
            result["case"]["case"], result["case"]["mode"],
            " / " + result["case"]["scenario"] if result["case"]["scenario"] else ""))
    if result["suggested_command"]:
        lines.append("对照命令（未执行）：")
        lines.append("  " + result["suggested_command"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读地把旧链路事件映射到改动前 / 改动后快照")
    parser.add_argument("--event-id", required=True, help="事件 id，形如 web:chat:20261126T112104Z-2e5c5eda")
    parser.add_argument("--events-dir", default="", help="事件 JSON 目录（按 id 查找）")
    parser.add_argument("--event-file", default="", help="直接指定一个事件 JSON 文件")
    parser.add_argument("--snapshots-root", required=True,
                        help="快照根目录，其下有 <来源>/<时间戳>-<提交号>/")
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是文本")
    args = parser.parse_args(argv)

    if args.events_dir and args.event_file:
        parser.error("--events-dir 与 --event-file 只能二选一")
    event = load_event(
        args.event_id,
        Path(args.events_dir) if args.events_dir else None,
        Path(args.event_file) if args.event_file else None,
    )
    result = map_event(event, Path(args.snapshots_root))
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render_text(result))
    return 0 if result["before"] and result["after"] else 2


if __name__ == "__main__":
    sys.exit(main())
