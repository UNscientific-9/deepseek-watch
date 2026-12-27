#!/usr/bin/env python3
"""只读检查项目工作区：临时文件、文档状态、任务台账和云端任务目录。

不会删除、不会部署、不会读取任何 env / token 文件内容。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import sshconfig  # noqa: E402

TASKS_PATH = ROOT / "TASKS.md"
DOCS_DIR = ROOT / "docs"
TMP_DIR = ROOT / ".tmp"
DEFAULT_SSH_CONFIG = sshconfig.config_path()
DEFAULT_SSH_HOST = sshconfig.host()
# 最频繁的 timer 每 5 分钟一次；超过 2 小时没触发说明链路已经停了。
WATCH_STALE_HOURS = 2.0
# 全量轮每天 23:00、日报每天 07:00 才触发一次：套用 2 小时阈值会让切换后
# 每天大部分时间都报「已 N 小时未触发」，自检反而变成噪声。
FULL_WATCH_STALE_HOURS = 26.0
DAILY_WATCH_STALE_HOURS = 26.0
WATCH_STALE_HOURS_BY_TIMER = {
    "deepseek-pipeline-full.timer": FULL_WATCH_STALE_HOURS,
    "deepseek-pipeline-daily.timer": DAILY_WATCH_STALE_HOURS,
}
# 旧链路的三个 timer 与统一流水线的四个 timer（轻量轮 / 全量轮 / 日报 / 判读）。
# 判读是独立服务：只查 pipeline.timer 会漏掉「采集正常、判读停了、事件堆在队列里」。
# 切换窗口里会出现两种状态：「旧 timer 停了、新 timer 在跑」和「旧 timer 已删」。
# 自检不能拿其中一套去硬要求另一套，否则切换当天就开始报「旧 timer 不是 active」，
# 一直报到删代码为止。选哪一组看「哪条链是启用状态」，不看「哪组健康」
# （见 _timers_to_check）。
LEGACY_WATCH_TIMERS = (
    "docwatch-v2.timer",
    "deepseek-webwatch.timer",
    "deepseek-watch-push.timer",
)
PIPELINE_WATCH_TIMERS = (
    "deepseek-pipeline.timer",
    "deepseek-pipeline-full.timer",
    "deepseek-pipeline-daily.timer",
    "deepseek-judge.timer",
)

SECRET_RE = re.compile(r"(token|secret|password|passwd|api[_-]?key|credential|auth\.json)", re.I)
PLAN_RE = re.compile(r"(handoff|result|plan|计划|交接|结果)", re.I)
TASK_LINE_RE = re.compile(r"^\|(.+)\|\s*$")
CLOUD_DIR_RE = re.compile(r"/srv/deepseek-watch/work/([^\s`|()（）\[\]【】，,。;；、]+)")


def _age_days(mtime: float, now: float | None = None) -> float:
    return max(0.0, ((now or time.time()) - mtime) / 86400.0)


def is_secret_name(name: str) -> bool:
    """只按文件名判断，不读取内容。"""
    return bool(SECRET_RE.search(name))


def is_plan_name(name: str) -> bool:
    return bool(PLAN_RE.search(name))


def _walk_files(root: Path) -> tuple[list[Path], list[str]]:
    """返回文件和无法访问的路径；不跟随符号链接。"""
    files: list[Path] = []
    errors: list[str] = []
    if not root.exists():
        return files, errors
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        # 明确跳过符号链接目录，避免把工作区外内容算进来或读出去。
        kept: list[str] = []
        for dirname in dirnames:
            child = current_path / dirname
            try:
                if child.is_symlink():
                    continue
            except OSError:
                errors.append(str(child))
                continue
            kept.append(dirname)
        dirnames[:] = kept
        for filename in filenames:
            path = current_path / filename
            try:
                if path.is_symlink():
                    continue
                files.append(path)
            except OSError:
                errors.append(str(path))
    return files, errors


def scan_temp(root: Path = TMP_DIR, max_temp_mb: float = 20.0, max_age_days: float = 7.0) -> dict[str, Any]:
    files, walk_errors = _walk_files(root)
    total_bytes = 0
    top: list[dict[str, Any]] = []
    secret_files: list[str] = []
    plan_files: list[str] = []
    stale_entries: list[str] = []
    now = time.time()

    # _walk_files 已经递归收集了全部文件；这里按顶层条目归组一次算出 size/count，
    # 不再对每个子目录重复 _walk_files、把同批文件再 stat 一遍。
    sizes: dict[str, int] = {}
    counts: dict[str, int] = {}
    for path in files:
        top_name = path.relative_to(root).parts[0]
        counts[top_name] = counts.get(top_name, 0) + 1
        try:
            sizes[top_name] = sizes.get(top_name, 0) + path.stat().st_size
        except OSError:
            walk_errors.append(str(path))

    if root.exists():
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            try:
                stat = entry.stat()
            except OSError:
                walk_errors.append(str(entry))
                continue
            if entry.is_dir() and not entry.is_symlink():
                size = sizes.get(entry.name, 0)
                count = counts.get(entry.name, 0)
            else:
                size = stat.st_size
                count = 1
            total_bytes += size
            if is_secret_name(entry.name):
                secret_files.append(entry.name)
            if is_plan_name(entry.name):
                plan_files.append(entry.name)
            if _age_days(stat.st_mtime, now) > max_age_days:
                stale_entries.append(entry.name)
            top.append({"name": entry.name, "bytes": size, "files": count, "age_days": round(_age_days(stat.st_mtime, now), 1)})

    for path in files:
        if is_secret_name(path.name):
            secret_files.append(str(path.relative_to(root)))
        if is_plan_name(path.name):
            plan_files.append(str(path.relative_to(root)))

    top.sort(key=lambda item: item["bytes"], reverse=True)
    total_mb = round(total_bytes / (1024 * 1024), 2)
    warnings: list[str] = []
    if total_mb > max_temp_mb:
        warnings.append(f".tmp 超过阈值：{total_mb} MB > {max_temp_mb} MB")
    if secret_files:
        warnings.append(f".tmp 发现疑似密钥文件名 {len(secret_files)} 个")
    if plan_files:
        warnings.append(f".tmp 发现计划/交接/结果类文件名 {len(plan_files)} 个")
    if stale_entries:
        warnings.append(f".tmp 有 {len(stale_entries)} 个超过 {max_age_days:g} 天的条目")
    if walk_errors:
        warnings.append(f".tmp 有 {len(set(walk_errors))} 个无法访问的路径")

    return {
        "exists": root.exists(),
        "total_mb": total_mb,
        "file_count": len(files),
        "top": top[:8],
        "secret_files": sorted(set(secret_files)),
        "plan_files": sorted(set(plan_files)),
        "stale_entries": sorted(set(stale_entries)),
        "walk_errors": sorted(set(walk_errors)),
        "warnings": warnings,
    }


def scan_stray_temp(root: Path = ROOT) -> dict[str, Any]:
    """检查任务临时目录残留：.verify_tmp、deploy/tests/.tmp-*。"""
    candidates: list[Path] = [
        root / ".verify_tmp",
    ]
    deploy_tests = root / "deploy" / "tests"
    if deploy_tests.is_dir():
        candidates.extend(sorted(deploy_tests.glob(".tmp-*")))
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    for path in candidates:
        try:
            exists = path.exists()
        except OSError:
            continue
        if not exists:
            continue
        files, walk_errors = _walk_files(path)
        total_bytes = 0
        for file_path in files:
            try:
                total_bytes += file_path.stat().st_size
            except OSError:
                walk_errors.append(str(file_path))
        # 空目录本身无害（测试有时会留下空目录）；有内容才提示清理。
        if not files and not walk_errors:
            continue
        rel = path.relative_to(root).as_posix()
        entries.append(
            {
                "path": rel,
                "files": len(files),
                "bytes": total_bytes,
                "walk_errors": len(set(walk_errors)),
            }
        )
        warnings.append(
            f"发现临时目录未清理：{rel}（{len(files)} 文件，{total_bytes / (1024 * 1024):.2f} MB）"
        )
    return {"entries": entries, "warnings": warnings}


ALLOWED_DOC_STATUSES = {"执行中", "生效中", "已完成", "历史快照", "已作废"}


def _doc_header(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[:30]
    except OSError:
        return []


def parse_doc_status(path: Path, lines: list[str] | None = None) -> str:
    for line in (lines if lines is not None else _doc_header(path)):
        match = re.match(r"^\s*[>*-]?\s*状态\s*[：:]\s*(.+?)\s*$", line)
        if match:
            # 同一行常带「· 最后更新：...」；状态词只取分隔符前的部分。
            return match.group(1).split("·", 1)[0].strip()
    return ""


def parse_doc_updated(path: Path, lines: list[str] | None = None) -> str:
    for line in (lines if lines is not None else _doc_header(path)):
        match = re.search(r"最后更新\s*[：:]\s*(\d{4}-\d{2}-\d{2})", line)
        if match:
            return match.group(1)
    return ""


def scan_docs(root: Path = DOCS_DIR, max_age_days: float = 7.0) -> dict[str, Any]:
    docs: list[dict[str, Any]] = []
    warnings: list[str] = []
    now = time.time()
    if not root.exists():
        return {"documents": docs, "warnings": ["docs 目录不存在"]}
    for path in sorted(root.glob("*.md")):
        # 文档头只读一次，状态 / 更新时间共用同一份行，避免每份文档读两遍。
        lines = _doc_header(path)
        status = parse_doc_status(path, lines)
        updated = parse_doc_updated(path, lines)
        if updated:
            try:
                age = _age_days(
                    dt.datetime.strptime(updated, "%Y-%m-%d").replace(
                        tzinfo=dt.timezone.utc
                    ).timestamp(),
                    now,
                )
            except ValueError:
                age = _age_days(path.stat().st_mtime, now)
        else:
            age = _age_days(path.stat().st_mtime, now)
        entry = {
            "name": path.name,
            "status": status,
            "updated": updated,
            "age_days": round(age, 1),
        }
        docs.append(entry)
        if not status:
            warnings.append(f"docs/{path.name} 缺少状态行")
        else:
            base_status = re.split(r"[（(，,]", status, maxsplit=1)[0].strip()
            if base_status not in ALLOWED_DOC_STATUSES:
                warnings.append(
                    f"docs/{path.name} 状态词不在白名单：{status}（允许：{' / '.join(sorted(ALLOWED_DOC_STATUSES))}）"
                )
        if "待确认" in status and age > max_age_days:
            warnings.append(f"docs/{path.name} 状态为待确认且已 {age:.0f} 天")
    return {"documents": docs, "warnings": warnings}


def _is_escaped(text: str, index: int) -> bool:
    backslashes = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        backslashes += 1
        cursor -= 1
    return backslashes % 2 == 1


def parse_table_row(line: str) -> list[str]:
    """按 GFM 表格规则切列：转义竖线和代码 span 内的竖线不拆列。"""
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not _is_escaped(text, len(text) - 1):
        text = text[:-1]
    cells: list[str] = []
    buf: list[str] = []
    index = 0
    fence = 0
    while index < len(text):
        char = text[index]
        if char == "`":
            run_end = index
            while run_end < len(text) and text[run_end] == "`":
                run_end += 1
            run = run_end - index
            if fence == 0:
                fence = run
            elif fence == run:
                fence = 0
            buf.append(text[index:run_end])
            index = run_end
            continue
        if char == "\\" and index + 1 < len(text) and text[index + 1] == "|" and fence == 0:
            buf.append(text[index:index + 2])
            index += 2
            continue
        if char == "|" and fence == 0:
            cells.append("".join(buf).strip())
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    cells.append("".join(buf).strip())
    return cells


def parse_tasks(path: Path = TASKS_PATH) -> list[dict[str, str]]:
    if not path.exists():
        return []
    rows: list[dict[str, str]] = []
    headers: list[str] | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not TASK_LINE_RE.match(line):
            continue
        cells = parse_table_row(line)
        if "状态" in cells and ("任务" in cells or "目录" in cells):
            headers = cells
            continue
        if headers is None or "主工作区" not in headers:
            continue
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        if not cells or not any(cells):
            continue
        if len(cells) < len(headers):
            cells += [""] * (len(headers) - len(cells))
        row = dict(zip(headers, cells))
        if row.get("任务"):
            rows.append(row)
    return rows


def _run(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def check_sync() -> dict[str, Any]:
    """调用 sync_server.py --check。

    返回 status：synced / not-synced / unknown / error。
    unknown（退出码 3）表示读不到服务器（SSH 失败/超时），不能当成 FAIL；
    P2-30 要求把它和真实漂移区分开。
    """
    try:
        # sync_server 内部 SSH 超时默认 120s；这里留更长的外层预算，避免截断后误报。
        result = _run([sys.executable, str(ROOT / "deploy" / "sync_server.py"), "--check"], timeout=180)
    except subprocess.TimeoutExpired as exc:  # noqa: PERF203 - 只读审计，不吞异常类型
        return {"ok": True, "status": "unknown", "output": f"timeout: {exc}", "returncode": 124}
    except Exception as exc:  # noqa: BLE001 - report, do not crash the audit
        return {"ok": False, "status": "error", "output": f"{type(exc).__name__}: {exc}", "returncode": 2}
    output = (result.stdout or result.stderr or "").strip()
    status = {0: "synced", 1: "not-synced", 3: "unknown"}.get(result.returncode, "error")
    # unknown 不是工作区问题（离线审计时 SSH 本来就不可用），ok=True 避免误报 FAIL。
    return {"ok": status in {"synced", "unknown"}, "status": status, "output": output, "returncode": result.returncode}


def check_git() -> dict[str, Any]:
    try:
        result = _run(["git", "status", "--porcelain"])
        head = _run(["git", "rev-parse", "--short", "HEAD"])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "dirty": True, "status": f"{type(exc).__name__}: {exc}", "head": ""}
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return {
            "ok": False,
            "dirty": False,
            "status": detail or f"git status 退出码 {result.returncode}",
            "head": "",
        }
    dirty = bool((result.stdout or "").strip())
    head_text = (head.stdout or "").strip()
    if head.returncode != 0 or not head_text:
        return {
            "ok": False,
            "dirty": dirty,
            "status": (head.stderr or "git rev-parse 失败").strip(),
            "head": "",
        }
    # ok 表示「git 可用」；dirty 单独作为工作树状态，不能把 dirty 当成检查失败。
    return {"ok": True, "dirty": dirty, "status": result.stdout.strip(), "head": head_text}


def _cloud_script() -> str:
    return r"""
