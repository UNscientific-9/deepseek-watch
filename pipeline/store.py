"""唯一存储：一个 SQLite 库装下事件、来源状态、每轮对比报告。

设计（2026-12-01 口径）：
    - 事件永久保存（D39）；证据大文件另存目录，库里只记路径。
    - `judged_at` 为空 = 还没 AI 判读；这种事件**不许上站、不许推送**（D5）。
    - `cycle_reports` 记录每轮「比了多少、成功多少、失败多少」，
      「没有变化」只有在 `complete=1` 时才成立（D23/D24）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    level         INTEGER NOT NULL,
    title         TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',
    analysis_json TEXT,
    judged_at     TEXT,
    regraded      INTEGER NOT NULL DEFAULT 0,
    published     INTEGER NOT NULL DEFAULT 0,
    pushed        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_unjudged ON events(judged_at);
CREATE INDEX IF NOT EXISTS idx_events_source_created ON events(source, created_at DESC);

CREATE TABLE IF NOT EXISTS source_status (
    source       TEXT PRIMARY KEY,
    status       TEXT NOT NULL DEFAULT 'unknown',
    last_ok_at   TEXT,
    last_error   TEXT NOT NULL DEFAULT '',
    detail_json  TEXT NOT NULL DEFAULT '{}',
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cycle_reports (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_at      TEXT NOT NULL,
    source        TEXT NOT NULL,
    checked       INTEGER NOT NULL DEFAULT 0,
    changed       INTEGER NOT NULL DEFAULT 0,
    unchanged     INTEGER NOT NULL DEFAULT 0,
    failed        INTEGER NOT NULL DEFAULT 0,
    parse_failed  INTEGER NOT NULL DEFAULT 0,
    complete      INTEGER NOT NULL DEFAULT 0,
    detail_json   TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_cycle_at ON cycle_reports(cycle_at);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def open_db(path: str | Path) -> sqlite3.Connection:
    """打开（必要时创建）数据库。WAL + 外键，单进程写也够用。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


# ---------------------------------------------------------------- 事件

