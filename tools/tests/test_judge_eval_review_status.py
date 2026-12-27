"""tools/judge_eval 接入独立事实复核的真实文件集成测试。"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
for _extra in (ROOT, ROOT / "tools"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from pipeline import judge_agent, judge_review  # noqa: E402
from tools import replay_agent  # noqa: E402
from tools.judge_eval import report, runner, scorer  # noqa: E402
from tools.judge_eval.__main__ import main  # noqa: E402
from tools.tests.support import cleanup  # noqa: E402


def project_temp_dir(prefix: str) -> Path:
    base = ROOT / ".tmp"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{prefix}{uuid.uuid4().hex[:12]}"
    path.mkdir()
    return path


class ReviewStatusIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = project_temp_dir("judge-eval-review-status-")
        self.addCleanup(cleanup, self.root)
        self.proof = {"locator": "new/docs/notice.txt:1", "quote": "上限五人"}

    def _workspace(self, name: str) -> Path:
        work = self.root / name
        (work / "tools").mkdir(parents=True)
        (work / "old" / "docs").mkdir(parents=True)
        (work / "new" / "docs").mkdir(parents=True)
        shutil.copyfile(ROOT / "tools" / "judge_query.py", work / "tools" / "q.py")
        (work / "old" / "docs" / "notice.txt").write_text("上限三人。\n", encoding="utf-8")
        (work / "new" / "docs" / "notice.txt").write_text("上限五人。\n", encoding="utf-8")
        (work / "full.diff").write_text(
            "--- old/docs/notice.txt\n+++ new/docs/notice.txt\n@@ -1 +1 @@\n"
            "-上限三人。\n+上限五人。\n",
            encoding="utf-8",
        )
        (work / "metadata.json").write_text(
            json.dumps({"replay_facts": {}, "reasons": ["申请须知变化"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (work / "index.md").write_text("# 变化索引\n", encoding="utf-8")
        return work

    def _draft(self) -> dict:
        return {
            "level": 2,
            "title": "申请人数调整",
            "conclusion": "申请上限改为五人。",
            "summary_points": ["申请上限由三人改为五人。"],
            "impacts": ["现在可填五人。"],
            "analysis": {"sections": [{"title": "人数", "text": "上限从三人变成五人。"}]},
            "evidence": [
                {"claim": "旧上限", "locator": "old/docs/notice.txt:1", "quote": "上限三人"},
                {"claim": "新上限", **self.proof},
            ],
            "major_topic": {"hit": False},
            "no_change_check": {"answer": "上限有变"},
        }

    def _write(self, work: Path, name: str, data: dict) -> None:
        (work / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _report(self, status: str, edits: list[dict] | None = None) -> dict:
        return {
            "status": status,
            "reason": "已对照原文复核",
            "proof": [self.proof],
            "edits": edits or [],
        }

    def test_distributed_search_proofs_survive_verification_and_local_correction(self) -> None:
        work = self._workspace("proof-to-final")
        draft = self._draft()
        draft["impacts"] = ["现在可填八人。"]
        self._write(work, "draft.json", draft)

        def query(*args):
            return subprocess.run([sys.executable, "-B", "tools/q.py", *args], cwd=work,
                                  capture_output=True, text=True, encoding="utf-8")

        checks = query("check", "draft.json", "--review")
        self.assertEqual(checks.returncode, 0)
        self.assertIn("逐处对照计数和引文", checks.stdout)
        output = query("window", "上限", "五人", "--proof", "--ctx", "0")
        self.assertEqual(output.returncode, 0)
        proofs = [json.loads(row) for row in output.stdout.splitlines() if row.startswith('{"locator":')]
        self.assertEqual([p["locator"] for p in proofs], ["old/docs/notice.txt:1", "new/docs/notice.txt:1"])
        review = self._report("correct", [{"field": "impacts.0", "before": "八人", "after": "五人",
                                            "reason": "上限数字有误", "refs": [1, 2]}])
        review["proof"] = proofs
        self._write(work, "review.json", review)
        self.assertEqual(query("verify-review").returncode, 0)
        self.assertFalse((work / "analysis.json").exists())
        result = judge_review.finalize_review(work)
        self.assertEqual(result, self._draft())
        self.assertTrue(runner.run_qcheck(work)["ok"])

    def test_online_review_finalizer_metrics_reach_judge_eval_for_all_statuses(self) -> None:
        for status in ("pass", "correct", "rejudge", "incomplete"):
            with self.subTest(status=status):
                work = self._workspace(f"status-{status}")
                draft = self._draft()
                edits: list[dict] = []
                if status == "correct":
                    draft["impacts"] = ["现在可填八人。"]
                    edits = [{
                        "field": "impacts.0",
                        "before": "八人",
                        "after": "五人",
                        "reason": "上限数字有误",
                        "refs": [1],
                    }]
                self._write(work, judge_review.DRAFT_NAME, draft)
                if status != "incomplete":
                    self._write(work, judge_review.REPORT_NAME, self._report(status, edits))
                if status in ("pass", "correct"):
                    result = judge_review.finalize_review(work)
                    self.assertTrue((work / judge_agent.ANSWER_NAME).is_file())
                    self.assertEqual(result["level"], draft["level"])
                elif status == "rejudge":
                    with self.assertRaisesRegex(judge_agent.AgentProcessError, "重新判读"):
                        judge_review.finalize_review(work)
                    self.assertFalse((work / judge_agent.ANSWER_NAME).exists())

                stats = runner._run_stats(work, {
                    "turns": 2,
                    "tool_calls": 1,
                    "input": 10,
                    "output": 4,
                })
                self.assertEqual(stats["review_status"], status)
                self.assertEqual(stats["turns"], 2)
                self.assertIn("process", stats)
                if status == "pass":
                    self.assertEqual(stats["review_edits"], 0)
                    self.assertTrue(runner._answer_fields(work)["answer_written"])
                    self.assertTrue(runner.run_qcheck(work)["ok"])
                elif status == "correct":
                    self.assertEqual(stats["review_edits"], 1)
                    fields = runner._answer_fields(work)
                    self.assertTrue(fields["answer_written"])
                    self.assertEqual(fields["level"], 2)
                    self.assertTrue(runner.run_qcheck(work)["ok"])
                else:
                    self.assertNotIn("review_edits", stats)
                    self.assertFalse(runner._answer_fields(work)["answer_written"])

    def test_failed_review_blocks_stray_answer_and_qcheck(self) -> None:
        cases = (
            ("rejudge", self._report("rejudge"), "rejudge", "需重判"),
            ("incomplete", None, "incomplete", "未完成"),
            ("malformed", {"status": "pass"}, "incomplete", "未完成"),
        )
        for name, review_report, expected, label in cases:
            with self.subTest(name=name):
                work = self._workspace(f"blocked-{name}")
                self._write(work, judge_review.DRAFT_NAME, self._draft())
                self._write(work, judge_agent.ANSWER_NAME, self._draft())
                if review_report is not None:
                    self._write(work, judge_review.REPORT_NAME, review_report)

                stats = runner._run_stats(work, None)
                self.assertEqual(stats["review_status"], expected)
                fields = runner._answer_fields(work)
                self.assertFalse(fields["answer_written"])
                self.assertIsNone(fields["level"])
                self.assertEqual(fields["title"], "")
                self.assertEqual(fields["conclusion_chars"], 0)
                self.assertEqual(fields["evidence_count"], 0)
                checked = runner.run_qcheck(work)
                self.assertFalse(checked["ok"])
                self.assertIn(expected, checked["tail"])
                self.assertIn(label, checked["tail"])

    def test_real_replay_entry_goes_through_independent_review_before_launch(self) -> None:
        work = self._workspace("replay-review-entry")
        self._write(work, judge_review.DRAFT_NAME, self._draft())
        group = {
            "tag": "review-entry",
            "target": "docs",
            "old": "2026-01-01T00-00-00",
            "new": "2026-01-02T00-00-00",
        }
        with self.assertRaisesRegex(judge_agent.AgentProcessError, "前次复核"):
            replay_agent.run_replay(group, work, unit="review-entry-test", timeout=0.0)
        self.assertFalse((work / judge_agent.ANSWER_NAME).exists())
        self.assertFalse((work / "author").exists())
        self.assertFalse((work / "reviewer").exists())

    def test_summary_report_and_totals_keep_all_statuses_and_legacy_rows(self) -> None:
        rows = [
            {"group": "g-pass", "variant": "A", "wall_seconds": 1.0,
             "stats": {"review_status": "pass", "review_edits": 0},
             "qcheck": {"ok": True}, "answer_written": True, "error": ""},
            {"group": "g-correct", "variant": "A", "wall_seconds": 2.0,
             "stats": {"review_status": "correct", "review_edits": 2},
             "qcheck": {"ok": True}, "answer_written": True, "error": ""},
            {"group": "g-rejudge", "variant": "A", "wall_seconds": 3.0,
             "stats": {"review_status": "rejudge"},
             "qcheck": None, "answer_written": False, "error": "独立复核需重判"},
            {"group": "g-incomplete", "variant": "A", "wall_seconds": 4.0,
             "stats": {"review_status": "incomplete"},
             "qcheck": None, "answer_written": False, "error": "独立复核未完成"},
            {"group": "g-legacy", "variant": "A", "wall_seconds": 5.0,
             "stats": {}, "qcheck": {"ok": True}, "answer_written": True, "error": ""},
        ]
        out = self.root / "summary"
        runner.write_summary(out, rows, meta={"cases_sha256": runner.cases_sha256()})
        saved = runner.load_summary(out)
        self.assertEqual(
            [scorer.review_status(row) for row in saved],
            ["correct", "incomplete", "", "pass", "rejudge"],
        )
        by_group = {row["group"]: row for row in saved}
        self.assertEqual(by_group["g-pass"]["stats"]["review_status"], "pass")
        self.assertEqual(by_group["g-correct"]["stats"]["review_edits"], 2)
        self.assertEqual(by_group["g-rejudge"]["stats"]["review_status"], "rejudge")
        self.assertEqual(by_group["g-incomplete"]["stats"]["review_status"], "incomplete")
        self.assertEqual(scorer.review_status(by_group["g-legacy"]), "")
        self.assertEqual(scorer.review_label(by_group["g-legacy"]), "—")

        total = scorer.hard_totals(saved)[0]
        self.assertEqual(total["review_pass"], 1)
        self.assertEqual(total["review_correct"], 1)
        self.assertEqual(total["review_rejudge"], 1)
        self.assertEqual(total["review_incomplete"], 1)
        self.assertEqual(total["review_edits"], 2)

        path = report.write_report(out, cases_path=runner.CASES_PATH)
        text = path.read_text(encoding="utf-8")
        for expected in ("通过", "更正(2)", "需重判", "未完成", "—", "1/1/1/1", "更正处数"):
            self.assertIn(expected, text)
        legacy_line = next(line for line in text.splitlines() if line.startswith("| g-legacy |"))
        self.assertIn("| — | 是 |", legacy_line)

    def test_cli_exit_code_treats_only_pass_and_correct_as_success(self) -> None:
        data = self.root / "data"
        data.mkdir()
        for status, expected_code in (
            ("pass", 0),
            ("correct", 0),
            ("rejudge", 1),
            ("incomplete", 1),
        ):
            with self.subTest(status=status):
                out = self.root / f"cli-{status}"
                (out / "01-platform" / "candidate").mkdir(parents=True)
                row = {
                    "group": "01-platform",
                    "variant": "candidate",
                    "level": 2,
                    "qcheck": {"ok": True},
                    "answer_written": True,
                    "error": "",
                    "stats": {"review_status": status},
                }
                if status == "correct":
                    row["stats"]["review_edits"] = 1
                self.assertEqual(scorer.hard_totals([row])[0]["errors"], expected_code)
                (out / "summary.json").write_text(
                    json.dumps([row], ensure_ascii=False), encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    code = main([
                        "run", "--case", "01-platform", "--out", str(out),
                        "--data-dir", str(data),
                    ])
                self.assertEqual(code, expected_code)
                self.assertTrue((out / "report.md").is_file())


if __name__ == "__main__":
    unittest.main()
