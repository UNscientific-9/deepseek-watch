"""待补证 / 部分待核实事件的缺件记录与恢复判定。

只在 state 表里记内部键（evidence_gaps:<事件 id>），不改 events 表结构、不改对外字段。
缺件从 MaterialBundle 的配对与未配对原文提炼；材料签名用于判断「原件是否真的恢复」，
签名不变就不重复调用模型。"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from . import config, evidence, judge_material, store

PREFIX = store.EVIDENCE_GAP_PREFIX
_PARTIAL_MARKER = re.compile(r"(?<!无需)(?<!不必)(?<!没有)(?<!无)(?<!不)待核实(?=[\s。！？；，,;：:（(）)】]|$)")
# 联网补取失败后的重试间隔：judge 服务每分钟一轮，不能每分钟都去官方站重抓。
RETRY_INTERVAL_SECONDS = 600.0
_PARTIAL_KEYS = ("title", "summary_points", "conclusion", "analysis", "impacts",
                 "no_change_check", "major_topic")
_NETWORK_MARKERS = ("旧侧资源补取失败",)
_NETWORK_SKIP_MARKERS = ("不联网补取", "缺少可信旧哈希", "旧地址与新版相同")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def describe(bundle: Any, refs: Any = None) -> dict[str, Any]:
    """把 MaterialBundle 提炼成可验证缺件清单 + 材料签名。"""
    items = _missing_from_refs(refs) if isinstance(refs, dict) else set()
    if isinstance(refs, dict) and refs.get("stage") == "none" and not bundle:
        items.add("missing_old_original")
    available = set()
    for old_rel, new_rel, old_bytes, new_bytes in bundle or ():
        for side, rel, body in (("old", old_rel, old_bytes), ("new", new_rel, new_bytes)):
            if not rel or rel == "manifest.json":
                continue
            if body is None:
                items.add(f"missing_{side}:{rel}")
            else:
                available.add(f"{side}:{rel}")
    if isinstance(bundle, judge_material.MaterialBundle):
        available.update("old:" + rel for rel in bundle.unpaired_old)
        available.update("new:" + rel for rel in bundle.unpaired_new)
        if bundle.signal_only:
            available.add("signal_only")
        items.update("missing_file:" + rel for rel in bundle.missing_files)
        items.update("missing_old:" + rel for rel in bundle.missing_old)
        notes = bundle.notes
    else:
        notes = []
    facts = {"items": sorted(items), "available": sorted(available)}
    return {
        **facts,
        "signature": hashlib.sha256(_canonical(facts).encode("utf-8")).hexdigest(),
        "retry_network": _needs_network_retry(notes),
    }


def _missing_from_refs(refs: dict) -> set[str]:
    """材料为空时也要说清缺的是哪一轮 / 哪个版本 / 哪个文件。"""
    items: set[str] = set()
    source = str(refs.get("source") or "")
    task = str(refs.get("task") or "").strip().rstrip("/")
    names = _refs_rounds(refs)
    single = str(refs.get("round") or "")
    if refs.get("stage") == "none":
        names.discard(single)
    base = str(refs.get("base_version") or "")
    if not base and refs.get("stage") != "none":
        items.add("missing_base_version")
    current_root = None
    for name in sorted(names):
        root = judge_material.files_root(source, name) if source else None
        if root is None:
            items.add("missing_round:" + name)
            continue
        if name == single:
            current_root = root
        if not any(path.is_file() and (not task or path.relative_to(root).parts[0] == task)
                   for path in root.rglob("*")):
            items.add("missing_round:" + name)
    if base:
        base_root = judge_material.files_root(source, base) if source else None
        if base_root is None:
            items.add("missing_base:" + base)
    for item in refs.get("files") or []:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path") or "")
        if rel and (current_root is None or not (current_root / rel).is_file()):
            items.add("missing_file:" + rel)
    return items


def recovered(gap: dict, current: dict) -> bool:
    """用拿到的原件判断恢复，配对方式、失败文案与时间戳都不是原件。"""
    if "available" in gap:
        return bool(set(current["available"]).difference(gap["available"]))
    # 旧记录没有原件清单，按已补回的具体缺件兼容一次。
    restored = set(gap.get("items") or ()) - set(current["items"])
    for item in restored:
        kind, _, rel = item.partition(":")
        if kind in {"missing_old", "unpaired_new"}:
            if "old:" + rel in current["available"]:
                return True
        elif kind in {"missing_new", "unpaired_old", "missing_file"}:
            if "new:" + rel in current["available"]:
                return True
        elif current["available"]:
            return True
    return bool(gap.get("retry_network") and not current["retry_network"]
                and current["available"] and not current["items"])


def _needs_network_retry(notes: list[str]) -> bool:
    for note in notes:
        if not any(marker in note for marker in _NETWORK_MARKERS):
            continue
        if any(marker in note for marker in _NETWORK_SKIP_MARKERS):
            continue
        return True
    return False


def answer_is_partial(answer: Any) -> bool:
    """判读成功但明确标了「待核实」：需要留缺件记录，等原件恢复后重判。"""
    return bool(partial_reason(answer))


def partial_reason(answer: Any) -> str:
    """从答案里摘一段含「待核实」的文字，作为内部状态的原因说明。"""
    if not isinstance(answer, dict):
        return ""
    candidates: list[str] = []
    for key in _PARTIAL_KEYS:
        _collect_texts(answer.get(key), candidates)
    if not candidates:
        return ""
    return min(candidates, key=lambda s: (s == "待核实", len(s)))[:300]


def _collect_texts(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        text = value.strip()
        match = _PARTIAL_MARKER.search(text)
        if match:
            out.append(text[match.start():])
    elif isinstance(value, dict):
        for item in value.values():
            _collect_texts(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_texts(item, out)


def _refs_rounds(refs: dict) -> set[str]:
    names: set[str] = set()
    raw = refs.get("rounds")
    if isinstance(raw, list):
        names.update(str(item) for item in raw if str(item))
    single = str(refs.get("round") or "")
    if single:
        names.add(single)
    return names


def _refs_files(refs: dict) -> set[tuple[str, str, str]]:
    out: set[tuple[str, str, str]] = set()
    raw = refs.get("files")
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        out.add((str(item.get("path") or ""), str(item.get("sha256") or ""),
                 str(item.get("size") or "")))
    return out


def has_new_evidence(old_refs: Any, new_refs: Any) -> bool:
    """同签名复用路径：本轮 refs 是否真的比老事件多出了可读原件。"""
    if not isinstance(new_refs, dict) or not new_refs or new_refs.get("stage") == "none":
        return False
    if not _refs_files(new_refs) and not new_refs.get("base_version"):
        return False
    if not isinstance(old_refs, dict) or not old_refs:
        return True
    if (not str(old_refs.get("round") or "")
            and not str(old_refs.get("base_version") or "")
            and not old_refs.get("files")):
        return True
    new_base = str(new_refs.get("base_version") or "")
    old_base = str(old_refs.get("base_version") or "")
    if new_base and not old_base:
        return True
    files = _refs_files(new_refs)
    if files - _refs_files(old_refs):
        return True
    if not _refs_rounds(new_refs) - _refs_rounds(old_refs):
        return bool(new_base and new_base != old_base)
    source = str(old_refs.get("source") or "")
    name = str(old_refs.get("round") or "")
    if not source or not name or not files:
        return True
    root = judge_material.files_root(source, name)
    if root is None:
        return True
    for rel, digest, _size in files:
        path = root / rel
        if not digest or not path.is_relative_to(root) or ".." in path.parts:
            return True
        try:
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    return True
        except OSError:
            return True
    return False


def evidence_token(refs: Any, gap: dict | None = None) -> str:
    """证据目录的廉价令牌：目录/文件没变时不必重读全部原文重建材料。"""
    if not isinstance(refs, dict):
        return ""
    source = str(refs.get("source") or "")
    names = _refs_rounds(refs)
    names.update(evidence.prior_pending_rounds(refs))
    base = str(refs.get("base_version") or "")
    if base:
        names.add(base)
    verify = {item.partition(":")[2] for item in (gap or {}).get("items", ())
              if item.startswith(("missing_file:", "missing_old:"))}
    entries: list[Any] = []
    for name in sorted(names):
        root = judge_material.files_root(source, name) if source else None
        if root is None:
            entries.append([name, "missing"])
            continue
        files: list[list[Any]] = []
        for path in sorted(evidence.iter_files(root)):
            stat = path.stat()
            rel = path.relative_to(root).as_posix()
            row = [rel, stat.st_size, stat.st_mtime_ns]
            if rel in verify:
                with path.open("rb") as stream:
                    row.append(hashlib.file_digest(stream, "sha256").hexdigest())
            files.append(row)
        entries.append([name, files])
    payload = {"refs": refs, "dirs": entries}
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def load(conn: Any, event_id: str) -> dict | None:
    raw = store.state_get(conn, PREFIX + str(event_id), "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def serialize(*, pending: bool, signature: str, items: list[str], reason: str = "",
              retry_network: bool = False, token: str = "",
              available: list[str] | None = None) -> str:
    ts = store.now_iso()
    payload = {
        "pending": bool(pending),
        "signature": str(signature or ""),
        "items": [str(item) for item in items],
        "reason": str(reason or "")[:500],
        "retry_network": bool(retry_network),
        "evidence_token": str(token or ""),
        "at": ts,
        "checked_at": ts,
    }
    if available is not None:
        payload["available"] = available
    return json.dumps(payload, ensure_ascii=False)


def save(conn: Any, event_id: str, **fields: Any) -> None:
    store.state_set(conn, PREFIX + str(event_id), serialize(**fields))


def touch(conn: Any, event_id: str, *, expected_rev: str, gap: dict, token: str) -> None:
    gap = dict(gap)
    if gap.get("retry_network"):
        gap["network_attempts"] = int(gap.get("network_attempts") or 0) + 1
        if gap["network_attempts"] >= config.JUDGE_MAX_ATTEMPTS:
            gap["retry_network"] = False
            gap["network_exhausted"] = True
    gap["checked_at"] = store.now_iso()
    if token:
        gap["evidence_token"] = token
    store.update_gap(conn, event_id, expected_rev, json.dumps(gap, ensure_ascii=False))


def waiting(gap: dict) -> bool:
    return bool(gap.get("items") or gap.get("retry_network") or gap.get("network_exhausted"))


def retry_due(gap: dict) -> bool:
    checked = store.parse_iso(gap.get("checked_at"))
    if checked is None:
        return True
    if checked.tzinfo is None:
        checked = checked.astimezone()
    now = datetime.now().astimezone()
    return (now - checked).total_seconds() >= RETRY_INTERVAL_SECONDS
