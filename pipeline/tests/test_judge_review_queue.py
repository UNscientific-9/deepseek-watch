"""独立复核队列的终稿、待补证重试计数与成功归档边界测试。"""

from __future__ import annotations

import json
import logging
import time
import unittest

from pipeline import (
    config,
    evidence,
    evidence_gaps,
    judge,
    judge_agent,
    judge_review,
    run,
    store,
)
from pipeline.tests.test_judge_review import ReviewWorkspace


class JudgeReviewQueueTests(ReviewWorkspace):
    def setUp(self) -> None:
        super().setUp()
        self.conn = store.open_db(self.root / "events.sqlite3")
        self.addCleanup(self.conn.close)
        old_evidence_root = evidence.ROOT
        self.addCleanup(setattr, evidence, "ROOT", old_evidence_root)
        evidence.ROOT = self.root / "evidence"
        old_archive_root = config.JUDGE_ARCHIVE_ROOT
        self.addCleanup(setattr, config, "JUDGE_ARCHIVE_ROOT", old_archive_root)
        config.JUDGE_ARCHIVE_ROOT = self.root / "legacy-archive"
        evidence_logger = logging.getLogger("pipeline.evidence")
        old_disabled = evidence_logger.disabled
        evidence_logger.disabled = True
        self.addCleanup(setattr, evidence_logger, "disabled", old_disabled)

    def test_rejudge_and_timeout_never_write_final_answer(self) -> None:
        with self.assertRaisesRegex(judge_agent.AgentProcessError, "时间已用尽"):
            judge_review.review_draft(
                self.work,
                unit="judge-review-timeout",
                deadline=time.monotonic() - 1,
                task_card=self.card,
                launch=judge_agent._run_pi_session,
            )
        self.assertFalse((self.work / judge_agent.ANSWER_NAME).exists())
        self.assertFalse((self.work / "reviewer").exists())

        self.write(judge_review.REPORT_NAME, {**self.report, "status": "rejudge"})
        with self.assertRaisesRegex(judge_agent.AgentProcessError, "重新判读"):
            judge_review.finalize_review(self.work)
        self.assertFalse((self.work / judge_agent.ANSWER_NAME).exists())
        self.assertEqual(
            judge_review.metrics(self.work), {"review_status": "rejudge"}
        )

    def test_pending_evidence_does_not_increment_attempts(self) -> None:
        event_id = "docs:pending:1"
        store.upsert_event(
            self.conn, {"id": event_id, "source": "docs", "kind": "change"}
        )
        data = run._judge_input(
            {
                "task_id": "docs.page",
                "source": "docs",
                "complete": True,
                "signals": [],
                "rule": {},
                "notes": [],
                "incomplete": [],
            }
        )
        store.state_set(
            self.conn,
            store.JUDGE_INPUT_PREFIX + event_id,
            json.dumps(data, ensure_ascii=False),
        )
        items = ["missing_old:docs/notice.txt"]
        token = evidence_gaps.evidence_token(
            {}, {"items": items, "retry_network": False}
        )
        gap = evidence_gaps.serialize(
            pending=True,
            signature="sig",
            items=items,
            reason="缺少旧侧原文",
            token=token,
            available=[],
        )
        store.state_set(self.conn, store.EVIDENCE_GAP_PREFIX + event_id, gap)

        judged, failures = run._judge_pending(self.conn)

        self.assertEqual(judged, [])
        self.assertEqual(failures[0]["id"], event_id)
        self.assertTrue(failures[0]["reason"].startswith("待补证：缺少旧侧原文"))
        self.assertNotIn("exhausted", failures[0])
        self.assertEqual(
            store.state_get(
                self.conn, config.JUDGE_ATTEMPTS_PREFIX + event_id, "0"
            ),
            "0",
        )
        self.assertEqual(
            store.state_get(self.conn, store.EVIDENCE_GAP_PREFIX + event_id), gap
        )
        self.assertIsNone(store.get_event(self.conn, event_id)["judged_at"])
        self.assertEqual(list(evidence.bundles_root().glob("*")), [])

    def test_success_archives_final_draft_and_review(self) -> None:
        self.write(judge_review.REPORT_NAME, self.report)
        answer = judge_review.finalize_review(self.work)
        self.assertEqual(answer, self.draft)

        package = {"agent_workdir": str(self.work)}
        judge._archive_agent_workspace(package, "review-pass")

        self.assertNotIn("agent_workdir", package)
        self.assertFalse(self.work.exists())
        archived = evidence.bundle_path("review-pass")
        self.assertTrue(archived.is_dir())
        for name, expected in (
            (judge_agent.ANSWER_NAME, self.draft),
            (judge_review.DRAFT_NAME, self.draft),
            (judge_review.REPORT_NAME, self.report),
        ):
            saved = json.loads((archived / name).read_text(encoding="utf-8"))
            self.assertEqual(saved, expected)


if __name__ == "__main__":
    unittest.main()
