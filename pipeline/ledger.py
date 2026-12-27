"""差异总账：每轮每个被比对对象一行，回答「这轮为什么没出事件 / 没上站」。

为什么要它（用户 2026-12-03 拍板，task-24）：
    归一化之后，「原始哈希变了、归一化后没变」这一轮会正确地**不报**内容变化；
    但如果不留痕，就又变成「静默丢弃」。所以每轮把每个对象的双哈希、有没有出
    事件、有没有上站写进按天分文件的 JSONL；需要时用 `summarize_day()` 汇总成
    「被过滤清单」，能直接贴给人看。

数据形状（每行一个 JSON 对象，追加写、按天分文件）：
    {"at": 轮次时间, "source": 来源, "task_id": 任务, "key": 对象键,
     "status": 比对状态, "raw_sha": 原始哈希, "norm_sha": 归一化哈希,
     "before_raw_sha": 上一版原始哈希, "before_norm_sha": 上一版归一化哈希,
     "raw_changed": 原始哈希是否变过, "changed": 归一化判定是否变化,
     "event": 事件 id（多个用逗号）, "published": 是否上站,
     "reason": 正常变化 / 仅原始哈希变化 / 未变 / 抓取失败 / 解析失败}

只写本地文件，不联网、不碰数据库；写失败由调用方决定怎么记日志（账本是解释性
材料，绝不能因为它带崩一轮巡检）。
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence, TypeVar

from . import config, jsonio, store

REASON_CHANGED = "正常变化"
REASON_RAW_ONLY = "仅原始哈希变化"
REASON_UNCHANGED = "未变"
REASON_FETCH_FAILED = "抓取失败"
REASON_PARSE_FAILED = "解析失败"

# 状态名与 compare.STATUS_* 一一对应。这里刻意写字符串、不 import compare：
# ledger 只读结果对象的字段，没必要把整个比对层拖进来（也避免以后出现循环依赖）。
_FETCH_FAILED_STATUSES = frozenset({"fetch_failed", "truncated", "skipped", "disabled"})
_PARSE_FAILED_STATUSES = frozenset({"parse_failed"})
_CHANGED_STATUSES = frozenset({"changed", "new", "gone"})

_SHORT_HASH_CHARS = 12
_MAX_ITEMS_PER_TASK = 50


def date_of(cycle_at: str) -> str:
    """轮次时间 → 账本文件名里的日期（本地时区，和人对「今天」的理解一致）。"""
    moment = store.parse_iso(cycle_at) or datetime.now().astimezone()
    return moment.strftime("%Y-%m-%d")


# 账本一天 13MB 左右，压完约 1.4MB（约 10 倍）。当天边写边追加、用明文；
# 过了零点再压成 .jsonl.gz，读的时候两种都认。
_LEDGER_SUFFIX = ".jsonl"
_PACKED_SUFFIX = ".jsonl.gz"


def ledger_path(data_dir: str | Path, date: str) -> Path:
    """某一天的账本文件路径：`<data_dir>/ledger/YYYY-MM-DD.jsonl`。"""
    return config.data_paths(data_dir).ledger / (str(date) + _LEDGER_SUFFIX)


def packed_path(data_dir: str | Path, date: str) -> Path:
    """压过之后的同一天账本：`<data_dir>/ledger/YYYY-MM-DD.jsonl.gz`。"""
    return config.data_paths(data_dir).ledger / (str(date) + _PACKED_SUFFIX)


def compress_day(path: Path) -> Path | None:
    """把一天的明文账本压成 .jsonl.gz 并删掉原文件。

    压缩失败（磁盘满 / 权限）保留原文件并返回 None：账本是解释材料，宁可占空间
    也不能因为压缩把它弄丢。
    """
    if not path.is_file():
        return None
    target = path.with_name(path.name[: -len(_LEDGER_SUFFIX)] + _PACKED_SUFFIX)
    tmp = target.with_name(target.name + ".tmp")
    try:
        with path.open("rb") as src, gzip.open(tmp, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return None
    try:
        path.unlink()
    except OSError:
        pass
    return target


def compress_old_days(data_dir: str | Path, *, today: str) -> list[Path]:
    """把今天以前的明文账本压掉；当天文件不动（还在追加写）。"""
    directory = config.data_paths(data_dir).ledger
    if not directory.is_dir():
        return []
    packed: list[Path] = []
    for path in sorted(directory.glob("*" + _LEDGER_SUFFIX)):
        if path.name[: -len(_LEDGER_SUFFIX)] >= str(today):
            continue
        target = compress_day(path)
        if target is not None:
            packed.append(target)
    return packed


def _short(value: object) -> str:
    return str(value or "")[:_SHORT_HASH_CHARS]


def _reason_for(*, status: str, raw_changed: bool, changed: bool) -> str:
    """一行账的「原因」：先看有没有比成，再看归一化判定。"""
    if status in _FETCH_FAILED_STATUSES:
        return REASON_FETCH_FAILED
    if status in _PARSE_FAILED_STATUSES:
        return REASON_PARSE_FAILED
    if raw_changed and not changed:
        # 原始哈希变过、归一化后一致：正是用户点名要留痕的那一类。
        return REASON_RAW_ONLY
    if changed or status in _CHANGED_STATUSES:
        return REASON_CHANGED
    return REASON_UNCHANGED


def row_for(result: Any, *, source: str, task_id: str, cycle_at: str,
            event: str = "", published: bool = False) -> dict:
    """一个比对结果 → 一行账。result 可以是 ObjectResult，也可以是它的替身。"""
    status = str(getattr(result, "status", "") or "")
    raw_sha = str(getattr(result, "raw_sha", "") or "")
    norm_sha = str(getattr(result, "norm_sha", "") or "")
    before_raw = str(getattr(result, "before_raw_sha", "") or "")
    before_norm = str(getattr(result, "before_norm_sha", "") or "")
    raw_changed = bool(before_raw and raw_sha and before_raw != raw_sha)
    if before_norm and norm_sha:
        # 判定以归一化哈希为准；只有两边都有归一化哈希时才敢说「变了 / 没变」。
        changed = before_norm != norm_sha
    else:
        changed = status in _CHANGED_STATUSES
    return {
        "at": str(cycle_at or ""),
        "source": str(source or ""),
        "task_id": str(task_id or ""),
        "key": str(getattr(result, "key", "") or ""),
        "status": status,
        "raw_sha": raw_sha,
        "norm_sha": norm_sha,
        "before_raw_sha": before_raw,
        "before_norm_sha": before_norm,
        "raw_changed": raw_changed,
        "changed": changed,
        "event": str(event or ""),
        "published": bool(published),
        "reason": _reason_for(status=status, raw_changed=raw_changed, changed=changed),
    }


def rows_for(outcome: Any, *, event: str = "", published: bool = False,
             cycle_at: str = "") -> list[dict]:
    """一个任务的比对结果 → 这一轮它的所有账目行。

    除 `outcome.results` 外还收 `outcome.ledger_objects`：前端资源级的「仅原始
    哈希变化」放在那里，它们不能进 results（results 参与覆盖率与完整性判定）。
    """
    results = list(getattr(outcome, "results", None) or [])
    results.extend(list(getattr(outcome, "ledger_objects", None) or []))
    source = str(getattr(outcome, "source", "") or "")
    task_id = str(getattr(outcome, "task_id", "") or "")
    at = str(cycle_at or getattr(outcome, "cycle_at", "") or "")
    return [row_for(result, source=source, task_id=task_id, cycle_at=at,
                    event=event, published=published)
            for result in results]


def append_rows(data_dir: str | Path, rows: Sequence[dict], *,
                cycle_at: str = "") -> Path | None:
    """把一批账目行追加进当天文件；没有行就不建文件。"""
    items = [row for row in rows if isinstance(row, dict)]
    if not items:
        return None
    day = date_of(cycle_at or str(items[0].get("at") or ""))
    path = ledger_path(data_dir, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in items:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    return path


def record_round(data_dir: str | Path, outcomes: Iterable[Any], *, events: dict,
                 published: dict, cycle_at: str) -> Path | None:
    """一轮巡检的全部账目：每个任务的行追加进当天文件。

    events / published 按任务 id 给：同一轮同一任务的事件 id 与上站状态。
    """
    rows: list[dict] = []
    for outcome in outcomes:
        task_id = str(getattr(outcome, "task_id", "") or "")
        event_ids = [str(item) for item in (events.get(task_id) or ())]
        rows.extend(rows_for(outcome, event=",".join(event_ids),
                             published=bool(published.get(task_id)),
                             cycle_at=cycle_at))
    path = append_rows(data_dir, rows, cycle_at=cycle_at)
    # 顺手把昨天以前的明文账本压掉：一天压一次，失败也只是继续占空间。
    compress_old_days(data_dir, today=date_of(cycle_at))
    return path


_DayResult = TypeVar("_DayResult")


def _read_day(data_dir: str | Path, date: str,
              consume: Callable[[Iterator[dict]], _DayResult],
              empty: _DayResult) -> _DayResult:
    # 明文优先。整个流读完才提交计数：坏压缩尾或被中断的明文不发布部分结果。
    plain = ledger_path(data_dir, date)
    if plain.is_file():
        try:
            with plain.open(encoding="utf-8") as handle:
                return consume(jsonio.iter_json_lines(handle))
        except (OSError, ValueError):
            return empty
    packed = packed_path(data_dir, date)
    if not packed.is_file():
        return empty
    try:
        with gzip.open(packed, "rt", encoding="utf-8") as handle:
            return consume(jsonio.iter_json_lines(handle))
    except (OSError, EOFError):
        return empty


def read_day(data_dir: str | Path, date: str) -> list[dict]:
    """读某一天的账本；明文与 .gz 都认，坏行跳过。"""
    return _read_day(data_dir, date, list, [])


def count_day(data_dir: str | Path, date: str) -> tuple[int, int]:
    """只数总行数和判定有变化的行数，不把全天账本留在内存。"""
    def count(rows: Iterator[dict]) -> tuple[int, int]:
        total = changed = 0
        for row in rows:
            total += 1
            changed += row.get("changed") is True
        return total, changed

    return _read_day(data_dir, date, count, (0, 0))


def _describe(row: dict) -> str:
    """一行账 → 一句人话（贴给人看的就是这一行）。"""
    text = str(row.get("key") or "?") + "  " + str(row.get("reason") or "")
    before = str(row.get("before_raw_sha") or "")
    after = str(row.get("raw_sha") or "")
    if before or after:
        text += "  原始 " + (_short(before) or "（无）") + " → " + (_short(after) or "（无）")
    norm = str(row.get("norm_sha") or "")
    if norm:
        text += ("  归一化后一致（" + _short(norm) + "）" if not row.get("changed")
                 else "  归一化 " + _short(norm))
    if not row.get("event"):
        text += "  未出事件"
    elif not row.get("published"):
        text += "  已出事件未上站（" + str(row.get("event")) + "）"
    return text


def summarize_day(data_dir: str | Path, date: str) -> str:
    """某一天的「被过滤清单」：只列原始哈希变过、但没出事件或没上站的条目。

    正常变化（出了事件并上站）不在这里——它们是「报了」的那一类，
    这份清单只回答「哪些变化被挡下来了、为什么」。
    """
    rows = read_day(data_dir, date)
    if not rows:
        return (str(date) + " 没有差异总账（" + str(ledger_path(data_dir, date))
                + "），这一天可能没跑过巡检")
    filtered = [row for row in rows
                if row.get("raw_changed")
                and not (row.get("event") and row.get("published"))]
    lines = [str(date) + " 被过滤清单（原始哈希变过，但没出事件或没上站）："
             + str(len(filtered)) + " / " + str(len(rows)) + " 条"]
    if not filtered:
        lines.append("没有需要解释的条目：所有原始哈希变化都出了事件并上站。")
        return "\n".join(lines)
    groups: dict[str, list[dict]] = {}
    for row in filtered:
        groups.setdefault(str(row.get("task_id") or "?"), []).append(row)
    lines.append("按任务分组（哈希只显示前 " + str(_SHORT_HASH_CHARS) + " 位）：")
    for task_id in sorted(groups):
        items = groups[task_id]
        source = str(items[0].get("source") or "")
        lines.append("")
        lines.append("- " + task_id + ("（" + source + "）" if source else "")
                     + "：" + str(len(items)) + " 条")
        for row in items[:_MAX_ITEMS_PER_TASK]:
            lines.append("  · " + _describe(row))
        if len(items) > _MAX_ITEMS_PER_TASK:
            lines.append("  …… 还有 " + str(len(items) - _MAX_ITEMS_PER_TASK) + " 条")
    return "\n".join(lines)
