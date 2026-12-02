"""2026-12-02 影子上线前审核修复的回归用例（第 5 批）。

覆盖：
- 第 5 条：基线文件结构异常（objects / meta 不是 dict）不能被当成首次运行，
  也不能把整轮带崩；损坏的基线原样保留，等人工处理。
- 第 6 条：cycle_reports 只保留最近 30 天，不无限增长。
"""

from __future__ import annotations

import json
import shutil
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pipeline import compare, store
from pipeline.tests.test_compare import CompareTestBase


class BaselineStructureTests(CompareTestBase):
    def _write(self, payload) -> Path:
        path = self.data_dir / "baseline" / "docs.pages.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        path.write_text(text, encoding="utf-8")
        return path

    def test_objects_not_dict_is_broken(self) -> None:
        self._write({"task_id": "docs.pages", "objects": ["坏"], "meta": {}})
        baseline = compare.Baseline("docs.pages", self.data_dir).load()
        self.assertTrue(baseline.broken)

    def test_meta_not_dict_is_broken(self) -> None:
        self._write({"task_id": "docs.pages", "objects": {}, "meta": []})
        baseline = compare.Baseline("docs.pages", self.data_dir).load()
        self.assertTrue(baseline.broken)

    def test_root_not_dict_is_broken(self) -> None:
        self._write([1, 2, 3])
        baseline = compare.Baseline("docs.pages", self.data_dir).load()
        self.assertTrue(baseline.broken, "根节点不是对象时不能静默当首次运行")

    def test_valid_baseline_loads(self) -> None:
        self._write({"task_id": "docs.pages",
                     "objects": {"k": {"sha": "1"}}, "meta": {"m": 1}})
        baseline = compare.Baseline("docs.pages", self.data_dir).load()
        self.assertFalse(baseline.broken)
        self.assertEqual(baseline.get("k"), {"sha": "1"})
        self.assertEqual(baseline.meta["m"], 1)

    def test_broken_baseline_does_not_crash_or_get_overwritten(self) -> None:
        path = self._write({"task_id": "docs.pages", "objects": "坏", "meta": {}})
        before = path.read_text(encoding="utf-8")

        outcome = compare.compare_task(
            self.conn, self.docs_task(), data_dir=self.data_dir)

        self.assertFalse(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertIn("基线文件损坏", outcome.results[0].detail)
        self.assertEqual(path.read_text(encoding="utf-8"), before,
                         "损坏的基线不能被当成首次运行覆盖掉")


class CycleRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path.cwd() / ".tmp" / "pipeline-compare-tests" / self._testMethodName
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.conn = store.open_db(self.dir / "t.sqlite3")

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _insert(self, cycle_at: str) -> None:
        store.record_cycle(
            self.conn, cycle_at=cycle_at, source="docs", checked=1,
            changed=0, unchanged=1, failed=0, parse_failed=0, complete=True)

    @staticmethod
    def _ago(days: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days)).astimezone().isoformat(
            timespec="seconds")

    def test_old_reports_are_pruned_recent_kept(self) -> None:
        old = self._ago(31)
        recent = self._ago(1)
        self._insert(old)
        self._insert(recent)

        removed = store.prune_cycle_reports(self.conn, 30)

        self.assertEqual(removed, 1)
        rows = self.conn.execute(
            "SELECT cycle_at FROM cycle_reports ORDER BY id").fetchall()
        self.assertEqual([row["cycle_at"] for row in rows], [recent])


if __name__ == "__main__":
    unittest.main()
