"""tools/q.py verify-review 与 apply_fact_review 的真实文件集成测试。"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from pipeline.tests import support
from tools import judge_query as q


PROJECT_ROOT = Path(__file__).resolve().parents[2]
QUERY_SOURCE = PROJECT_ROOT / "tools" / "judge_query.py"


class FactReviewIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = support.temp_dir("fact-review-")
        self.addCleanup(support.cleanup, self.root)
        (self.root / "tools").mkdir()
        shutil.copyfile(QUERY_SOURCE, self.root / "tools" / "q.py")
        self.write("old/task/page.txt", "旧价格每天 1 元\n旧标题\n旧正文\n旧证据片段\n")
        self.write("new/task/page.txt", "新价格每月 2 元\n新标题\n新正文\n原证据片段\n")

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_json(self, name: str, value: object) -> Path:
        return self.write(name, json.dumps(value, ensure_ascii=False, indent=2) + "\n")

    def run_cli(self) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "tools/q.py", "verify-review"],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

    def draft(self) -> dict:
        return {
            "level": 2,
            "title": "标题原稿",
            "conclusion": "结论原稿",
            "summary_points": ["旧价格每天 1 元，其他不变", "第二条保持"],
            "analysis": {
                "sections": [
                    {"title": "旧标题", "text": "旧正文"},
                    {"title": "第二段", "text": "第二段正文"},
                ],
            },
            "impacts": ["旧影响"],
            "evidence": [{
                "claim": "原证据",
                "quote": "原证据片段",
                "locator": "new/task/page.txt:4",
            }],
        }

    def proof(self) -> list[dict]:
        return [{"locator": "new/task/page.txt:1", "quote": "新价格每月 2 元"}]

    def edit(self, field: str, before: str, after: str, **overrides) -> dict:
        value = {
            "field": field,
            "before": before,
            "after": after,
            "reason": "原稿与原文不符",
            "refs": [1],
        }
        value.update(overrides)
        return value

    def review(self, status: str, edits: list[dict], *, proof: list[dict] | None = None) -> dict:
        return {
            "status": status,
            "reason": "已对照原文复核",
            "proof": self.proof() if proof is None else proof,
            "edits": edits,
        }

    def assert_rejected(self, report: dict, *, scope: str, draft: dict | None = None) -> str:
        source = self.draft() if draft is None else draft
        original = copy.deepcopy(source)
        with self.assertRaises(ValueError) as caught:
            q.apply_fact_review(source, report, root=self.root)
        message = str(caught.exception)
        self.assertIn(scope, message)
        self.assertEqual(source, original)
        return message

    def test_correct_applies_same_field_edits_and_cli_previews_without_writing(self) -> None:
        draft = self.draft()
        original = copy.deepcopy(draft)
        edits = [
            self.edit("summary_points.0", "每天", "每月", reason="周期写错"),
            self.edit("summary_points.0", "1 元", "2 元", reason="金额写错"),
            self.edit("conclusion", "结论原稿", "结论更正"),
            self.edit("impacts.0", "旧影响", "新影响"),
            self.edit("analysis.sections.0.title", "旧标题", "新标题"),
            self.edit("analysis.sections.0.text", "旧正文", "新正文"),
        ]
        report = self.review("correct", edits)
        report_before = copy.deepcopy(report)

        corrected = q.apply_fact_review(draft, report, root=self.root)

        self.assertIsNot(corrected, draft)
        self.assertEqual(draft, original)
        self.assertEqual(report, report_before)
        self.assertEqual(corrected["summary_points"][0], "旧价格每月 2 元，其他不变")
        self.assertEqual(corrected["conclusion"], "结论更正")
        self.assertEqual(corrected["impacts"][0], "新影响")
        self.assertEqual(corrected["analysis"]["sections"][0], {
            "title": "新标题",
            "text": "新正文",
        })
        self.assertEqual(corrected["level"], original["level"])
        self.assertEqual(corrected["evidence"], original["evidence"])
        self.assertEqual(corrected["summary_points"][1], original["summary_points"][1])
        self.assertEqual(list(corrected), list(original))

        draft_path = self.write_json("draft.json", draft)
        review_path = self.write_json("review.json", report)
        draft_bytes = draft_path.read_bytes()
        review_bytes = review_path.read_bytes()
        proc = self.run_cli()

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for text in (
            "复核报告合规", "状态：correct", "原因：已对照原文复核",
            "summary_points.0：旧价格每月 2 元，其他不变",
            "conclusion：结论更正", "impacts.0：新影响",
            "analysis.sections.0.title：新标题",
            "analysis.sections.0.text：新正文",
        ):
            self.assertIn(text, proc.stdout)
        self.assertEqual(draft_path.read_bytes(), draft_bytes)
        self.assertEqual(review_path.read_bytes(), review_bytes)

    def test_pass_and_rejudge_are_valid_with_empty_edits(self) -> None:
        draft = self.draft()
        original = copy.deepcopy(draft)
        for status in ("pass", "rejudge"):
            with self.subTest(status=status):
                report = self.review(status, [])
                result = q.apply_fact_review(draft, report, root=self.root)
                self.assertEqual(result, draft)
                self.assertEqual(draft, original)
                self.write_json("draft.json", draft)
                self.write_json("review.json", report)
                proc = self.run_cli()
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("复核报告合规", proc.stdout)
                self.assertIn(f"状态：{status}", proc.stdout)
                self.assertIn("原因：已对照原文复核", proc.stdout)

    def test_tampering_level_or_evidence_is_rejected(self) -> None:
        draft = self.draft()
        original = copy.deepcopy(draft)
        for field in ("level", "evidence", "evidence.0.quote"):
            with self.subTest(field=field):
                report = self.review("correct", [
                    self.edit(field, "SECRET_BEFORE", "SECRET_AFTER", reason="SECRET_REASON"),
                ])
                message = self.assert_rejected(report, scope="edits[1]", draft=draft)
                self.assertNotIn("SECRET_", message)
                self.assertNotIn(field, message)
        self.assertEqual(draft, original)

        bad_report = self.review("correct", [
            self.edit("level", "SECRET_BEFORE", "SECRET_AFTER"),
        ])
        self.write_json("draft.json", draft)
        self.write_json("review.json", bad_report)
        proc = self.run_cli()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("edits[1]", proc.stdout + proc.stderr)
        self.assertNotIn("SECRET_", proc.stdout + proc.stderr)

    def test_proof_quote_and_unreachable_locators_are_rejected(self) -> None:
        self.write("new/manifest.json", "新价格每月 2 元\n")
        self.write("outside.txt", "新价格每月 2 元\n")
        self.write("new/task/other.txt", "新价格每月 2 元\n")
        base_proof = {"locator": "new/task/page.txt:1", "quote": "新价格每月 2 元"}

        cases = [
            ("missing_quote", {**base_proof, "quote": "SECRET_NOT_IN_FILE"}),
            ("missing_file", {**base_proof, "locator": "new/task/missing.txt:1"}),
            ("derived_side", {**base_proof, "locator": "derived/new/task/page.txt:1"}),
            ("bare_path", {**base_proof, "locator": "task/page.txt:1"}),
            ("root_manifest", {**base_proof, "locator": "manifest.json:1"}),
            ("side_manifest", {**base_proof, "locator": "new/manifest.json:1"}),
            ("traversal", {**base_proof, "locator": "new/../outside.txt:1"}),
            ("absolute_outside", {
                **base_proof,
                "locator": f"{self.root / 'outside.txt'}:1",
            }),
        ]
        for name, proof in cases:
            with self.subTest(case=name):
                report = self.review("pass", [], proof=[proof])
                message = self.assert_rejected(report, scope="proof[1]")
                self.assertNotIn("SECRET_", message)
                self.assertNotIn("outside.txt", message)
                self.assertNotIn("manifest.json", message)

        link = self.root / "new" / "task" / "linked.txt"
        try:
            os.symlink(self.root / "new" / "task" / "page.txt", link)
        except OSError:
            link = None
        if link is not None:
            try:
                report = self.review("pass", [], proof=[{
                    "locator": "new/task/linked.txt:1",
                    "quote": "新价格每月 2 元",
                }])
                message = self.assert_rejected(report, scope="proof[1]")
                self.assertIn("符号链接", message)
            finally:
                link.unlink(missing_ok=True)

        old_report = self.review("pass", [], proof=[{
            "locator": "old/task/page.txt:1",
            "quote": "旧价格每天 1 元",
        }])
        self.assertEqual(q.apply_fact_review(self.draft(), old_report, root=self.root), self.draft())

    def test_refs_must_be_valid_one_based_proof_indexes(self) -> None:
        draft = self.draft()
        invalid_refs = ([], [0], [2], [-1], [True], ["1"], 1)
        for refs in invalid_refs:
            with self.subTest(refs=refs):
                report = self.review("correct", [
                    self.edit("conclusion", "结论原稿", "结论更正", refs=refs),
                ])
                message = self.assert_rejected(report, scope="edits[1]", draft=draft)
                self.assertNotIn("SECRET_", message)

        proof = [
            {"locator": "new/task/page.txt:1", "quote": "新价格每月 2 元"},
            {"locator": "new/task/page.txt:2", "quote": "新标题"},
        ]
        report = self.review("correct", [
            self.edit("conclusion", "结论原稿", "结论更正", refs=[1, 2]),
        ], proof=proof)
        corrected = q.apply_fact_review(draft, report, root=self.root)
        self.assertEqual(corrected["conclusion"], "结论更正")

    def test_edits_require_unique_original_match_no_overlap_and_no_noop(self) -> None:
        draft = self.draft()
        draft["summary_points"][0] = "甲乙甲乙"
        original = copy.deepcopy(draft)

        cases = [
            ("missing", [self.edit("conclusion", "SECRET_BEFORE", "SECRET_AFTER")], "edits[1]"),
            ("ambiguous", [self.edit("summary_points.0", "甲乙", "丙丁")], "edits[1]"),
            ("overlap", [
                self.edit("summary_points.0", "甲乙甲", "一"),
                self.edit("summary_points.0", "乙甲乙", "二"),
            ], "edits[2]"),
            ("noop", [self.edit("conclusion", "结论原稿", "结论原稿")], "edits[1]"),
            ("long_conclusion", [self.edit("conclusion", "结论原稿", "词" * 501)], "review"),
            ("blank_after", [self.edit("conclusion", "结论原稿", "   ")], "edits[1]"),
            ("blank_reason", [self.edit("conclusion", "结论原稿", "结论更正", reason="  ")], "edits[1]"),
            ("relative_to_initial", [
                self.edit("conclusion", "结论原稿", "中间稿"),
                self.edit("conclusion", "中间稿", "终稿"),
            ], "edits[2]"),
            ("unsupported_field", [self.edit("summary_points.01", "甲乙", "丙丁")], "edits[1]"),
            ("missing_target", [self.edit("impacts.9", "任意", "新值")], "edits[1]"),
        ]
        for name, edits, scope in cases:
            with self.subTest(case=name):
                report = self.review("correct", edits)
                message = self.assert_rejected(report, scope=scope, draft=draft)
                self.assertNotIn("SECRET_", message)
        self.assertEqual(draft, original)

    def test_report_shape_and_status_rules_are_strict(self) -> None:
        draft = self.draft()
        valid_proof = self.proof()
        cases = [
            ("extra_key", {
                **self.review("pass", []),
                "extra": "SECRET_EXTRA",
            }, "review"),
            ("bad_status", {
                **self.review("pass", []),
                "status": "SECRET_STATUS",
            }, "review"),
            ("blank_reason", {
                **self.review("pass", []),
                "reason": "   ",
            }, "review"),
            ("empty_proof", self.review("pass", [], proof=[]), "review"),
            ("pass_with_edit", self.review("pass", [
                self.edit("conclusion", "结论原稿", "结论更正"),
            ]), "review"),
            ("correct_without_edit", self.review("correct", []), "review"),
            ("proof_extra_key", self.review("pass", [], proof=[
                {**valid_proof[0], "extra": "SECRET_PROOF"},
            ]), "proof[1]"),
        ]
        for name, report, scope in cases:
            with self.subTest(case=name):
                message = self.assert_rejected(report, scope=scope, draft=draft)
                self.assertNotIn("SECRET_", message)

    def test_cli_failure_is_nonzero_and_missing_or_bad_files_are_read_only(self) -> None:
        draft_path = self.write_json("draft.json", self.draft())
        draft_bytes = draft_path.read_bytes()
        missing = self.run_cli()
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("review.json", missing.stdout + missing.stderr)
        self.assertEqual(draft_path.read_bytes(), draft_bytes)

        bad_json = self.write("review.json", "{broken")
        bad_bytes = bad_json.read_bytes()
        invalid = self.run_cli()
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("review.json", invalid.stdout + invalid.stderr)
        self.assertEqual(draft_path.read_bytes(), draft_bytes)
        self.assertEqual(bad_json.read_bytes(), bad_bytes)

        report = self.review("pass", [], proof=[{
            "locator": "new/task/page.txt:1",
            "quote": "SECRET_NOT_FOUND",
        }])
        self.write_json("review.json", report)
        report_bytes = (self.root / "review.json").read_bytes()
        failed = self.run_cli()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("proof[1]", failed.stdout + failed.stderr)
        self.assertNotIn("SECRET_NOT_FOUND", failed.stdout + failed.stderr)
        self.assertEqual(draft_path.read_bytes(), draft_bytes)
        self.assertEqual((self.root / "review.json").read_bytes(), report_bytes)


if __name__ == "__main__":
    unittest.main()
