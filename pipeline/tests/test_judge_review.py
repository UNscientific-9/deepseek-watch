from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from contextlib import closing

from pipeline import judge, judge_agent as agent, judge_archive, judge_review as review, store
from pipeline.tests import support


class ReviewWorkspace(unittest.TestCase):
    def setUp(self):
        self.root = support.temp_dir("independent-review-")
        self.addCleanup(support.cleanup, self.root)
        self.work = self.root / "event"
        name = "docs/notice.txt"
        agent.build_workspace(
            self.work, task_id="docs.page", source="docs", level=0,
            reasons=["申请须知变化"],
            pairs=[(name, name, "上限三人。\n".encode(), "上限五人。\n".encode())])
        self.card = agent.render_task_card("docs.page", "docs", [], workdir=self.work)
        self.proof = {"locator": "new/docs/notice.txt:1", "quote": "上限五人"}
        self.draft = {
            "level": 2, "title": "申请人数调整", "conclusion": "申请上限改为五人。",
            "summary_points": ["申请上限由三人改为五人。"], "impacts": ["现在可填五人。"],
            "analysis": {"sections": [{"title": "人数", "text": "上限从三人变成五人。"}]},
            "evidence": [{"claim": "旧上限", "locator": "old/docs/notice.txt:1", "quote": "上限三人"},
                         {"claim": "新上限", **self.proof}],
            "major_topic": {"hit": False}, "no_change_check": {"answer": "上限有变"},
        }
        self.report = {"status": "pass", "reason": "核对了人数上限",
                       "proof": [self.proof], "edits": []}
        self.write(review.DRAFT_NAME, self.draft)

    def write(self, name, data):
        (self.work / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class IndependentReviewTests(ReviewWorkspace):
    def test_pass_preserves_draft_and_archives_report(self):
        self.write(review.REPORT_NAME, self.report)
        self.assertEqual(review.finalize_review(self.work), self.draft)
        self.assertEqual(agent.read_answer(self.work), self.draft)
        self.assertEqual(review.metrics(self.work), {"review_status": "pass", "review_edits": 0})
        archived = judge_archive.archive_workspace(
            self.work, archive_root=self.root / "bundles", event_id="review-pass")
        for name in (agent.ANSWER_NAME, review.DRAFT_NAME, review.REPORT_NAME):
            data = json.loads((archived / name).read_text(encoding="utf-8"))
            self.assertEqual(data, self.report if name == review.REPORT_NAME else self.draft)

    def test_correction_keeps_evidence_level_and_internal_fields(self):
        self.write(review.DRAFT_NAME, {**self.draft, "impacts": ["现在可填八人。"]})
        self.write(review.REPORT_NAME, {
            **self.report, "status": "correct", "edits": [
                {"field": "impacts.0", "before": "八人", "after": "五人",
                 "reason": "上限数字有误", "refs": [1]}]})
        before = {p: p.read_bytes() for p in self.work.rglob("*") if p.is_file()}
        self.assertEqual(review.finalize_review(self.work), self.draft)
        self.assertEqual(agent.read_answer(self.work), self.draft)
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content)
        checked = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "tools/q.py", "check",
             agent.ANSWER_NAME, "--review"], cwd=self.work, capture_output=True, timeout=20)
        self.assertEqual(checked.returncode, 0)
        self.assertIn("现在可填五人。", checked.stdout.decode())
        with closing(store.open_db(self.root / "metrics.db")) as db:
            judge._record_judge_metric(db, "e", "model", time.monotonic(),
                                       workdir=str(self.work), ok=True)
            row, = store.metrics_since(db, "2000-01-01", "judge")
            detail = json.loads(row["detail_json"])
            self.assertEqual((detail["review_status"], detail["review_edits"]), ("correct", 1))
            self.assertNotIn("reason", detail)

    def test_no_final_on_bad_report_rejudge_or_malformed_draft(self):
        self.assertEqual(review.metrics(self.work), {"review_status": "incomplete"})
        with self.assertRaises(agent.AgentProcessError):
            review.finalize_review(self.work)
        (self.work / review.REPORT_NAME).write_text("{", encoding="utf-8")
        with self.assertRaises(agent.AgentProcessError):
            review.finalize_review(self.work)
        self.write(review.REPORT_NAME, {**self.report, "status": "rejudge"})
        with self.assertRaisesRegex(agent.AgentProcessError, "重新判读"):
            review.finalize_review(self.work)
        self.assertEqual(review.metrics(self.work), {"review_status": "rejudge"})
        self.write(review.REPORT_NAME, self.report)
        for draft in [{}, {**self.draft, "level": 7},
                      {**self.draft, "conclusion": "人" * 501},
                      {**self.draft, "summary_points": ["有内容", ""]},
                      {**self.draft, "evidence": [{**self.proof, "quote": "上限八人"}]}]:
            self.write(review.DRAFT_NAME, draft)
            with self.assertRaises(agent.AgentProcessError):
                review.finalize_review(self.work)
        self.assertFalse((self.work / agent.ANSWER_NAME).exists())

    def test_tampering_and_sensitive_corrections_never_become_answers(self):
        sample = "sk-" + "a" * 32
        for field in ("level", "evidence.0.claim", "major_topic.hit", "impacts.0"):
            with self.subTest(field=field):
                self.write(review.REPORT_NAME, {
                    **self.report, "status": "correct", "edits": [
                        {"field": field, "before": "五人", "after": sample,
                         "reason": "修正", "refs": [1]}]})
                with self.assertRaises(agent.AgentProcessError) as caught:
                    review.finalize_review(self.work)
                self.assertNotIn(sample, str(caught.exception))
                self.assertFalse((self.work / agent.ANSWER_NAME).exists())

    def test_pending_wins_and_previous_answer_is_never_replaced(self):
        self.write(review.REPORT_NAME, self.report)
        self.write(agent.PENDING_NAME, {"reason": "缺旧侧材料"})
        with self.assertRaisesRegex(agent.PendingEvidenceError, "缺旧侧材料"):
            review.finalize_review(self.work)
        self.assertFalse((self.work / agent.ANSWER_NAME).exists())
        self.write(agent.ANSWER_NAME, {"previous": True})
        (self.work / agent.PENDING_NAME).unlink()
        with self.assertRaises(agent.AgentProcessError):
            review.finalize_review(self.work)
        self.assertEqual(agent.read_answer(self.work), {"previous": True})

    def test_expired_deadline_and_stale_workspace_stop_before_launch(self):
        with self.assertRaisesRegex(agent.AgentProcessError, "时间已用尽"):
            review.review_draft(self.work, unit="review-test", deadline=time.monotonic() - 1,
                                task_card=self.card, launch=agent._run_pi_session)
        with self.assertRaisesRegex(agent.AgentProcessError, "前次复核"):
            agent.run_pi(self.work, unit="review-test", review=True, prompt=self.card)
        self.assertFalse((self.work / agent.ANSWER_NAME).exists())
        self.assertFalse((self.work / "author").exists())
        self.assertFalse((self.work / "reviewer").exists())

    def test_only_material_and_draft_exposed_to_reviewer(self):
        for name in (agent.LOG_NAME, "other.txt", "author", "unpaired.txt", "derived.diff"):
            (self.work / name).touch()
        names = {path.name for path in review._inputs(self.work, review.DRAFT_NAME)}
        self.assertEqual(names, {"old", "new", "full.diff", "metadata.json", "index.md",
                                 "tools", "unpaired.txt", "derived.diff", review.DRAFT_NAME})
        (self.work / "old").rename(self.work / "removed")
        with self.assertRaises(agent.AgentProcessError):
            review._inputs(self.work)