def upsert_event(conn: sqlite3.Connection, event: dict[str, Any]) -> None:
    """按 id 幂等写入。已存在的行不会被覆盖成「未判读」。"""
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO events (id, source, kind, level, title, summary,
                            analysis_json, judged_at, regraded,
                            published, pushed, created_at, updated_at)
        VALUES (:id, :source, :kind, :level, :title, :summary,
                NULL, NULL, 0, 0, 0, :ts, :ts)
        ON CONFLICT(id) DO UPDATE SET
            level = excluded.level,
            title = excluded.title,
            summary = excluded.summary,
            updated_at = excluded.updated_at
        """,
        {
            "id": str(event["id"]),
            "source": str(event["source"]),
            "kind": str(event.get("kind") or ""),
            "level": int(event.get("level") or 0),
            "title": str(event.get("title") or ""),
            "summary": str(event.get("summary") or ""),
            "ts": ts,
        },
    )
    conn.commit()


def get_event(conn: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return dict(row) if row else None


def list_unjudged(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """待 AI 判读的事件。D5：这些不许上站、不许推送。"""
    rows = conn.execute(
        "SELECT * FROM events WHERE judged_at IS NULL ORDER BY created_at"
    ).fetchall()
    return [dict(r) for r in rows]


def find_recent_event(conn: sqlite3.Connection, id_prefix: str,
                      since: str) -> dict[str, Any] | None:
    """按事件 id 前缀找 `since` 之后创建的事件（D38 的 24 小时去重）。

    id 里带内容指纹，前缀命中就说明「同来源、同任务、同内容」。
    用 substr 而不是 LIKE：任务 id 里的点号不会变成通配符。
    """
    row = conn.execute(
        """
        SELECT * FROM events
        WHERE substr(id, 1, ?) = ? AND datetime(created_at) >= datetime(?)
        ORDER BY created_at DESC LIMIT 1
        """,
        (len(id_prefix), id_prefix, since),
    ).fetchone()
    return dict(row) if row else None


def list_publishable(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """已判读但还没上站的事件。"""
    rows = conn.execute(
        "SELECT * FROM events WHERE judged_at IS NOT NULL AND published = 0 ORDER BY created_at"
    ).fetchall()
    return [dict(r) for r in rows]


def set_analysis(
    conn: sqlite3.Connection,
    event_id: str,
    analysis: dict[str, Any],
    level: int,
    *,
    regraded: bool = False,
    title: str | None = None,
    summary: str | None = None,
) -> None:
    """写入 AI 判读结果（同时可能改级别）。写进去才允许上站。"""
    ts = now_iso()
    conn.execute(
        """
        UPDATE events SET
            analysis_json = ?,
            judged_at = ?,
            level = ?,
            regraded = ?,
            title = COALESCE(?, title),
            summary = COALESCE(?, summary),
            updated_at = ?
        WHERE id = ?
        """,
        (
            json.dumps(analysis, ensure_ascii=False),
            ts,
            int(level),
            1 if regraded else 0,
            title,
            summary,
            ts,
            event_id,
        ),
    )
    conn.commit()


def mark_published(conn: sqlite3.Connection, event_id: str) -> None:
    conn.execute(
        "UPDATE events SET published = 1, updated_at = ? WHERE id = ?",
        (now_iso(), event_id),
    )
    conn.commit()


def mark_pushed(conn: sqlite3.Connection, event_id: str) -> None:
    conn.execute(
        "UPDATE events SET pushed = 1, updated_at = ? WHERE id = ?",
        (now_iso(), event_id),
    )
    conn.commit()


def list_undelivered(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """已上站但还没推送的（D30 送达确认）。"""
    rows = conn.execute(
        "SELECT * FROM events WHERE published = 1 AND pushed = 0 ORDER BY created_at"
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 来源状态

def set_source_status(
    conn: sqlite3.Connection,
    source: str,
    status: str,
    *,
    error: str = "",
    detail: dict[str, Any] | None = None,
    ok: bool | None = None,
) -> None:
    ts = now_iso()
    if ok is None:
        ok = status == "ok"
    conn.execute(
        """
        INSERT INTO source_status (source, status, last_ok_at, last_error, detail_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source) DO UPDATE SET
            status = excluded.status,
            last_ok_at = COALESCE(excluded.last_ok_at, source_status.last_ok_at),
            last_error = excluded.last_error,
            detail_json = excluded.detail_json,
            updated_at = excluded.updated_at
        """,
        (
            source,
            status,
            ts if ok else None,
            error,
            json.dumps(detail or {}, ensure_ascii=False),
            ts,
        ),
    )
    conn.commit()


def get_source_status(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM source_status ORDER BY source").fetchall()
    return [dict(r) for r in rows]


def set_task_status(
    conn: sqlite3.Connection,
    task_id: str,
    status: str,
    *,
    error: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    """记住每个任务最后一次结果；来源状态按所有任务聚合，避免短周期任务洗掉长周期失败。"""
    payload = {
        "status": status,
        "error": error,
        "detail": detail or {},
        "updated_at": now_iso(),
    }
    state_set(conn, "task_status:" + task_id,
              json.dumps(payload, ensure_ascii=False))


def get_task_status(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    raw = state_get(conn, "task_status:" + task_id, "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- 每轮对比报告

def record_cycle(
    conn: sqlite3.Connection,
    *,
    cycle_at: str,
    source: str,
    checked: int,
    changed: int,
    unchanged: int,
    failed: int,
    parse_failed: int,
    complete: bool,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO cycle_reports
            (cycle_at, source, checked, changed, unchanged, failed, parse_failed, complete, detail_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cycle_at, source, checked, changed, unchanged,
            failed, parse_failed, 1 if complete else 0,
            json.dumps(detail or {}, ensure_ascii=False),
        ),
    )
    conn.commit()


def prune_cycle_reports(conn: sqlite3.Connection, keep_days: int) -> int:
    """删除过期巡检记录（第 6 条）：不清理约 3.5 MB/天，无限增长。

    `cycle_at` 都是本机 now_iso() 写的同一种 ISO 格式，字符串比较即可；
    用 idx_cycle_at 做范围删除，不会整表扫。测试里的 "c1" 这类值不会被误删。
    """
    days = max(1, int(keep_days))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).astimezone()
    cursor = conn.execute(
        "DELETE FROM cycle_reports WHERE cycle_at < ?",
        (cutoff.isoformat(timespec="seconds"),),
    )
    conn.commit()
    return max(0, int(cursor.rowcount or 0))


def cycle_is_complete(conn: sqlite3.Connection, cycle_at: str,
                      sources: tuple[str, ...] | None = None) -> bool:
    """D24：「没有变化」只有在全部来源都 complete 时才成立。

    sources 给出「本轮应该出现的来源」：只查已写入的行会把「某个来源压根没跑」
    当成完整——那是假的「我们全看过了」。
    """
    rows = conn.execute(
        "SELECT source, complete FROM cycle_reports WHERE cycle_at = ?", (cycle_at,)
    ).fetchall()
    if not rows:
        return False
    if sources:
        present = {str(r["source"]) for r in rows}
        missing = [s for s in sources if s not in present]
        if missing:
            return False
    return all(int(r["complete"]) == 1 for r in rows)


# ---------------------------------------------------------------- 状态键值

def state_get(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def state_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def state_delete(conn: sqlite3.Connection, key: str) -> None:
    """删除状态键。判读成功后清掉证据包 / 告警标记，避免状态表无限增长。"""
    conn.execute("DELETE FROM state WHERE key = ?", (key,))
    conn.commit()
