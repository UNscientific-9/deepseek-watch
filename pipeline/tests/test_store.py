"""统一存储自测：事件生命周期、待判读门禁、每轮对比报告。"""

from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pipeline import store

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"

# 加 structured_json 之前的事件表：用来验证轻量迁移只加列、不重建表，历史事件不丢。
OLD_EVENTS_SCHEMA = """
CREATE TABLE events (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    level         INTEGER NOT NULL,
    title         TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',
    analysis_json TEXT,
    changes_json  TEXT NOT NULL DEFAULT '[]',
    judged_at     TEXT,
    regraded      INTEGER NOT NULL DEFAULT 0,
    published     INTEGER NOT NULL DEFAULT 0,
    pushed        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
"""


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "test.db")

    def tearDown(self):
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def ev(self, eid="e1", level=2, source="docs", kind="page_text"):
        return {"id": eid, "source": source, "kind": kind, "level": level,
                "title": "标题", "summary": "摘要"}

    def test_new_event_is_unjudged_and_not_publishable(self):
        store.upsert_event(self.db, self.ev())
        self.assertEqual(len(store.list_unjudged(self.db)), 1)
        self.assertEqual(store.list_publishable(self.db), [])

    def test_signal_count_round_trips_and_tolerates_dirty_input(self):
        """「变化处」要按本轮信号数显示：条数随事件落库，脏值按 0 处理。"""
        store.upsert_event(self.db, {**self.ev(), "signal_count": 37})
        self.assertEqual(store.get_event(self.db, "e1")["signal_count"], 37)
        store.upsert_event(self.db, {**self.ev(eid="e2"), "signal_count": "bad"})
        self.assertEqual(store.get_event(self.db, "e2")["signal_count"], 0)

    def test_judged_event_becomes_publishable(self):
        store.upsert_event(self.db, self.ev())
        store.set_analysis(self.db, "e1", {"tldr": ["a"]}, 2)
        self.assertEqual(store.list_unjudged(self.db), [])
        self.assertEqual(len(store.list_publishable(self.db)), 1)

    def test_delivery_queues_keep_order_without_loading_change_material(self):
        for eid in ("b", "a", "c"):
            store.upsert_event(self.db, self.ev(eid))
            store.set_analysis(self.db, eid, {"tldr": [eid]}, 2)
        self.db.execute("UPDATE events SET created_at = CASE id WHEN 'c' THEN '1' ELSE '2' END")
        self.db.commit()
        self.assertEqual(store.list_publishable(self.db), [{"id": key} for key in "cba"])
        for eid in ("a", "c"):
            store.mark_published(self.db, eid)
        self.assertEqual(store.list_publishable(self.db), [{"id": "b"}])
        cards = store.list_undelivered(self.db)
        self.assertEqual([row["id"] for row in cards], ["c", "a"])
        fields = {"id", "source", "created_at", "level", "analysis_json", "published", "pushed"}
        for row in cards:
            event = store.get_event(self.db, row["id"])
            self.assertEqual(row, {key: event[key] for key in fields})
        store.mark_pushed(self.db, "c")
        self.assertEqual(store.list_undelivered(self.db), cards[1:])

    def test_upsert_never_resets_judged(self):
        store.upsert_event(self.db, self.ev())
        store.set_analysis(self.db, "e1", {"tldr": ["a"]}, 2)
        store.upsert_event(self.db, self.ev(level=3))
        row = store.get_event(self.db, "e1")
        self.assertIsNotNone(row["judged_at"])
        self.assertEqual(row["level"], 3)

    def test_regrade_flag(self):
        store.upsert_event(self.db, self.ev(level=2))
        store.set_analysis(self.db, "e1", {"tldr": ["a"]}, 3, regraded=True)
        self.assertEqual(store.get_event(self.db, "e1")["regraded"], 1)

    def test_delivery_tracking(self):
        store.upsert_event(self.db, self.ev())
        store.set_analysis(self.db, "e1", {"tldr": ["a"]}, 2)
        store.mark_published(self.db, "e1")
        self.assertEqual(len(store.list_undelivered(self.db)), 1)
        store.mark_pushed(self.db, "e1")
        self.assertEqual(store.list_undelivered(self.db), [])

    def test_notify_claim_is_exclusive_until_ttl(self):
        self.assertTrue(store.claim_notify(self.db, "e1", now=1000))
        self.assertFalse(store.claim_notify(self.db, "e1", now=1001),
                         "另一个进程在 TTL 内不能抢到同一条事件")
        self.assertTrue(store.claim_notify(
            self.db, "e1", now=1000 + store.NOTIFY_CLAIM_TTL_SECONDS),
            "超过 TTL 的认领可以由下一轮接手")
        store.release_notify(self.db, "e1")
        self.assertTrue(store.claim_notify(self.db, "e1", now=1001))

    def test_evidence_json_round_trips_and_is_not_erased(self) -> None:
        """指针只补不清：重发同一条事件时不能把已经写好的指针擦成空对象。"""
        ref = '{"source": "docs", "round": "2026-12-09T10-00-00", "files": []}'
        store.upsert_event(self.db, {**self.ev(), "evidence_json": ref})
        self.assertEqual(store.get_event(self.db, "e1")["evidence_json"], ref)
        # 后到的 upsert 没带指针（重发 / 回填）：保留原指针
        store.upsert_event(self.db, self.ev(level=3))
        self.assertEqual(store.get_event(self.db, "e1")["evidence_json"], ref)

    def test_structured_json_column_has_safe_default(self):
        columns = {row["name"]: row for row in
                   self.db.execute("PRAGMA table_info(events)")}
        self.assertIn("structured_json", columns)
        self.assertEqual(columns["structured_json"]["notnull"], 1)
        self.assertEqual(columns["structured_json"]["dflt_value"], "'{}'")

    def test_structured_json_round_trip(self):
        structured = {
            "platform": "ios", "version": "2.1.0", "notes": [],
            "sources": [{"label": "App Store", "version": "2.1.0", "url": ""}],
        }
        store.upsert_event(self.db, {
            **self.ev(),
            "structured_json": json.dumps(structured, ensure_ascii=False),
        })
        # 行里保持原始 JSON 字符串（和 changes_json 一样），读取方自行解析。
        self.assertEqual(
            json.loads(store.get_event(self.db, "e1")["structured_json"]), structured)
        self.assertEqual(
            json.loads(store.list_unjudged(self.db)[0]["structured_json"]), structured)

    def test_structured_json_defaults_to_empty_object(self):
        store.upsert_event(self.db, self.ev())
        self.assertEqual(store.get_event(self.db, "e1")["structured_json"], "{}")

    def test_upsert_updates_structured_json(self):
        store.upsert_event(self.db, {**self.ev(), "structured_json": '{"a": 1}'})
        store.upsert_event(self.db, {**self.ev(level=3), "structured_json": '{"b": 2}'})
        self.assertEqual(
            json.loads(store.get_event(self.db, "e1")["structured_json"]), {"b": 2})

    # ------------------------------------------------------------ 发版说明回填（D2）

    PREFIX = "pipeline:harness:harness.release:"
    NOTE = {"blocks": [{"type": "bullet", "text": "新增 A"}]}

    def release_event(self, eid: str, tag: str, note: dict | None = None,
                      prefix: str | None = None) -> dict:
        """按 run.py 的事件 id 形状（pipeline:来源:任务:指纹:日期）造一条发版事件。"""
        event_id = (prefix or self.PREFIX) + eid
        structured = {"tag": tag}
        if note is not None:
            structured["release_note"] = note
        store.upsert_event(self.db, {
            **self.ev(eid=event_id, source="harness", kind="release"),
            "structured_json": json.dumps(structured, ensure_ascii=False),
        })
        return store.get_event(self.db, event_id)

    def since(self, hours: int = 24) -> str:
        return ((datetime.now(timezone.utc) - timedelta(hours=hours))
                .astimezone().isoformat(timespec="seconds"))

    def find(self, tag: str = "dsh-v0.3.0", *, prefix: str | None = None,
             hours: int = 24):
        """按 run.py 的口径找「等回填的发版事件」：同任务前缀 + 同 tag + 时间窗内。"""
        return store.find_pending_release_event(
            self.db, prefix or self.PREFIX, self.since(hours), tag, source="harness")

    def test_find_pending_release_event_matches_same_tag_without_notes(self):
        event = self.release_event("abc12345:20261203", "dsh-v0.3.0")
        row = self.find()
        self.assertIsNotNone(row)
        self.assertEqual(row["id"], event["id"])

    def test_find_pending_release_event_skips_events_that_already_have_notes(self):
        self.release_event("abc12345:20261203", "dsh-v0.3.0", self.NOTE)
        self.assertIsNone(self.find())

    def test_find_pending_release_event_ignores_other_tag_task_and_window(self):
        event = self.release_event("abc12345:20261203", "dsh-v0.3.0")
        # 别的任务（id 前缀不同）不能串到这条事件上：同 tag 也不能跨任务回填。
        other = self.release_event("def67890:20261203", "dsh-v0.3.0",
                                   prefix="pipeline:harness:harness.npm:")
        self.assertEqual(self.find()["id"], event["id"])
        self.assertEqual(
            self.find(prefix="pipeline:harness:harness.npm:")["id"], other["id"])
        # 不同 tag、超出 24 小时窗口都不命中。
        self.assertIsNone(self.find("dsh-v0.3.1"))
        self.assertIsNone(self.find(hours=-1))

    def test_find_pending_release_event_tolerates_bad_structured_json(self):
        store.upsert_event(self.db, {**self.ev(eid=self.PREFIX + "abc12345:20261203",
                                              source="harness", kind="release"),
                                     "structured_json": "not json"})
        self.assertIsNone(self.find())
        self.assertIsNone(self.find(""))

    def test_task_status_only_includes_literal_prefix_in_task_order(self):
        for key in ("task-status:other", "TASK_STATUS:other", "task_status:broken"):
            store.state_set(self.db, key, "bad" if key.endswith("broken") else '{"status":"error"}')
        for task in ("z", "a"):
            store.set_task_status(self.db, task, "ok")
        rows = store.list_task_status(self.db)
        self.assertEqual([(r["task_id"], r["status"]) for r in rows], [("a", "ok"), ("z", "ok")])

    def test_version_lookups_stop_reading_after_first_valid_match(self):
        # 窗口最前面一条坏 JSON 跳过，命中第二条后不能继续载入更老的整段证据。
        for suffix in ("01", "02", "03"):
            event_id = self.PREFIX + suffix
            stamp = "2026-12-03T12:00:" + suffix
            self.db.execute(
                "INSERT INTO events(id, source, kind, level, evidence_json, structured_json, "
                "created_at, updated_at) VALUES (?, 'harness', 'release', 2, ?, ?, ?, ?)",
                (event_id, '[]' if suffix == "03" else '{"task":"page","version":"v1"}',
                 'bad' if suffix == "03" else '{"tag":"v1"}', stamp, stamp))
        self.db.commit()
        seen = []

        def observe(cursor, values):
            seen.append(values[0])
            return sqlite3.Row(cursor, values)

        self.db.row_factory = observe
        for lookup, args, kwargs in (
            (store.find_recent_page_event, ("harness", "page", ""), {}),
            (store.find_page_version_event, ("harness", "page", "v1", ""), {}),
            (store.find_version_event, ("v1", ""), {}),
            (store.find_pending_release_event, (self.PREFIX, "", "v1"), {"source": "harness"}),
        ):
            with self.subTest(lookup=lookup.__name__):
                seen.clear()
                self.assertEqual(lookup(self.db, *args, **kwargs)["id"], self.PREFIX + "02")
                self.assertEqual(seen, [self.PREFIX + "03", self.PREFIX + "02"])

    def test_reopen_event_keeps_judgement_and_unpublishes(self):
        store.upsert_event(self.db, self.ev())
        store.set_analysis(self.db, "e1", {"tldr": ["a"]}, 2)
        store.mark_published(self.db, "e1")
        store.mark_pushed(self.db, "e1")
        store.state_set(self.db, store.PUBLISH_ATTEMPTS_PREFIX + "e1", "5")
        store.state_set(self.db, store.PUBLISH_DEAD_PREFIX + "e1", "1")
        before = store.get_event(self.db, "e1")

        store.reopen_event(self.db, "e1", json.dumps(
            {"tag": "dsh-v0.3.0", "release_note": self.NOTE}, ensure_ascii=False))

        after = store.get_event(self.db, "e1")
        self.assertEqual(after["published"], 0, "回填后要重新上站")
        self.assertEqual(
            store.state_get(self.db, store.PUBLISH_ATTEMPTS_PREFIX + "e1"), "",
            "内容更新后旧的重试计数必须清零，否则永远被当成死信")
        self.assertEqual(
            store.state_get(self.db, store.PUBLISH_DEAD_PREFIX + "e1"), "")
        self.assertEqual(after["pushed"], 1, "已经播报过的不重复推送")
        self.assertEqual(after["judged_at"], before["judged_at"], "不重新判读")
        self.assertEqual(after["analysis_json"], before["analysis_json"])
        self.assertEqual(after["level"], before["level"])
        self.assertEqual(json.loads(after["structured_json"]),
                         {"tag": "dsh-v0.3.0", "release_note": self.NOTE})
        self.assertEqual([row["id"] for row in store.list_publishable(self.db)], ["e1"])

    def test_merge_event_round_clears_publish_retry_state(self):
        """合并新一轮后，旧的发布失败计数 / 死信标记不能继续挡住新内容。"""
        store.upsert_event(self.db, self.ev())
        store.state_set(self.db, store.PUBLISH_ATTEMPTS_PREFIX + "e1", "5")
        store.state_set(self.db, store.PUBLISH_DEAD_PREFIX + "e1", "1")

        store.merge_event_round(self.db, "e1", changes_json="[]",
                                evidence_json="{}", signal_count=1)

        self.assertEqual(
            store.state_get(self.db, store.PUBLISH_ATTEMPTS_PREFIX + "e1"), "")
        self.assertEqual(
            store.state_get(self.db, store.PUBLISH_DEAD_PREFIX + "e1"), "")

    def test_set_analysis_rejects_superseded_judge_input(self):
        """判读期间材料被换掉：旧结论必须抛 JudgeInputChanged，不能落库。"""
        store.upsert_event(self.db, self.ev())
        store.state_set(self.db, store.JUDGE_INPUT_PREFIX + "e1",
                        json.dumps({"rev": "r2"}))
        with self.assertRaises(store.JudgeInputChanged):
            store.set_analysis(self.db, "e1", {"tldr": ["旧结论"]}, 2,
                               expected_rev="r1")
        self.assertIsNone(store.get_event(self.db, "e1")["judged_at"])

    def test_set_analysis_accepts_matching_judge_input(self):
        store.upsert_event(self.db, self.ev())
        store.state_set(self.db, store.JUDGE_INPUT_PREFIX + "e1",
                        json.dumps({"rev": "r1"}))
        self.assertTrue(store.set_analysis(
            self.db, "e1", {"tldr": ["新结论"]}, 2, expected_rev="r1"))
        self.assertIsNotNone(store.get_event(self.db, "e1")["judged_at"])

    def test_delete_judge_input_only_when_rev_matches(self):
        """只删判读开始时那一份材料；合并轮写入的新材料必须留着。"""
        store.state_set(self.db, store.JUDGE_INPUT_PREFIX + "e1",
                        json.dumps({"rev": "r2"}))
        store.delete_judge_input_if_rev(self.db, "e1", "r1")
        self.assertTrue(store.state_get(self.db, store.JUDGE_INPUT_PREFIX + "e1"))
        store.delete_judge_input_if_rev(self.db, "e1", "r2")
        self.assertEqual(
            store.state_get(self.db, store.JUDGE_INPUT_PREFIX + "e1"), "")

    def test_cycle_complete_requires_all_sources(self):
        for source in ("docs", "chat"):
            store.record_cycle(self.db, cycle_at="c1", source=source, checked=10,
                               changed=1, unchanged=9, failed=0, parse_failed=0,
                               complete=True)
        self.assertTrue(store.cycle_is_complete(self.db, "c1", ("docs", "chat")))
        # 某个来源压根没写行：不能算「我们全看过了」（D24）。
        self.assertFalse(
            store.cycle_is_complete(self.db, "c1", ("docs", "chat", "platform")))

        store.record_cycle(self.db, cycle_at="c2", source="docs", checked=10,
                           changed=0, unchanged=10, failed=0, parse_failed=0, complete=True)
        store.record_cycle(self.db, cycle_at="c2", source="chat", checked=10,
                           changed=0, unchanged=8, failed=2, parse_failed=0, complete=False)
        self.assertFalse(store.cycle_is_complete(self.db, "c2"))

    def test_unknown_cycle_is_not_complete(self):
        self.assertFalse(store.cycle_is_complete(self.db, "nope"))

    def test_source_status(self):
        store.set_source_status(self.db, "docs", "ok", detail={"pages": 58})
        store.set_source_status(self.db, "chat", "error", error="超时", ok=False)
        rows = {r["source"]: r for r in store.get_source_status(self.db)}
        self.assertEqual(rows["docs"]["status"], "ok")
        self.assertEqual(rows["chat"]["status"], "error")
        self.assertEqual(rows["chat"]["last_error"], "超时")

    def test_state_delete_many_deletes_exact_keys_in_one_statement(self):
        for key in ("k1", "k2", "k1:extra", "other"):
            store.state_set(self.db, key, "v")
        statements = []
        self.db.set_trace_callback(statements.append)
        store.state_delete_many(self.db, ("k1", "k2"))
        self.db.set_trace_callback(None)
        self.assertEqual({row[0] for row in self.db.execute("SELECT key FROM state")},
                         {"k1:extra", "other"})
        self.assertEqual(sum(sql.lstrip().upper().startswith("DELETE") for sql in statements), 1)
        self.assertEqual(sum(sql.strip().upper() == "COMMIT" for sql in statements), 1)

    def test_state_delete_many_rolls_back_on_failure(self):
        for key in ("keep", "bad"):
            store.state_set(self.db, key, "v")
        self.db.execute(
            "CREATE TRIGGER refuse_bad BEFORE DELETE ON state "
            "WHEN OLD.key = 'bad' BEGIN SELECT RAISE(ABORT, 'refuse'); END")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            store.state_delete_many(self.db, ("keep", "bad"))
        self.assertFalse(self.db.in_transaction)
        self.assertEqual({row[0] for row in self.db.execute("SELECT key FROM state")},
                         {"keep", "bad"})


