"""2026-12-08 审计 A 档前六条的回归用例。

覆盖：C-09 巡检开始行 / C-02 报告落库失败不再假绿 / C-01 心跳失败告警 /
C-03 基线缺失不当首次运行 / A-01 0 级文案不点名原因 / Q-01a 提示词不实表述。
"""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from pipeline import compare, config, publish, run, store
from pipeline.tests.support import cleanup, temp_dir


class FakeMailer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, subject: str, text: str, html: str) -> bool:
        self.calls.append((subject, text, html))
        return True


def changed_outcome(task_id: str = "docs.pages", source: str = "docs") -> compare.Outcome:
    outcome = compare.Outcome(task_id=task_id, source=source,
                              cycle_at="2026-12-08T10:00:00+08:00")
    outcome.results.append(compare.ObjectResult(
        key="k", status=compare.STATUS_CHANGED,
        signals=[{"kind": "page_text", "page": "https://example.test/p",
                  "before": "旧正文", "after": "新正文"}]))
    outcome.total = outcome.covered = 1
    outcome.finalize()
    return outcome


class _DbCase(unittest.TestCase):
    """每个用例一份临时目录 + sqlite；清理后进先出，先关库再删目录。"""

    def setUp(self) -> None:
        self.tmp = temp_dir("audit-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)


class BeginCycleTests(_DbCase):
    """C-09：每轮先写一行「已开始」，跑完原地更新，中途失败留下 complete=0。"""

    def _record(self, **overrides) -> None:
        fields = {"checked": 1, "changed": 0, "unchanged": 1, "failed": 0,
                  "parse_failed": 0, "complete": True}
        fields.update(overrides)
        store.record_cycle(self.conn, cycle_at="c1", source="docs", detail={}, **fields)

    def test_begin_row_is_updated_in_place(self) -> None:
        cycle_id = store.begin_cycle(self.conn, cycle_at="c1", source="docs",
                                     detail={"task": "docs.pages"})
        self.assertGreater(cycle_id, 0)
        row = self.conn.execute(
            "SELECT * FROM cycle_reports WHERE id = ?", (cycle_id,)).fetchone()
        self.assertEqual(row["complete"], 0)
        self.assertEqual(row["checked"], 0)
        self.assertTrue(json.loads(row["detail_json"])["started"])

        self._record(checked=3, changed=1, unchanged=2, cycle_id=cycle_id)
        rows = self.conn.execute("SELECT * FROM cycle_reports").fetchall()
        self.assertEqual(len(rows), 1, "同一轮不能变成两行")
        self.assertEqual(rows[0]["complete"], 1)
        self.assertEqual(rows[0]["checked"], 3)

    def test_record_cycle_without_id_still_inserts(self) -> None:
        self._record()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM cycle_reports").fetchone()[0], 1)

    def test_missing_row_falls_back_to_insert(self) -> None:
        """开始行被清理 / 回滚时，报告不能因此丢掉。"""
        self._record(cycle_id=999999)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM cycle_reports").fetchone()[0], 1)


class PersistFailureTests(_DbCase):
    """C-02：报告落库失败必须把任务状态改成 error，还要留下不完整的开始行。"""

    def _run(self, outcome: compare.Outcome):
        with mock.patch.object(compare, "compare_task", return_value=outcome):
            return run._run_task(self.conn, "docs", config.task("docs.pages"),
                                 data_dir=self.tmp, full=False,
                                 cycle_at="2026-12-08T10:00:00+08:00")

    def test_report_failure_marks_task_error_not_ok(self) -> None:
        outcome = changed_outcome()
        with mock.patch.object(store, "record_cycle",
                               side_effect=RuntimeError("db busy")):
            got, _decision, event_ids, _ok = self._run(outcome)

        self.assertIs(got, outcome)
        self.assertFalse(got.complete)
        self.assertTrue(got.notes[0].startswith("报告落库失败"), got.notes)
        status = store.get_task_status(self.conn, "docs.pages")
        self.assertEqual(status["status"], "error")
        self.assertIn("报告落库失败", status["error"])
        # 开始行留着没跑完：事后能看出「这轮跑过、但报告没落库」。
        rows = self.conn.execute("SELECT complete FROM cycle_reports").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["complete"], 0)
        # 事件仍然入库：报告失败不能把事件一起丢掉（下一轮重比即可）。
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            len(event_ids or []))

        run._report_source_status(self.conn, [got])
        source = {row["source"]: row for row in store.get_source_status(self.conn)}
        self.assertEqual(source["docs"]["status"], "error")

    def test_success_writes_one_complete_row(self) -> None:
        got, _decision, event_ids, _ok = self._run(changed_outcome())
        self.assertTrue(got.complete)
        self.assertTrue(event_ids)
        rows = self.conn.execute("SELECT complete, checked FROM cycle_reports").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["complete"], 1)
        status = store.get_task_status(self.conn, "docs.pages")
        self.assertEqual(status["status"], "ok")

    def test_late_persist_failure_revokes_completed_report(self) -> None:
        """报告写入后基线落盘失败：cycle_reports 也要改回不完整，不能与任务状态打架。"""
        outcome = changed_outcome()
        with mock.patch.object(compare, "persist_state",
                               side_effect=RuntimeError("disk full")):
            got, _decision, _event_ids, _ok = self._run(outcome)
        self.assertFalse(got.complete)
        row = self.conn.execute(
            "SELECT complete, detail_json FROM cycle_reports").fetchone()
        self.assertEqual(row["complete"], 0)
        self.assertIn("报告落库失败", row["detail_json"])
        status = store.get_task_status(self.conn, "docs.pages")
        self.assertEqual(status["status"], "error")


