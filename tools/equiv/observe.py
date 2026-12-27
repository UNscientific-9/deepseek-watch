"""跑一个任务的一轮比对，把全部可观测量压成可逐字段对比的规范化结构。

观测面刻意做宽：结果、信号、计数、基线文件、落盘文件、库里状态、发出去的每一个
请求都要比。只比「有没有事件」会漏掉「事件一样但基线写歪了」这类问题。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator

from pipeline import config, evidence, fetch, store

from . import outlet, tape

DEFAULT_NOW = "2026-12-12T09:00:00+08:00"
RESULT_FIELDS = ("key", "status", "detail", "raw_sha", "norm_sha",
                 "before_raw_sha", "before_norm_sha")
DB_TABLES = ("events", "source_status", "cycle_reports", "state")
_SKIP_FILES = (".sqlite3", ".sqlite3-wal", ".sqlite3-shm")


def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, (bytes, bytearray)):
        return {"sha256": hashlib.sha256(bytes(value)).hexdigest(), "bytes": len(value)}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((jsonable(item) for item in value), key=repr)
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    return repr(value)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot_tree(root: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name.endswith(_SKIP_FILES):
            continue
        data = path.read_bytes()
        out[path.relative_to(root).as_posix()] = {"sha256": digest(data), "bytes": len(data)}
    return out


def read_baseline(run_dir: Path, task_id: str) -> Any:
    path = config.data_paths(run_dir).baseline / (task_id + ".json")
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {"__unreadable__": path.read_text(encoding="utf-8", errors="replace")[:400]}


def read_db(conn: sqlite3.Connection) -> dict[str, Any]:
    out: dict[str, Any] = {"counts": {}, "state": {}}
    for table in DB_TABLES:
        try:
            out["counts"][table] = conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        except sqlite3.Error:
            out["counts"][table] = None
    try:
        rows = conn.execute("SELECT key, value FROM state ORDER BY key").fetchall()
    except sqlite3.Error:
        rows = []
    for key, value in rows:
        try:
            out["state"][str(key)] = json.loads(value)
        except (TypeError, ValueError):
            out["state"][str(key)] = str(value)
    return out


@contextlib.contextmanager
def frozen_clock(now: str, module: ModuleType | None = None) -> Iterator[None]:
    """把「现在几点」钉死。

    基线里有 full_at 这类由 now_iso() 写的时间戳，不钉死的话两版跑在不同秒就会
    各写各的，差异全是噪声。now_iso 在三个模块各绑了一份名字，逐个换掉。
    """
    holders = [(store, "now_iso"), (evidence, "now_iso")]
    if module is not None and hasattr(module, "now_iso"):
        holders.append((module, "now_iso"))
    originals = [(holder, name, getattr(holder, name)) for holder, name in holders]
    for holder, name, _old in originals:
        setattr(holder, name, lambda: now)
    try:
        yield
    finally:
        for holder, name, old in originals:
            setattr(holder, name, old)


FIXED_UUID = "00000000000040008000000000000000"


@contextlib.contextmanager
def frozen_uuid() -> Iterator[None]:
    """把 uuid4 钉死：有的任务首次运行会随机生成一个 id 写进基线再拼进请求 URL
    （platform 的 banner_did）。不钉死，从空状态起跑时 URL 每次都不一样，回放全变
    miss，那条路就等于没测。
    """
    original = uuid.uuid4
    uuid.uuid4 = lambda: uuid.UUID(FIXED_UUID)  # type: ignore[assignment]
    try:
        yield
    finally:
        uuid.uuid4 = original  # type: ignore[assignment]


@contextlib.contextmanager
def no_sleep() -> Iterator[None]:
    """回放不该把时间花在退避等待上：重试次数、顺序、结果都不受 sleep 影响。"""
    origin = time.sleep
    time.sleep = lambda *_args, **_kwargs: None
    try:
        yield
    finally:
        time.sleep = origin


def outcome_payload(outcome: Any) -> dict[str, Any]:
    results = []
    for item in getattr(outcome, "results", []):
        row = {name: jsonable(getattr(item, name, None)) for name in RESULT_FIELDS}
        row["signals"] = jsonable(getattr(item, "signals", []))
        results.append(row)
    blobs = [{"path": str(blob.get("path")), **jsonable(blob.get("data") or b"")}
             for blob in (getattr(outcome, "evidence_blobs", None) or [])]
    facts = getattr(outcome, "facts_payload", None)
    return {
        "complete": bool(getattr(outcome, "complete", False)),
        "counters": jsonable(outcome.counters) if hasattr(outcome, "counters") else {},
        "cursor": getattr(outcome, "cursor", 0),
        "total": getattr(outcome, "total", 0),
        "covered": getattr(outcome, "covered", 0),
        "pass_seen": sorted(str(item) for item in (getattr(outcome, "pass_seen", None) or [])),
        "pass_seen_used": bool(getattr(outcome, "pass_seen_used", False)),
        "notes": jsonable(getattr(outcome, "notes", [])),
        "results": results,
        "observations": jsonable(getattr(outcome, "observations", {})),
        "ledger_objects": [
            {name: jsonable(getattr(item, name, None)) for name in RESULT_FIELDS}
            for item in (getattr(outcome, "ledger_objects", None) or [])
        ],
        "evidence_blobs": sorted(blobs, key=lambda row: row["path"]),
        "facts_payload": jsonable(facts) if facts is not None else None,
    }


def run(vintage: ModuleType, *, task_id: str, state_src: Path | None, run_dir: Path,
        session: Any, full: bool = False, dry_run: bool = False,
        now: str = DEFAULT_NOW, reset: bool = True) -> dict[str, Any]:
    """在独立目录里跑一轮；state_src 是起跑线（会被整份复制过来）。

    reset=False 时沿用同一个 run_dir 继续跑下一个任务——一轮真实巡检本来就是多个
    任务共用一份数据目录，累积状态才是稳态（上一轮的 etag 决定这一轮走不走 304）。
    """
    existed = run_dir.exists()
    if reset and existed:
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    # reset=False 时多个任务共用一份数据目录：只在首轮（目录原本不存在）复制起跑线，
    # 后续任务不能把前面任务写下的状态覆盖回去（P2-D2）。
    if (not existed or reset) and state_src is not None and Path(state_src).is_dir():
        shutil.copytree(state_src, run_dir, dirs_exist_ok=True)
    config.data_paths(run_dir).baseline.mkdir(parents=True, exist_ok=True)

    fetch.clear_round_deadline()
    fetch.stats_snapshot(reset=True)
    conn = store.open_db(run_dir / config.DB_FILENAME)
    task = config.task(task_id)
    try:
        with session, no_sleep(), frozen_uuid(), frozen_clock(now, vintage):
            outcome = vintage.compare_task(conn, task, data_dir=run_dir, full=full,
                                           write=True, now=now, dry_run=dry_run)
        db = read_db(conn)
    finally:
        conn.close()
    fetch.clear_round_deadline()

    return {
        "task_id": task_id,
        "outcome": outcome_payload(outcome),
        "baseline": jsonable(read_baseline(run_dir, task_id)),
        "files": snapshot_tree(run_dir),
        "db": jsonable(db),
        # 并发抓取时「谁先被调用」由线程调度决定，日志顺序天然不稳定；比对层的契约
        # 是「结果按提交顺序返回」，所以这里按内容排序后再比，比的是「发了哪些请求」。
        "requests": _ordered(getattr(session, "requests", [])),
        "misses": _ordered(getattr(session, "misses", [])),
        "unused": sorted(jsonable(session.unused_keys() if hasattr(session, "unused_keys") else [])),
        "fetch_stats": jsonable(fetch.stats_snapshot()),
    }


def _ordered(items: Any) -> list[Any]:
    return sorted(jsonable(items), key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True))