for d in /srv/deepseek-watch/work/*/; do
  [ -d "$d" ] || continue
  name=$(basename "$d")
  case "$name" in .*) continue ;; esac
  mtime=$(stat -c %Y "$d" 2>/dev/null || echo 0)
  handoff=no
  result=no
  rev=""
  rev_file=no
  task=no
  [ -f "$d/HANDOFF.md" ] && handoff=yes
  [ -f "$d/RESULT.md" ] && result=yes
  if [ -f "$d/.codebase-rev" ]; then
    rev_file=yes
    rev=$(tr -d '\t\r\n' < "$d/.codebase-rev" 2>/dev/null || true)
  fi
  if [ "$handoff" = yes ] || [ "$result" = yes ] || [ "$rev_file" = yes ] || [ -f "$d/judge_agent.log" ]; then
    task=yes
  fi
  printf 'TASK\t%s\t%s\t%s\t%s\t%s\t%s\n' "$name" "$mtime" "$handoff" "$result" "$rev" "$task"
done
echo '===UNITS==='
systemctl list-units --all --no-legend --no-pager 2>/dev/null | grep -Ei 'judge_agent-|run-.*judge_agent' || true
echo '===PROCS==='
ps -eo pid,etime,cmd 2>/dev/null | grep -E '[p]i |[o]pencode' || true
echo '===WATCH==='
for unit in docwatch-v2.timer deepseek-webwatch.timer deepseek-watch-push.timer deepseek-pipeline.timer deepseek-pipeline-full.timer deepseek-pipeline-daily.timer deepseek-judge.timer; do
  last=$(systemctl show -p LastTriggerUSec --value "$unit" 2>/dev/null)
  last_epoch=0
  if [ -n "$last" ] && [ "$last" != "n/a" ]; then
    last_epoch=$(date -d "$last" +%s 2>/dev/null || echo 0)
  fi
  printf 'WATCH\t%s\t%s\t%s\t%s\n' "$unit" \
    "$(systemctl is-active "$unit" 2>/dev/null || true)" \
    "$(systemctl is-enabled "$unit" 2>/dev/null || true)" \
    "$last_epoch"
done
printf 'WATCH_SERVICE\t%s\t%s\t%s\t%s\n' deepseek-watch-push.service \
  "$(systemctl is-active deepseek-watch-push.service 2>/dev/null || true)" \
  "$(systemctl is-enabled deepseek-watch-push.service 2>/dev/null || true)" \
  "$(systemctl show -p UnitFileState --value deepseek-watch-push.service 2>/dev/null || true)"
echo '===TMP==='
find /tmp -maxdepth 1 -type f \( -name 'judge_agent-*' -o -name 'deepseek-*' \) -printf '%T@\t%f\n' 2>/dev/null | sort -n
"""


def _watch_group_healthy(timers: dict[str, dict[str, Any]],
                         names: tuple[str, ...]) -> bool:
    """一组 timer 是否全部 active + enabled。"""
    return all(timers.get(name, {}).get("active") == "active"
               and timers.get(name, {}).get("enabled") == "enabled" for name in names)


def _enabled_count(timers: dict[str, dict[str, Any]],
                   names: tuple[str, ...]) -> int:
    """这组 timer 里处于 enabled 状态的个数。"""
    return sum(1 for name in names
               if (timers.get(name) or {}).get("enabled") in ("enabled", "enabled-runtime"))


def _timers_to_check(timers: dict[str, dict[str, Any]]) -> tuple[str, ...]:
    """决定这一轮按哪组 timer 检查。

    按「哪条链现在是启用的」选，不按「哪组健康」选：切换后少启用一个 pipeline
    timer 时若回落到旧链，会报 9 条旧 timer 假告警、真正缺的那条一条不报。

    - 新流水线四个 timer 全部 active + enabled → 已切换，只查新 timer；
    - 否则启用数量多的一组优先（切换后漏启用全量轮时仍查新 timer，报出缺的那个）；
    - 两套都没启用（切换中间态 / 全停）→ 按新 timer 查，至少报出「没启用」。

    注意不能拿 is-active 的非空值判断「unit 还在」：systemctl 对已删除的单元
    给的是 inactive / not-found，两个都是非空字符串（2026-12-07 服务器实测）。
    """
    if _watch_group_healthy(timers, PIPELINE_WATCH_TIMERS):
        return PIPELINE_WATCH_TIMERS
    pipeline_enabled = _enabled_count(timers, PIPELINE_WATCH_TIMERS)
    legacy_enabled = _enabled_count(timers, LEGACY_WATCH_TIMERS)
    if pipeline_enabled > legacy_enabled:
        return PIPELINE_WATCH_TIMERS
    if legacy_enabled > 0:
        return LEGACY_WATCH_TIMERS
    return PIPELINE_WATCH_TIMERS


def scan_cloud(config: Path = DEFAULT_SSH_CONFIG, host: str = DEFAULT_SSH_HOST, tasks: list[dict[str, str]] | None = None, max_age_days: float = 7.0) -> dict[str, Any]:
    tasks = tasks or []
    try:
        result = _run(["ssh", "-F", str(config), "-o", "BatchMode=yes", host, _cloud_script()], timeout=60)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "tasks": [], "warnings": [f"SSH 失败：{type(exc).__name__}"]}
    if result.returncode != 0:
        error = (result.stderr or result.stdout or "").strip()
        return {"ok": False, "error": error, "tasks": [], "warnings": [f"SSH 返回 {result.returncode}：{error[:300]}"]}

    text = result.stdout or ""
    task_rows: list[dict[str, Any]] = []
    units: list[str] = []
    procs: list[str] = []
    tmp_files: list[str] = []
    watch_timers: dict[str, dict[str, Any]] = {}
    watch_service: dict[str, Any] = {}
    section = "tasks"
    for line in text.splitlines():
        line = line.rstrip("\r\n")
        if line == "===UNITS===":
            section = "units"
            continue
        if line == "===PROCS===":
            section = "procs"
            continue
        if line == "===WATCH===":
            section = "watch"
            continue
        if line == "===TMP===":
            section = "tmp"
            continue
        if not line.strip():
            continue
        if section == "tasks" and line.startswith("TASK\t"):
            parts = line.split("\t")
            if len(parts) >= 6:
                task_like = (parts[6] == "yes") if len(parts) >= 7 else (
                    parts[3] == "yes" or parts[4] == "yes" or bool(parts[5].strip()))
                task_rows.append(
                    {
                        "name": parts[1],
                        "mtime": int(float(parts[2] or 0)),
                        "handoff": parts[3] == "yes",
                        "result": parts[4] == "yes",
                        "rev": parts[5].strip(),
                        "task_like": task_like,
                    }
                )
        elif section == "units":
            units.append(line.strip())
        elif section == "procs":
            procs.append(line.strip())
        elif section == "watch":
            parts = line.split("\t")
            if parts[0] == "WATCH" and len(parts) >= 5:
                try:
                    last_ts = int(float(parts[4] or 0))
                except ValueError:
                    last_ts = 0
                watch_timers[parts[1]] = {
                    "active": parts[2].strip(),
                    "enabled": parts[3].strip(),
                    "last_trigger_ts": last_ts,
                }
            elif parts[0] == "WATCH_SERVICE" and len(parts) >= 3:
                if len(parts) >= 5:
                    watch_service = {
                        "active": parts[2].strip(),
                        "enabled": parts[3].strip(),
                        "unit_file_state": parts[4].strip(),
                    }
                else:
                    # 兼容旧格式：第三列是 is-failed 值。
                    failed = parts[2].strip()
                    watch_service = {
                        "active": "failed" if failed == "failed" else "",
                        "enabled": "",
                        "unit_file_state": "",
                    }
        elif section == "tmp":
            tmp_files.append(line.strip())

    now = time.time()
    registered = {}
    for row in tasks:
        cloud_dir = row.get("云端目录", "")
        match = CLOUD_DIR_RE.search(cloud_dir)
        if match:
            registered[match.group(1).rstrip("/")] = row
    warnings: list[str] = []
    seen: set[str] = set()
    for row in task_rows:
        name = row["name"]
        seen.add(name)
        row["age_days"] = round(_age_days(row["mtime"], now), 1)
        row["registered"] = name in registered
        row["task_status"] = registered.get(name, {}).get("状态", "")
        row["main_workspace"] = registered.get(name, {}).get("主工作区", "")
        if not row["registered"]:
            if row["task_like"]:
                warnings.append(f"云端目录未登记：{name}")
            continue
        if not row["result"] and row["age_days"] > max_age_days:
            warnings.append(f"云端目录缺少 RESULT.md 且超过 {max_age_days:g} 天：{name}")
        if row["task_status"] in {"执行中", "待回拉"} and row["age_days"] > max_age_days:
            warnings.append(f"云端任务 {name} 状态为{row['task_status']}且超过 {max_age_days:g} 天")
    for name, row in registered.items():
        if name not in seen:
            # 已完成且写明无需清理/已清理的旧行不算问题。
            cleanup = row.get("清理状态", "") + " " + row.get("云端目录", "")
            if "已清理" not in cleanup and "无需清理" not in cleanup:
                warnings.append(f"TASKS.md 登记了云端目录但服务器不存在：{name}")
    if units:
        warnings.append(f"发现可能的 judge_agent 相关 unit {len(units)} 个")
    if procs:
        warnings.append(f"发现可能的 judge_agent 进程 {len(procs)} 个")
    if tmp_files:
        warnings.append(f"/tmp 有 {len(tmp_files)} 个 judge_agent/deepseek 临时文件")

    # 线上巡检 timer 与推送服务必须真的在跑：一次中断的部署可能留下
    # timer stopped / push service failed，而代码同步哈希仍然显示 synced。
    if not watch_timers:
        warnings.append("无法读取线上巡检 timer 的状态")
    for name in (_timers_to_check(watch_timers) if watch_timers else ()):
        row = watch_timers.get(name)
        if row is None:
            warnings.append(f"线上缺少 timer {name}")
            continue
        if row["active"] != "active":
            warnings.append(f"线上 timer {name} 不是 active（{row['active'] or '未知'}）")
        if row["enabled"] == "masked":
            # S-A7：masked 的 timer 永远不会触发，必须单独报出来，不能只看 is-failed。
            warnings.append(f"线上 timer {name} 被 masked（不会触发）")
        elif row["enabled"] != "enabled":
            warnings.append(f"线上 timer {name} 不是 enabled（{row['enabled'] or '未知'}）")
        if row["last_trigger_ts"] <= 0:
            warnings.append(f"线上 timer {name} 没有可读的最近触发时间")
        else:
            age_hours = _age_days(row["last_trigger_ts"], now) * 24
            stale_hours = WATCH_STALE_HOURS_BY_TIMER.get(name, WATCH_STALE_HOURS)
            if age_hours > stale_hours:
                warnings.append(
                    f"线上 timer {name} 已 {age_hours:.1f} 小时未触发"
                    f"（阈值 {stale_hours:g} 小时）"
                )
    if watch_service:
        enabled = watch_service.get("enabled", "")
        unit_state = watch_service.get("unit_file_state", "")
        if enabled == "masked" or unit_state == "masked":
            warnings.append("deepseek-watch-push.service 被 masked（OnSuccess/定时推送不会触发）")
        if watch_service.get("active") == "failed":
            warnings.append("deepseek-watch-push.service 处于 failed 状态")
    return {
        "ok": True,
        "tasks": task_rows,
        "units": units,
        "procs": procs,
        "watch_timers": watch_timers,
        "watch_service": watch_service,
        "tmp_files": tmp_files,
        "warnings": warnings,
    }


def collect_report(include_cloud: bool = False, max_temp_mb: float = 20.0, max_age_days: float = 7.0) -> dict[str, Any]:
    tasks = parse_tasks()
    report: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "git": check_git(),
        "sync": check_sync(),
        "temp": scan_temp(max_temp_mb=max_temp_mb, max_age_days=max_age_days),
        "stray_temp": scan_stray_temp(),
        "docs": scan_docs(max_age_days=max_age_days),
        "tasks": {"rows": len(tasks), "items": tasks},
        "warnings": [],
    }
    warnings: list[str] = []
    if not report["git"]["ok"]:
        warnings.append(f"git 检查未通过：{report['git']['status'][:300]}")
    elif report["git"]["dirty"]:
        warnings.append("git 工作树不干净")
    if not report["sync"]["ok"]:
        warnings.append(f"sync_server --check 未通过：{report['sync']['output'][:300]}")
    warnings.extend(report["temp"]["warnings"])
    warnings.extend(report["stray_temp"]["warnings"])
    warnings.extend(report["docs"]["warnings"])
    if include_cloud:
        report["cloud"] = scan_cloud(tasks=tasks, max_age_days=max_age_days)
        warnings.extend(report["cloud"].get("warnings", []))
    report["warnings"] = warnings
    report["ok"] = not warnings
    return report


def _print_human(report: dict[str, Any]) -> None:
    print(f"workspace_check @ {report['generated_at']}")
    if not report["git"]["ok"]:
        print(f"git: unavailable ({report['git']['status'][:120]})")
    else:
        print(f"git: {report['git']['head'] or '?'} " + ("dirty" if report["git"]["dirty"] else "clean"))
    sync_status = report["sync"].get("status", "error")
    sync_labels = {"synced": "OK", "not-synced": "FAIL", "unknown": "UNKNOWN", "error": "ERROR"}
    print(f"sync: {sync_labels.get(sync_status, sync_status.upper())} {report['sync']['output']}")
    temp = report["temp"]
    print(f".tmp: {temp['total_mb']} MB / {temp['file_count']} files")
    for item in temp["top"][:5]:
        print(f"  - {item['name']}: {item['bytes'] / (1024 * 1024):.2f} MB, {item['age_days']:.1f}d")
    if temp["secret_files"]:
        print(f"  ! secret-like: {', '.join(temp['secret_files'][:10])}")
    if temp["plan_files"]:
        print(f"  ! plan-like: {', '.join(temp['plan_files'][:10])}")
    stray = report.get("stray_temp", {})
    if stray.get("entries"):
        print(f"stray temp: {len(stray['entries'])} 个未清理目录")
        for entry in stray["entries"][:5]:
            print(f"  - {entry['path']}: {entry['files']} files")
    docs = report["docs"]
    print(f"docs: {len(docs['documents'])} files")
    if docs["warnings"]:
        for warning in docs["warnings"][:10]:
            print(f"  ! {warning}")
    print(f"tasks: {report['tasks']['rows']} rows")
    if "cloud" in report:
        cloud = report["cloud"]
        print(f"cloud: {'OK' if cloud.get('ok') else 'FAIL'} tasks={len(cloud.get('tasks', []))}")
        for row in cloud.get("tasks", []):
            flags = []
            if not row["registered"]:
                flags.append("未登记")
            if not row["result"]:
                flags.append("无RESULT")
            print(f"  - {row['name']} age={row['age_days']:.1f}d " + (" ".join(flags) if flags else "ok"))
        for name, row in (cloud.get("watch_timers") or {}).items():
            print(f"  - {name}: {row['active']}/{row['enabled']}")
    if report["warnings"]:
        print("\nWARNINGS:")
        for warning in report["warnings"]:
            print(f"  - {warning}")
    else:
        print("\nOK: no warnings")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读检查项目工作区，不删除、不部署。")
    parser.add_argument("--cloud", action="store_true", help="同时检查 watch-server /srv/deepseek-watch/work")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--max-temp-mb", type=float, default=20.0, help=".tmp 告警阈值，默认 20 MB")
    parser.add_argument("--max-age-days", type=float, default=7.0, help="临时/任务目录告警天数，默认 7 天")
    args = parser.parse_args(argv)
    try:
        report = collect_report(include_cloud=args.cloud, max_temp_mb=args.max_temp_mb, max_age_days=args.max_age_days)
    except Exception as exc:  # noqa: BLE001
        print(f"workspace_check: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