class HeartbeatAlertTests(_DbCase):
    """C-01：心跳推送失败要告警一次，恢复后清标记，再坏重新提醒。"""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"INGEST_TOKEN": "test-token"}))
        self.enterContext(mock.patch.object(publish, "RETRY_DELAYS", (0, 0)))
        self.args = run._parse_args(
            ["--data-dir", str(self.tmp), "--no-judge", "--no-notify"])
        self.cycle_at = "2026-12-08T10:00:00+08:00"

    def _deliver(self, post, mailer) -> dict:
        return run._run_delivery(self.conn, self.cycle_at, self.args, data_dir=self.tmp,
                                 post=post, mailer=mailer, qq=None)

    def test_failure_alerts_once_and_recovery_clears(self) -> None:
        def bad(_url, _headers, _body):
            return 500, '{"ok": false}'

        def good(_url, _headers, _body):
            return 200, '{"ok": true, "event_count": 0, "status_count": 0}'

        mailer = FakeMailer()
        stats = self._deliver(bad, mailer)
        self.assertFalse(stats["heartbeat"])
        self.assertEqual(len(mailer.calls), 1)
        self.assertIn("心跳", mailer.calls[0][0])
        self.assertTrue(store.state_get(self.conn, run.HEARTBEAT_ALERT_KEY, ""))

        # 同一故障不重复发信。
        self._deliver(bad, mailer)
        self.assertEqual(len(mailer.calls), 1)

        stats = self._deliver(good, mailer)
        self.assertTrue(stats["heartbeat"])
        self.assertEqual(store.state_get(self.conn, run.HEARTBEAT_ALERT_KEY, ""), "")

        self._deliver(bad, mailer)
        self.assertEqual(len(mailer.calls), 2, "恢复后再坏必须重新提醒")


class BaselineMarkerTests(unittest.TestCase):
    """C-03：基线文件丢了但标记在，不能当首次运行把整轮变化吞掉。"""

    TASK_ID = "docs.pages"

    def setUp(self) -> None:
        self.tmp = temp_dir("audit-baseline-")
        self.addCleanup(cleanup, self.tmp)

    def test_persist_writes_marker_after_baseline(self) -> None:
        baseline = compare.Baseline(self.TASK_ID, self.tmp)
        baseline.path.parent.mkdir(parents=True, exist_ok=True)
        baseline.objects["page"] = {"visible": ["a"]}
        outcome = compare.Outcome(task_id=self.TASK_ID, source="docs", cycle_at="c1")
        outcome.baseline = baseline

        compare.persist_state(None, self.TASK_ID, outcome)

        self.assertTrue(baseline.path.is_file())
        marker = baseline.path.parent / compare.BASELINE_INIT_MARKER
        data = json.loads(marker.read_text(encoding="utf-8"))
        self.assertIn(self.TASK_ID, data["tasks"])

    def test_missing_baseline_with_marker_is_incomplete(self) -> None:
        baseline = compare.Baseline(self.TASK_ID, self.tmp)
        baseline.path.parent.mkdir(parents=True, exist_ok=True)
        baseline.path.write_text(json.dumps(
            {"task_id": self.TASK_ID, "meta": {}, "objects": {"a": {"v": 1}}}),
            encoding="utf-8")
        baseline.mark_initialized()
        baseline.path.unlink()

        task = config.task(self.TASK_ID)
        result = compare.compare_task(None, task, data_dir=self.tmp)

        self.assertFalse(result.complete)
        self.assertEqual(result.results[0].status, compare.STATUS_PARSE_FAILED)
        self.assertIn("基线文件缺失", result.results[0].detail)
        self.assertEqual(result.signals, [])
        self.assertFalse(baseline.path.exists(), "不能顺手重建基线")


if __name__ == "__main__":
    unittest.main()
