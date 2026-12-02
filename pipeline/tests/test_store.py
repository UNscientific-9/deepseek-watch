"""统一存储自测：事件生命周期、待判读门禁、每轮对比报告。"""

from __future__ import annotations

import shutil
import uuid
import unittest
from pathlib import Path

from pipeline import store

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"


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

    def test_judged_event_becomes_publishable(self):
        store.upsert_event(self.db, self.ev())
        store.set_analysis(self.db, "e1", {"tldr": ["a"]}, 2)
        self.assertEqual(store.list_unjudged(self.db), [])
        self.assertEqual(len(store.list_publishable(self.db)), 1)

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


if __name__ == "__main__":
    unittest.main()