class MigrationTest(unittest.TestCase):
    """旧库升级：open_db 只 ALTER 加列，不重建 events 表。"""

    def setUp(self):
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "old.db"

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make_old_db(self) -> None:
        old = sqlite3.connect(str(self.path))
        try:
            old.executescript(OLD_EVENTS_SCHEMA)
            old.execute(
                "INSERT INTO events (id, source, kind, level, created_at, updated_at) "
                "VALUES ('old-1', 'docs', 'page', 2, "
                "'2026-12-01T00:00:00+08:00', '2026-12-01T00:00:00+08:00')")
            old.commit()
        finally:
            old.close()

    def test_old_database_gets_column_and_keeps_rows(self):
        self.make_old_db()
        db = store.open_db(self.path)
        try:
            columns = {row[1] for row in db.execute("PRAGMA table_info(events)")}
            # D39 补口：旧库同样补上「事件 → 原件 / 判读材料」指针列。
            for column in ("structured_json", "signal_count", "evidence_json"):
                self.assertIn(column, columns)
            row = store.get_event(db, "old-1")
            self.assertIsNotNone(row)
            # 旧行由列默认值补齐；老事件发布时按「没有结构化字段」走原逻辑。
            self.assertEqual(row["structured_json"], "{}")
            # 老事件没有信号数：补 0，发布时回退到变化组数。
            self.assertEqual(row["signal_count"], 0)
            # 老事件没有登记过指针：补空对象，不能拿它去猜文件位置。
            self.assertEqual(row["evidence_json"], "{}")
            store.upsert_event(db, {
                "id": "new-1", "source": "app", "kind": "app", "level": 1,
                "structured_json": '{"version": "1.0"}', "signal_count": 7,
            })
            self.assertEqual(
                json.loads(store.get_event(db, "new-1")["structured_json"]),
                {"version": "1.0"})
            self.assertEqual(store.get_event(db, "new-1")["signal_count"], 7)
        finally:
            db.close()

    def test_open_db_is_idempotent_across_restarts(self):
        self.make_old_db()
        store.open_db(self.path).close()
        db = store.open_db(self.path)
        try:
            columns = [row[1] for row in db.execute("PRAGMA table_info(events)")]
            self.assertEqual(columns.count("structured_json"), 1)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
