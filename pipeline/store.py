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
import time
import uuid
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config, jsonio

# 跨来源同版本去重的时间窗：30 天内的同一个版本视为同一次发布。
# 窗口只用来挡住「很久以后官方真的重发同版本号」的情况；写成模块常量，
# 测试可以按需替换（run._version_since_iso 每次调用时读取）。
VERSION_DEDUPE_WINDOW_DAYS = 30

# 发布重试 / 死信的状态键前缀：run.py 负责写，publish.py 的心跳统计负责读，
# 两处必须用同一个口径，所以定义收在这里。
PUBLISH_ATTEMPTS_PREFIX = "publish_attempts:"
PUBLISH_DEAD_PREFIX = "publish_dead:"
# 每条事件最近一次发布 / 通知失败原因：run.py 写入，最近投递列表在这里联表读取。
DELIVERY_ERROR_PREFIX = "delivery_error:"
DELIVERY_ERROR_KEY_PREFIXES = (DELIVERY_ERROR_PREFIX + "publish:",
                               DELIVERY_ERROR_PREFIX + "notify:")

# 待判读材料的状态键前缀：判读进程读它，采集进程合并新一轮时重写它。
# rev 用来做乐观并发控制：判读期间材料被换掉时，旧结论必须作废。
JUDGE_INPUT_PREFIX = "judge_input:"
EVIDENCE_GAP_PREFIX = "evidence_gaps:"
JUDGE_ERROR_PREFIX = "judge_error:"
READ_FAILURE_PREFIX = "judge_read_failures:"
JUDGE_ALERTED_PREFIX = "judge_alerted:"
JUDGE_EXHAUSTED_PREFIX = "judge_exhausted_alerted:"

# 通知认领：判读服务与 5 分钟巡检可能同时给同一条事件发通知，发送前先用
# SQLite 写事务认领，谁认领成功谁发。记录带过期时间，进程崩了也能被别人接手。
NOTIFY_CLAIM_PREFIX = "notify_claim:"
NOTIFY_CLAIM_TTL_SECONDS = 600


class JudgeInputChanged(Exception):
    """判读期间同一事件合并了新一轮，旧结论不能再落库。"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    level         INTEGER NOT NULL,
    title         TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',
    analysis_json TEXT,
    changes_json  TEXT NOT NULL DEFAULT '[]',
    structured_json TEXT NOT NULL DEFAULT '{}',
    signal_count  INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    judged_at     TEXT,
    regraded      INTEGER NOT NULL DEFAULT 0,
    published     INTEGER NOT NULL DEFAULT 0,
    pushed        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_unjudged ON events(judged_at);
CREATE INDEX IF NOT EXISTS idx_events_source_created ON events(source, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_publish_queue ON events(created_at)
    WHERE judged_at IS NOT NULL AND published = 0;
CREATE INDEX IF NOT EXISTS idx_events_notify_queue ON events(created_at)
    WHERE published = 1 AND pushed = 0;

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

CREATE TABLE IF NOT EXISTS metrics (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    ref         TEXT NOT NULL DEFAULT '',
    ms          INTEGER NOT NULL DEFAULT 0,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_metrics_kind_at ON metrics(kind, at);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_iso(value: object) -> datetime | None:
    """ISO-8601 文本 -> datetime，Z 后缀按 UTC 处理；解析失败返回 None。

    只负责解析细节（转字符串、Z 后缀、吞异常）；是否补时区、失败后怎么
    兜底由调用方决定——各出口的口径不同，不能在这里统一。
    """
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None


def nonnegative_int(value: object) -> int:
    """信号数、重试次数共用：坏值或负数按 0 处理。"""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def open_db(path: str | Path) -> sqlite3.Connection:
    """打开（必要时创建）数据库。WAL + 外键，单进程写也够用。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # 判读拆成独立服务后（2026-12-10），判读进程和流水线进程会同时开着这个库：
    # 写入要排队等锁。默认 busy_timeout=0 会直接抛 "database is locked"，
    # 那会被当成判读失败白白消耗一次重试，所以给足 10 秒。
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    # 旧库没有变化明细列：轻量迁移，不重建表；新库由 SCHEMA 直接建好。
    columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    # 变化组有展示上限，不能替代 signal_count；旧事件没有原件指针时保留空对象。
    for name, definition in (
        ("changes_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("structured_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("signal_count", "INTEGER NOT NULL DEFAULT 0"),
        ("evidence_json", "TEXT NOT NULL DEFAULT '{}'"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE events ADD COLUMN {name} {definition}")
    conn.commit()
    return conn


_DIAGNOSTIC_SCHEMA = {
    "events": {"id", "source", "kind", "level", "title", "judged_at", "published",
               "pushed", "created_at", "updated_at", "evidence_json"},
    "state": {"key", "value"},
    "metrics": {"at", "kind", "ref", "ms", "detail_json"},
}


class ReadOnlyDatabaseError(Exception):
    """诊断目标缺失或结构不兼容。"""


def open_db_readonly(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    if not p.is_file():
        raise ReadOnlyDatabaseError("没有巡检数据库")
    if not p.stat().st_size:
        raise ReadOnlyDatabaseError("巡检数据库是空文件")

    # 不能用 immutable，正在运行的巡检可能有已提交但尚未写回主库的 WAL 数据。
    conn = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table, required in _DIAGNOSTIC_SCHEMA.items():
            if table not in tables:
                raise ReadOnlyDatabaseError("不是巡检数据库或结构不兼容")
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not required <= columns:
                raise ReadOnlyDatabaseError("巡检数据库结构不兼容")
        return conn
    except Exception:
        conn.close()
        raise


# ---------------------------------------------------------------- 事件

def upsert_event(conn: sqlite3.Connection, event: dict[str, Any]) -> None:
    """按 id 幂等写入。已存在的行不会被覆盖成「未判读」。"""
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO events (id, source, kind, level, title, summary,
                            analysis_json, changes_json, structured_json,
                            signal_count, evidence_json, judged_at, regraded,
                            published, pushed, created_at, updated_at)
        VALUES (:id, :source, :kind, :level, :title, :summary,
                NULL, :changes_json, :structured_json, :signal_count,
                :evidence_json, NULL, 0, 0, 0, :ts, :ts)
        ON CONFLICT(id) DO UPDATE SET
            level = excluded.level,
            title = excluded.title,
            summary = excluded.summary,
            changes_json = excluded.changes_json,
            structured_json = excluded.structured_json,
            signal_count = excluded.signal_count,
            -- 指针只补不清：后到的 upsert 若没有登记证据（例如重发同一条事件），
            -- 不能把已经写好的指针擦成空对象。
            evidence_json = CASE WHEN excluded.evidence_json IN ('', '{}')
                                 THEN evidence_json
                                 ELSE excluded.evidence_json END,
            updated_at = excluded.updated_at
        """,
        {
            "id": str(event["id"]),
            "source": str(event["source"]),
            "kind": str(event.get("kind") or ""),
            "level": int(event.get("level") or 0),
            "title": str(event.get("title") or ""),
            "summary": str(event.get("summary") or ""),
            "changes_json": str(event.get("changes_json") or "[]"),
            "structured_json": str(event.get("structured_json") or "{}"),
            "signal_count": nonnegative_int(event.get("signal_count")),
            "evidence_json": str(event.get("evidence_json") or "{}"),
            "ts": ts,
        },
    )
    conn.commit()


def get_event(conn: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return dict(row) if row else None


def judge_snapshot(conn: sqlite3.Connection, event_id: str) -> tuple[dict | None, dict | None]:
    row = conn.execute(
        "SELECT e.*, s.value AS judge_input FROM events e LEFT JOIN state s ON s.key = ? "
        "WHERE e.id = ?", (JUDGE_INPUT_PREFIX + event_id, event_id)).fetchone()
    if row is None:
        return None, None
    event = dict(row)
    return event, jsonio.parse_json_object(event.pop("judge_input") or "", None)


def evidence_gap_ids(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT key FROM state WHERE key GLOB ? ORDER BY key",
                        (EVIDENCE_GAP_PREFIX + "?*",))
    return [row[0][len(EVIDENCE_GAP_PREFIX):] for row in rows]


def list_unjudged(conn: sqlite3.Connection, *, queue: bool = False) -> list[dict[str, Any]]:
    """完整事件仍按需可查；队列和证据保留只取指针、重试次数，不载入正文。"""
    if not queue:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM events WHERE judged_at IS NULL ORDER BY created_at")]
    rows = conn.execute(
        "SELECT e.id, e.evidence_json, s.value FROM events e "
        "LEFT JOIN state s ON s.key = ? || e.id "
        "WHERE e.judged_at IS NULL ORDER BY e.created_at", (config.JUDGE_ATTEMPTS_PREFIX,))
    return [{"id": key, "evidence_json": refs, "attempts": nonnegative_int(raw)}
            for key, refs, raw in rows]


def find_recent_event(conn: sqlite3.Connection, id_prefix: str,
                      since: str, *, source: str) -> dict[str, Any] | None:
    """按事件 id 前缀找 `since` 之后创建的事件（D38 的 24 小时去重）。

    id 里带内容指纹，前缀命中就说明「同来源、同任务、同内容」。
    用 substr 而不是 LIKE：任务 id 里的点号不会变成通配符。
    source + created_at 走 idx_events_source_created，避免每次全表扫描；
    只取调用方真正用到的三列，不把 changes_json / structured_json 读回来。
    """
    row = conn.execute(
        """
        SELECT id, judged_at, created_at FROM events
        WHERE source = ? AND created_at >= ? AND substr(id, 1, ?) = ?
        ORDER BY created_at DESC LIMIT 1
        """,
        (source, since, len(id_prefix), id_prefix),
    ).fetchone()
    return dict(row) if row else None


def _page_candidates(
    conn: sqlite3.Connection, source: str, since: str,
) -> Iterator[tuple[str, dict[str, Any]]]:
    # 两种页面去重共用同一顺序；命中即停，不预先加载整个窗口的证据 JSON。
    rows = conn.execute(
        "SELECT id, evidence_json FROM events "
        "WHERE source = ? AND created_at >= ? ORDER BY created_at DESC",
        (str(source), str(since)),
    )
    for row in rows:
        data = jsonio.parse_json_object(row["evidence_json"])
        if data is not None:
            yield str(row["id"]), data


def find_recent_page_event(conn: sqlite3.Connection, source: str, task: str,
                           since: str, base_version: str = "") -> dict[str, Any] | None:
    # 最近一条同来源同任务、带页面版本的事件；用于「本轮没有 build_meta 信号」
    # 的补抓轮次继承版本（要求 base_version 一致，防止跨发布误并）。
    for event_id, data in _page_candidates(conn, source, since):
        if task and str(data.get("task") or "") != str(task):
            continue
        if not str(data.get("version") or "").strip():
            continue
        if base_version and str(data.get("base_version") or "") != str(base_version):
            continue
        return {"id": event_id, "version": str(data["version"])}
    return None


def find_page_version_event(conn: sqlite3.Connection, source: str, task: str,
                            version: str, since: str) -> dict[str, Any] | None:
    # since 之后、同来源同任务、同一页面版本（commit/hash）的最近事件。
    # 页面类任务的版本号在 build_meta 信号里，这里读 evidence_json 登记的 version。
    wanted = str(version or "").strip()
    if not wanted:
        return None
    for event_id, data in _page_candidates(conn, source, since):
        if str(data.get("version") or "").strip() != wanted:
            continue
        if task and str(data.get("task") or "").strip() != str(task):
            continue
        return {"id": event_id}
    return None


def _clear_publish_retry_state(conn: sqlite3.Connection, event_id: str) -> None:
    """内容重新变「待发布」时清掉旧的失败计数与死信标记。

    死信是「这条内容连续 5 次没发出去」的结论；内容已经换了，旧结论不能继续挡住
    新内容。不清理的话，合并轮 / 回填轮把 published 置 0 后仍会被当成死信跳过。
    """
    for prefix in (PUBLISH_ATTEMPTS_PREFIX, PUBLISH_DEAD_PREFIX):
        conn.execute("DELETE FROM state WHERE key = ?", (prefix + str(event_id),))


def _clear_judge_failures(conn: sqlite3.Connection, event_id: str) -> None:
    prefixes = (config.JUDGE_ATTEMPTS_PREFIX, JUDGE_ERROR_PREFIX, READ_FAILURE_PREFIX,
                JUDGE_ALERTED_PREFIX, JUDGE_EXHAUSTED_PREFIX)
    conn.executemany("DELETE FROM state WHERE key = ?", [(p + event_id,) for p in prefixes])


def merge_event_round(conn: sqlite3.Connection, event_id: str, *,
                      changes_json: str, evidence_json: str,
                      signal_count: int, judge_input: str | None = None) -> None:
    # 把同一页面版本的后一轮变化并进已有事件，并让它重新判读 / 重新上站。
    # 判读结论必须重算：旧结论只看过前一轮的不完整材料。pushed 不动，避免重复通知。
    with _immediate(conn):
        conn.execute(
            "UPDATE events SET changes_json = ?, evidence_json = ?, signal_count = ?, "
            "judged_at = NULL, published = 0, updated_at = ? WHERE id = ?",
            (str(changes_json or "[]"), str(evidence_json or "{}"),
             nonnegative_int(signal_count), now_iso(), str(event_id)),
        )
        if judge_input is not None:
            conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                         (JUDGE_INPUT_PREFIX + event_id, judge_input))
            conn.execute("DELETE FROM state WHERE key = ?", (EVIDENCE_GAP_PREFIX + event_id,))
            _clear_judge_failures(conn, event_id)
        _clear_publish_retry_state(conn, event_id)


def retarget_candidate(conn: sqlite3.Connection, event_ids: list[str], refs: dict,
                       version: str) -> None:
    with _immediate(conn):
        for event_id in event_ids:
            event, data = judge_snapshot(conn, event_id)
            current = jsonio.parse_json_object((event or {}).get("evidence_json"), {})
            if any(current.get(key) != refs[key] for key in ("source", "task", "stage", "round", "files")):
                continue
            current["round"] = version
            if current.get("rounds"):
                current["rounds"] = [version if name == refs["round"] else name
                                     for name in current["rounds"]]
            conn.execute("UPDATE events SET evidence_json = ? WHERE id = ?",
                         (json.dumps(current, ensure_ascii=False), event_id))
            if data is not None:
                data["rev"] = uuid.uuid4().hex
                conn.execute("UPDATE state SET value = ? WHERE key = ?",
                             (json.dumps(data, ensure_ascii=False), JUDGE_INPUT_PREFIX + event_id))


def _structured_object(raw: object) -> dict[str, Any]:
    """structured_json 列 -> 字典；坏数据 / 缺列一律当空对象，不影响主流程。"""
    parsed = jsonio.parse_json_object(raw, {})
    return parsed if isinstance(parsed, dict) else {}


def normalize_version(value: object) -> str:
    """版本号归一化：GitHub tag / npm 版本 / 桌面端版本统一成可比较形态。

    去首尾空白、去掉前缀 ``v`` / ``V`` 或 ``dsh-v`` / ``DSH-V``、转小写。
    ``dsh-v`` 是这条链路 GitHub release 的真实 tag 前缀（旧链路
    ``webwatch/dsh_updates.py`` 的 ``RELEASE_PREFIX``，新链路的 compare 测试
    也用 ``dsh-v0.3.0``）；不剥掉它，GitHub 与 npm 的同版本就永远匹配不上。
    空值 / 非字符串一律返回空串——版本号来自外部接口，这里**绝不抛异常**。
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    lowered = text.lower()
    for prefix in ("dsh-v", "v"):
        if lowered.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    return text.lower()


def find_version_event(
    conn: sqlite3.Connection, version: object, since: str, *,
    exclude_source: str | None = None,
    task_ids: Collection[str] | None = None,
) -> dict[str, Any] | None:
    """找 `since` 之后、structured_json 里 tag / version 等于该版本的事件。

    与 `find_pending_release_event` 的区别是**不按任务 id 前缀圈定范围**：
    同一个版本可能先由 npm 发布、后由 GitHub release 带着更新日志到达，
    跨来源去重要靠它把两条记录并成一条。`task_ids` 只用于把候选圈在发版类
    任务内：窗口里可能先有新版本相同的手机 App 事件，不能让它挡住真正要合并的
    发版事件（查询按创建时间倒序，见一个就返回）。

    structured_json 逐行 `json.loads`（不依赖 SQLite 的 JSON1 扩展，老库不一定
    编进 json_extract）；`exclude_source` 按 events.source 列排除（来源维度，
    不是任务维度）。返回 `{id, source, structured_json}` 或 None。
    """
    wanted = normalize_version(version)
    if not wanted:
        return None
    sql = "SELECT id, source, structured_json FROM events WHERE created_at >= ?"
    params: list[Any] = [str(since)]
    if exclude_source:
        sql += " AND source != ?"
        params.append(str(exclude_source))
    sql += " ORDER BY created_at DESC"
    for row in conn.execute(sql, params):
        if task_ids is not None and event_task_id(row["id"]) not in task_ids:
            continue
        data = _structured_object(row["structured_json"])
        for key in ("tag", "version"):
            if normalize_version(data.get(key)) == wanted:
                return {
                    "id": str(row["id"]),
                    "source": str(row["source"]),
                    "structured_json": str(row["structured_json"] or "{}"),
                }
    return None


def event_task_id(event_id: object) -> str:
    """事件 id（pipeline:来源:任务:指纹:日期）-> 任务 id；形状不符返回空串。"""
    parts = str(event_id or "").split(":")
    if len(parts) >= 3 and parts[0] == "pipeline":
        return parts[2]
    return ""


def find_pending_release_event(
    conn: sqlite3.Connection, id_prefix: str, since: str, tag: str, *,
    source: str,
) -> dict[str, Any] | None:
    """找「同来源同任务、同 tag、还没写更新日志」的事件（D2 回填用）。

    官方先发版本、后补说明时，body 从空变有会换内容指纹；这条查询让 run.py
    认出「这是同一版本的补充说明」，回填旧事件而不是再建一条同版本事件。
    已经有 release_note 的不算命中：说明回填过了，再命中会反复重发。
    id 前缀里带着来源和任务 id，和 find_recent_event 一样用 substr（点号不会
    变成通配符）；24 小时内单个任务的事件通常只有个位数，逐行读 structured_json
    比依赖 SQLite 的 JSON1 扩展更稳（旧库不一定编进 json_extract）。
    """
    wanted = str(tag or "").strip()
    if not wanted:
        return None
    rows = conn.execute(
        """
        SELECT id, structured_json FROM events
        WHERE source = ? AND created_at >= ? AND substr(id, 1, ?) = ?
        ORDER BY created_at DESC
        """,
        (source, since, len(id_prefix), id_prefix),
    )
    for row in rows:
        data = _structured_object(row["structured_json"])
        if str(data.get("tag") or "").strip() != wanted:
            continue
        note = data.get("release_note")
        if isinstance(note, dict) and note.get("blocks"):
            continue
        return dict(row)
    return None


def reopen_event(
    conn: sqlite3.Connection, event_id: str, structured_json: str,
) -> None:
    """回填后让事件重新上站：只更新 structured_json，并把 published 置 0。

    判读结论不动：judged_at / analysis_json / title / summary 保持原样，下一轮
    不用再花一次 AI 判读；pushed 也不动，已经播报过的不重复推送。站点 ingest
    是 upsert，重发同一条 id 只会更新原事件，不会新增。
    """
    conn.execute(
        "UPDATE events SET structured_json = ?, published = 0, updated_at = ? WHERE id = ?",
        (str(structured_json or "{}"), now_iso(), event_id),
    )
    _clear_publish_retry_state(conn, event_id)
    conn.commit()


def list_publishable(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """只列待上站的编号，发布前逐条读取最新正文。"""
    return [dict(row) for row in conn.execute(
        "SELECT id FROM events WHERE judged_at IS NOT NULL AND published = 0 ORDER BY created_at"
    )]


@contextmanager
def _immediate(conn: sqlite3.Connection):
    """写事务：先提交调用方未提交的读，再拿 IMMEDIATE 锁；异常统一回滚。"""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _check_judge_rev(conn: sqlite3.Connection, event_id: str, expected_rev: str) -> None:
    current = jsonio.parse_json_object(
        state_get(conn, JUDGE_INPUT_PREFIX + str(event_id), ""), {})
    if str(current.get("rev") or "") != str(expected_rev):
        raise JudgeInputChanged(str(event_id))


def update_gap(conn: sqlite3.Connection, event_id: str, expected_rev: str, gap: str) -> None:
    with _immediate(conn):
        _check_judge_rev(conn, event_id, expected_rev)
        conn.execute("UPDATE state SET value = ? WHERE key = ?",
                     (gap, EVIDENCE_GAP_PREFIX + event_id))


def record_read_failure(conn: sqlite3.Connection, event_id: str, expected_rev: str,
                        reason: str) -> int:
    with _immediate(conn):
        _check_judge_rev(conn, event_id, expected_rev)
        key = READ_FAILURE_PREFIX + event_id
        count = nonnegative_int(state_get(conn, key, "0")) + 1
        attempt_key = config.JUDGE_ATTEMPTS_PREFIX + event_id
        attempts = nonnegative_int(state_get(conn, attempt_key, "0"))
        updates = [(key, str(count)), (JUDGE_ERROR_PREFIX + event_id, reason)]
        if count > config.JUDGE_MAX_ATTEMPTS:
            attempts += 1
            updates.append((attempt_key, str(attempts)))
        conn.executemany("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", updates)
        return attempts


def record_judge_failure(conn: sqlite3.Connection, event_id: str, expected_rev: str,
                         *, gap: str | None, partial: bool, attempts: int) -> None:
    with _immediate(conn):
        _check_judge_rev(conn, event_id, expected_rev)
        if gap is not None:
            conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                         (EVIDENCE_GAP_PREFIX + event_id, gap))
        elif not partial:
            conn.execute("DELETE FROM state WHERE key = ?", (EVIDENCE_GAP_PREFIX + event_id,))
        conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                     (config.JUDGE_ATTEMPTS_PREFIX + event_id, str(attempts)))


def set_analysis(
    conn: sqlite3.Connection,
    event_id: str,
    analysis: dict[str, Any],
    level: int,
    *,
    regraded: bool = False,
    title: str | None = None,
    summary: str | None = None,
    expected_rev: str | None = None,
    evidence_gap: str | None = None,
) -> bool:
    """写入 AI 判读结果（同时可能改级别）。写进去才允许上站。

    expected_rev 不为 None 时做乐观并发控制：只有判读材料还是判读开始时那一份
    （rev 相同）才落库，否则抛 JudgeInputChanged。判读一条要几十秒到几分钟，
    这期间采集进程可能把同一页面的新一轮变化并进事件；旧结论不能覆盖新内容。
    """
    ts = now_iso()
    sql = """
        UPDATE events SET
            analysis_json = ?,
            judged_at = ?,
            level = ?,
            regraded = ?,
            title = COALESCE(?, title),
            summary = COALESCE(?, summary),
            updated_at = ?
        WHERE id = ?
        """
    params = (
        json.dumps(analysis, ensure_ascii=False),
        ts,
        int(level),
        1 if regraded else 0,
        title,
        summary,
        ts,
        event_id,
    )
    # BEGIN IMMEDIATE 把「读材料版本 + 写结论」放进同一个写事务：采集进程
    # 的合并要么在事务前完成（rev 不同 → 作废），要么在事务后发生（会重写材料）。
    with _immediate(conn):
        if expected_rev is not None:
            _check_judge_rev(conn, event_id, expected_rev)
            if state_get(conn, EVIDENCE_GAP_PREFIX + str(event_id), ""):
                # 重判成功才替换已确认的部分结论，保留 pushed，避免重复通知。
                conn.execute("UPDATE events SET published = 0 WHERE id = ?", (event_id,))
                _clear_publish_retry_state(conn, event_id)
        conn.execute(sql, params)
        _clear_judge_failures(conn, event_id)
        if evidence_gap is not None:
            conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                         (EVIDENCE_GAP_PREFIX + str(event_id), evidence_gap))
        elif expected_rev is not None:
            conn.execute("DELETE FROM state WHERE key = ?", (EVIDENCE_GAP_PREFIX + str(event_id),))
    return True


def delete_judge_input_if_rev(
    conn: sqlite3.Connection, event_id: str, expected_rev: str,
) -> None:
    """判读成功后删材料；只删判读开始时那一份，判读期间被合并的新材料必须留着。

    旧材料没有 rev（升级前的数据）时 expected_rev 为空串：只有当前材料也没有
    rev 才删，合并轮写入的新材料带 rev，不会被误删。
    """
    key = JUDGE_INPUT_PREFIX + str(event_id)
    with _immediate(conn):
        current = jsonio.parse_json_object(state_get(conn, key, ""), {})
        if str(current.get("rev") or "") == str(expected_rev or ""):
            conn.execute("DELETE FROM state WHERE key = ?", (key,))


def mark_published(
    conn: sqlite3.Connection,
    event_id: str,
    *,
    expected: dict[str, Any] | None = None,
) -> bool:
    ts = now_iso()
    if expected is None:
        cursor = conn.execute(
            "UPDATE events SET published = 1, updated_at = ? WHERE id = ?",
            (ts, event_id),
        )
        conn.commit()
        return cursor.rowcount == 1
    fields = (
        "judged_at", "analysis_json", "changes_json", "structured_json",
        "level", "title", "summary",
    )
    predicates = " AND ".join(f"{field} IS ?" for field in fields)
    params = [expected.get(field) for field in fields]
    cursor = conn.execute(
        "UPDATE events SET published = 1, updated_at = ? "
        f"WHERE id = ? AND judged_at IS NOT NULL AND {predicates}",
        (ts, str(event_id), *params),
    )
    conn.commit()
    return cursor.rowcount == 1


def mark_pushed(conn: sqlite3.Connection, event_id: str) -> None:
    conn.execute(
        "UPDATE events SET pushed = 1, updated_at = ? WHERE id = ?",
        (now_iso(), event_id),
    )
    conn.commit()


def claim_notify(conn: sqlite3.Connection, event_id: str, *,
                 ttl_seconds: int = NOTIFY_CLAIM_TTL_SECONDS,
                 now: float | None = None) -> bool:
    """认领一条事件的通知发送权；True=本进程发，False=别的进程正在发。

    判读服务与 5 分钟巡检是两个进程，`pushed` 的「读-发-写」不是原子的：
    两边同时读到 pushed=0 就会各发一遍。认领用 SQLite 写事务做跨进程互斥；
    记录带过期时间，进程崩了最多 ttl 秒后下一轮可以接手，不会永久卡住。
    发送结束（成功或失败）都要 release_notify。
    """
    stamp = int(now if now is not None else time.time())
    key = NOTIFY_CLAIM_PREFIX + str(event_id)
    with _immediate(conn):
        held = state_get(conn, key)
        if held:
            try:
                held_since = int(held)
            except ValueError:
                held_since = 0
            if stamp - held_since < ttl_seconds:
                return False  # 尚未写入，无需抛异常回滚。
        conn.execute(
            "INSERT INTO state(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(stamp)),
        )
        return True


def release_notify(conn: sqlite3.Connection, event_id: str) -> None:
    state_delete(conn, NOTIFY_CLAIM_PREFIX + str(event_id))


def list_undelivered(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """只取 QQ 合并卡片所需字段，逐条推送在认领后重新读事件。"""
    return [dict(row) for row in conn.execute(
        "SELECT id, source, created_at, level, analysis_json, published, pushed "
        "FROM events WHERE published = 1 AND pushed = 0 ORDER BY created_at"
    )]


def list_recent_events(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    """最近事件（交付查询用）：先按原口径取最近 limit 条，再联表带出失败原因。"""
    # 外层按 rowid 兜底同秒插入顺序；显式列名避免把 rid 带出。
    rows = conn.execute(
        """
        SELECT e.id, e.source, e.kind, e.level, e.title, e.judged_at, e.published,
               e.pushed, e.created_at, e.updated_at,
               sp.value AS publish_error, sn.value AS notify_error
        FROM (
            SELECT rowid AS rid, id, source, kind, level, title, judged_at, published,
                   pushed, created_at, updated_at
            FROM events ORDER BY created_at DESC LIMIT ?
        ) e
        LEFT JOIN state sp ON sp.key = ? || e.id
        LEFT JOIN state sn ON sn.key = ? || e.id
        ORDER BY e.created_at DESC, e.rid
        """,
        (max(1, int(limit)), *DELIVERY_ERROR_KEY_PREFIXES),
    )
    return [dict(row) for row in rows]


def get_delivery_event(conn: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
    """单条投递查询：只取展示字段与重试 / 死信 / 两类错误，不载入事件正文。"""
    row = conn.execute(
        """
        SELECT e.id, e.title, e.source, e.level, e.created_at, e.judged_at,
               e.published, e.pushed,
               sa.value AS publish_attempts, sd.value AS publish_dead,
               sp.value AS publish_error, sn.value AS notify_error
        FROM events e
        LEFT JOIN state sa ON sa.key = ? || e.id
        LEFT JOIN state sd ON sd.key = ? || e.id
        LEFT JOIN state sp ON sp.key = ? || e.id
        LEFT JOIN state sn ON sn.key = ? || e.id
        WHERE e.id = ?
        """,
        (PUBLISH_ATTEMPTS_PREFIX, PUBLISH_DEAD_PREFIX, *DELIVERY_ERROR_KEY_PREFIXES, event_id),
    ).fetchone()
    return dict(row) if row else None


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
    rows = conn.execute("SELECT * FROM source_status ORDER BY source")
    return [dict(row) for row in rows]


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
    # 读坏返回 None：要和「合法的空对象」区分开（调用方据此判断这个任务跑过没有）。
    return jsonio.parse_json_object(raw, None)


def list_task_status(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """列出所有任务最近一次结果（state 表 task_status:<id>），按 task_id 排序。

    心跳要把「采集异常」推给站点，需要一次拿到全部任务错误；单独用
    get_task_status() 得先知道 task_id，漏一个任务就少报一条。
    """
    rows = conn.execute(
        "SELECT key, value FROM state WHERE key GLOB 'task_status:*' ORDER BY key"
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        item = jsonio.parse_json_object(row["value"])
        if item is None:
            continue
        item["task_id"] = str(row["key"])[len("task_status:"):]
        out.append(item)
    return out


# ---------------------------------------------------------------- 每轮对比报告

def begin_cycle(
    conn: sqlite3.Connection,
    *,
    cycle_at: str,
    source: str,
    detail: dict[str, Any] | None = None,
) -> int:
    """任务开跑前先落一行「已开始」，返回行 id（C-09）。

    以前只有跑完才写 cycle_reports：进程被 SIGKILL、或在 _persist 之前抛异常时，
    这一轮在库里完全不存在，事后只能靠日志猜。先写一行 complete=0，跑完由
    record_cycle(cycle_id=...) 原地更新；没跑完的行会一直留着，D24 的
    cycle_is_complete 因此不会再把它当成「这轮看过了」。
    """
    payload = dict(detail or {})
    payload["started"] = True
    cursor = conn.execute(
        """
        INSERT INTO cycle_reports (cycle_at, source, detail_json)
        VALUES (?, ?, ?)
        """,
        (cycle_at, source, json.dumps(payload, ensure_ascii=False)),
    )
    conn.commit()
    return int(cursor.lastrowid or 0)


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
    cycle_id: int | None = None,
) -> None:
    """写本轮对比报告。

    cycle_id 给出时原地更新 begin_cycle() 写下的那一行（C-09）；行已经不在了
    （被清理 / 事务回滚）就退化成一次 INSERT，报告不能因此丢掉。
    """
    values = (
        cycle_at, source, checked, changed, unchanged,
        failed, parse_failed, 1 if complete else 0,
        json.dumps(detail or {}, ensure_ascii=False),
    )
    if cycle_id:
        cursor = conn.execute(
            """
            UPDATE cycle_reports SET
                cycle_at = ?, source = ?, checked = ?, changed = ?, unchanged = ?,
                failed = ?, parse_failed = ?, complete = ?, detail_json = ?
            WHERE id = ?
            """,
            (*values, int(cycle_id)),
        )
        if int(cursor.rowcount or 0) > 0:
            conn.commit()
            return
    conn.execute(
        """
        INSERT INTO cycle_reports
            (cycle_at, source, checked, changed, unchanged, failed, parse_failed, complete, detail_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    conn.commit()


def prune_cycle_reports(conn: sqlite3.Connection, keep_days: int) -> int:
    """删除过期巡检记录（第 6 条）：不清理约 3.5 MB/天，无限增长。

    `cycle_at` 都是本机 now_iso() 写的同一种 ISO 格式，字符串比较即可；
    用 idx_cycle_at 做范围删除，不会整表扫。测试里的 "c1" 这类值不会被误删。
    """
    return _prune_before(conn, "DELETE FROM cycle_reports WHERE cycle_at < ?", keep_days)


def mark_cycle_incomplete(conn: sqlite3.Connection, cycle_id: int | None,
                          note: str = "") -> None:
    """把已写入的巡检报告改回不完整：后续落盘失败时用，避免报告说完整、任务状态说失败。"""
    if not cycle_id:
        return
    row = conn.execute(
        "SELECT detail_json FROM cycle_reports WHERE id = ?", (int(cycle_id),)
    ).fetchone()
    if row is None:
        return
    detail = jsonio.parse_json_object(row["detail_json"], {})
    notes = detail.get("notes")
    notes = [str(item) for item in notes] if isinstance(notes, list) else []
    if note and note not in notes:
        notes = [note, *notes][:5]
    detail["notes"] = notes
    conn.execute(
        "UPDATE cycle_reports SET complete = 0, detail_json = ? WHERE id = ?",
        (json.dumps(detail, ensure_ascii=False), int(cycle_id)),
    )
    conn.commit()


def _prune_before(conn: sqlite3.Connection, sql: str, keep_days: int) -> int:
    days = max(1, int(keep_days))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).astimezone()
    cursor = conn.execute(sql, (cutoff.isoformat(timespec="seconds"),))
    conn.commit()
    return max(0, cursor.rowcount)


def record_metric(conn: sqlite3.Connection, kind: str, ref: str, ms: int,
                  detail: dict[str, Any] | None = None) -> None:
    """记一条耗时（判读 / 上站各一条）：只用来观察分布，不参与任何判定。"""
    conn.execute(
        "INSERT INTO metrics (at, kind, ref, ms, detail_json) VALUES (?, ?, ?, ?, ?)",
        (now_iso(), str(kind), str(ref or ""), max(0, int(ms)),
         json.dumps(detail or {}, ensure_ascii=False, separators=(",", ":"))),
    )
    conn.commit()


def metrics_since(conn: sqlite3.Connection, since: str,
                  kind: str | None = None) -> list[dict[str, Any]]:
    """按时间窗取埋点行（含 since）；kind 为空表示所有类型。"""
    sql = "SELECT at, kind, ref, ms, detail_json FROM metrics WHERE at >= ?"
    args: list[Any] = [since]
    if kind:
        sql += " AND kind = ?"
        args.append(str(kind))
    rows = conn.execute(sql + " ORDER BY at", args)
    return [dict(row) for row in rows]


def prune_metrics(conn: sqlite3.Connection, keep_days: int) -> int:
    """删掉过期埋点：一天几十条，但没必要永久留着。"""
    return _prune_before(conn, "DELETE FROM metrics WHERE at < ?", keep_days)


def cycle_changed_since(conn: sqlite3.Connection, source: str, *,
                        since: str, before: str = "") -> int:
    """统计某来源在一段时间内「巡检报过多少处变化」（D26 对账用）。

    since 含、before 不含，方便把「本次全量轮自己刚写的报告」排除掉：
    否则全量轮一发现变化就会把自己算成「当天巡检已经报过」，漏报永远查不出来。
    """
    sql = ("SELECT COALESCE(SUM(changed), 0) FROM cycle_reports "
           "WHERE source = ? AND cycle_at >= ?")
    params: list[object] = [str(source), str(since)]
    if before:
        sql += " AND cycle_at < ?"
        params.append(str(before))
    row = conn.execute(sql, params).fetchone()
    return max(0, int(row[0] or 0))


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
    with conn:
        conn.execute("DELETE FROM state WHERE key = ?", (key,))


def state_delete_many(conn: sqlite3.Connection, keys: Collection[str]) -> None:
    """按精确键集合一次删除并提交。"""
    if not keys:
        return
    placeholders = ",".join("?" for _ in keys)
    with conn:
        conn.execute(f"DELETE FROM state WHERE key IN ({placeholders})", tuple(keys))
