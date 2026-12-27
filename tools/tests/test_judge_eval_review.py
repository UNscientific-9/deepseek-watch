"""tools/judge_eval 离线盲评与人工复核集成测试。"""

from __future__ import annotations

import io
import json
import shutil
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
for _extra in (ROOT, ROOT / "tools"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from tools.judge_eval.__main__ import main  # noqa: E402
from tools.tests.support import cleanup, temp_dir  # noqa: E402


class ReviewIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("judge-eval-review-")
        self.addCleanup(cleanup, self.root)
        self.out = self.root / "run"
        self.out.mkdir()
        self.rows: list[dict] = []

    def _answer(self, level: int = 2, *, title: str = "规则弹窗调整", quote: str = "BUTTON_IN_MODAL") -> dict:
        return {
            "level": level,
            "title": title,
            "summary_points": ["申请前先显示规则弹窗"],
            "conclusion": "申请按钮移入弹窗底部，旧模板提示统一。",
            "analysis": {"sections": [{"title": "交互", "text": "按钮从页头移入弹窗。"}]},
            "impacts": ["申请用户需先确认规则"],
            "evidence": [{
                "claim": "按钮位于弹窗底部",
                "quote": quote,
                "locator": "new/a.txt:1",
            }],
            "major_topic": {"hit": True, "kind": "交互行为变化", "why": "WHY_LEVEL_SENTINEL 等级3"},
        }

    def _add_case(
        self,
        group: str,
        variant: str,
        answer: dict | None,
        *,
        error: str = "",
        pending: bool = False,
        out: Path | None = None,
    ) -> dict:
        target = out or self.out
        workdir = target / group / variant
        (workdir / "tools").mkdir(parents=True, exist_ok=True)
        (workdir / "old").mkdir(exist_ok=True)
        (workdir / "new").mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "tools" / "judge_query.py", workdir / "tools" / "q.py")
        (workdir / "old" / "a.txt").write_text("OLD_VALUE\n", encoding="utf-8")
        (workdir / "new" / "a.txt").write_text("BUTTON_IN_MODAL\n", encoding="utf-8")
        (workdir / "full.diff").write_text("-OLD_VALUE\n+BUTTON_IN_MODAL\n", encoding="utf-8")
        if answer is not None:
            (workdir / "analysis.json").write_text(
                json.dumps(answer, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        if pending:
            (workdir / "pending-evidence.json").write_text(
                json.dumps({"status": "pending_evidence", "reason": "缺原文"}, ensure_ascii=False),
                encoding="utf-8",
            )
        row = {
            "group": group,
            "variant": variant,
            "source": "platform",
            "old": "2026-01-01T00-00-00",
            "new": "2026-01-02T00-00-00",
            "level": answer.get("level") if isinstance(answer, dict) else None,
            "reference_level": 3,
            "points": ["LEAK_POINT_SENTINEL"],
            "qcheck": {"ok": True},
            "answer_written": answer is not None,
            "error": error,
        }
        if out is None:
            self.rows.append(row)
        return row

    def _flush(self) -> None:
        (self.out / "summary.json").write_text(
            json.dumps(self.rows, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _run_cli(self, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(list(args))
        return code, buf.getvalue()

    def _prepare(self) -> dict:
        self._flush()
        code, output = self._run_cli("review", "--out", str(self.out), "--prepare")
        self.assertEqual(code, 0, output)
        return json.loads((self.out / "blind-review.json").read_text(encoding="utf-8"))

    def _fill(self, payload: dict) -> None:
        payload["reviewer"] = "验收员"
        payload["items"][0]["independent_level"] = 0
        payload["items"][0]["facts"] = "已对照原文核实，发现一处因果误读。"
        payload["items"][0]["missed_changes"] = "旧模板提示统一未被单独列出。"
        payload["items"][0]["over_inference"] = "无依据断言必须重新授权。"
        payload["items"][0]["evidence"] = "引文存在，但不能证明服务端权限变化。"
        payload["items"][0]["level_reason"] = "只是交互流程细节，未达到三级硬触发。"
        if len(payload["items"]) > 1:
            payload["items"][1]["independent_level"] = 0
            payload["items"][1]["facts"] = "已逐条核对，无事实错误。"
            payload["items"][1]["missed_changes"] = "无。"
            payload["items"][1]["over_inference"] = "无。"
            payload["items"][1]["evidence"] = "引文与原文一致，支持结论。"
            payload["items"][1]["level_reason"] = "影响达到三级硬触发。"

    def test_prepare_only_includes_valid_answers_and_hides_blind_fields(self) -> None:
        self._add_case("case-alpha", "VAR_ALPHA", self._answer(2, title="ALPHA_TITLE"))
        self._add_case("case-beta", "VAR_BETA", self._answer(3, title="BETA_TITLE"))
        self._add_case("case-bad", "VAR_BAD", self._answer(title="BAD_QUOTE_TITLE", quote="NOT_IN_FILE"))
        self._add_case("case-pending", "VAR_PENDING", self._answer(title="PENDING_TITLE"), pending=True)
        self._add_case("case-failed", "VAR_FAILED", self._answer(title="FAILED_TITLE"), error="boom")
        self.rows.append({"group": "../escape", "variant": "VAR_ESCAPE", "source": "platform", "old": "x", "new": "y"})
        payload = self._prepare()
        packet = (self.out / "blind-review.md").read_text(encoding="utf-8")
        template = (self.out / "blind-review.json").read_text(encoding="utf-8")
        self.assertEqual([item["blind_id"] for item in payload["items"]], ["盲评-01", "盲评-02"])
        for hidden in (
            "VAR_ALPHA", "VAR_BETA", "case-alpha", "case-beta", "reference_level",
            "LEAK_POINT_SENTINEL", "BAD_QUOTE_TITLE", "PENDING_TITLE", "FAILED_TITLE",
            "WHY_LEVEL_SENTINEL", '"why"',
        ):
            self.assertNotIn(hidden, packet)
            self.assertNotIn(hidden, template)
        self.assertNotIn('"level"', packet)
        self.assertNotIn("candidate_level", template)
        self.assertIn("ALPHA_TITLE", packet)
        self.assertIn("BUTTON_IN_MODAL", packet)
        self.assertIn("-OLD_VALUE", packet)
        self.assertIn('"hit": true', packet)
        self.assertIn("交互行为变化", packet)
        self.assertEqual(set(payload["items"][0]), {
            "blind_id", "independent_level", "facts", "missed_changes",
            "over_inference", "evidence", "level_reason",
        })

    def test_prepare_refuses_to_overwrite_existing_review(self) -> None:
        self._add_case("case-alpha", "VAR_ALPHA", self._answer())
        self._prepare()
        template = self.out / "blind-review.json"
        original = template.read_text(encoding="utf-8")
        template.write_text(original.replace('"reviewer": ""', '"reviewer": "已填写"'), encoding="utf-8")
        filled = template.read_text(encoding="utf-8")
        code, output = self._run_cli("review", "--out", str(self.out), "--prepare")
        self.assertEqual(code, 1)
        self.assertIn("拒绝覆盖", output)
        self.assertEqual(template.read_text(encoding="utf-8"), filled)

    def test_submit_rejects_blank_review_and_outside_file(self) -> None:
        self._add_case("case-alpha", "VAR_ALPHA", self._answer())
        payload = self._prepare()
        payload["reviewer"] = "验收员"
        path = self.out / "blind-review.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        code, output = self._run_cli("review", "--out", str(self.out), "--submit", str(path))
        self.assertEqual(code, 1)
        for field in ("independent_level", "facts", "missed_changes", "over_inference", "evidence", "level_reason"):
            self.assertIn(field, output)
        self.assertFalse((self.out / "review-report.md").exists())
        outside = self.root / "outside-review.json"
        outside.write_text("OUTSIDE_SENTINEL", encoding="utf-8")
        code, output = self._run_cli("review", "--out", str(self.out), "--submit", str(outside))
        self.assertEqual(code, 1)
        self.assertIn("不在运行目录内", output)
        self.assertNotIn("OUTSIDE_SENTINEL", output)

    def test_submit_reveals_candidate_and_variant_after_review(self) -> None:
        self._add_case("case-alpha", "VAR_ALPHA", self._answer(2))
        self._add_case("case-beta", "VAR_BETA", self._answer(3))
        payload = self._prepare()
        self._fill(payload)
        path = self.out / "blind-review.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        code, output = self._run_cli("review", "--out", str(self.out), "--submit", str(path))
        self.assertEqual(code, 0, output)
        report = (self.out / "review-report.md").read_text(encoding="utf-8")
        for expected in (
            "验收员", "case-alpha", "VAR_ALPHA", "case-beta", "VAR_BETA",
            "候选级别：2，独立级别：0，级别分歧：是",
            "候选级别：3，独立级别：0，级别分歧：是",
            "旧模板提示统一未被单独列出。", "引文存在，但不能证明服务端权限变化。",
        ):
            self.assertIn(expected, report)
        self.assertNotIn("LEAK_POINT_SENTINEL", report)
        self.assertNotIn("reference_level", report)
        self.assertNotIn("自动判分", packet_guard := (self.out / "blind-review.md").read_text(encoding="utf-8"))
        self.assertTrue(packet_guard)

    def test_blind_order_is_stable_when_variant_labels_swap(self) -> None:
        def order_for(name: str, placements: list[tuple[str, str, str]]) -> bool:
            out = self.root / name
            out.mkdir()
            rows = [
                self._add_case(group, variant, self._answer(title=title), out=out)
                for group, variant, title in placements
            ]
            (out / "summary.json").write_text(
                json.dumps(rows, ensure_ascii=False), encoding="utf-8",
            )
            code, output = self._run_cli("review", "--out", str(out), "--prepare")
            self.assertEqual(code, 0, output)
            packet = (out / "blind-review.md").read_text(encoding="utf-8")
            return packet.index("ALPHA_TITLE") < packet.index("BETA_TITLE")

        first = order_for("order-first", [
            ("case-one", "A_VARIANT", "ALPHA_TITLE"),
            ("case-two", "Z_VARIANT", "BETA_TITLE"),
        ])
        second = order_for("order-second", [
            ("case-one", "Z_VARIANT", "ALPHA_TITLE"),
            ("case-two", "A_VARIANT", "BETA_TITLE"),
        ])
        self.assertEqual(first, second)

    def test_material_warnings_and_excluded_count_are_explicit(self) -> None:
        self._add_case("case-alpha", "VAR_ALPHA", self._answer(2))
        self._add_case("case-beta", "VAR_BETA", self._answer(3))
        self._add_case("case-failed", "VAR_FAILED", self._answer(1), error="boom")
        alpha = self.out / "case-alpha" / "VAR_ALPHA"
        (alpha / "full.diff").unlink()
        (alpha / "unpaired.txt").write_text("UNPAIRED_SENTINEL\n", encoding="utf-8")
        no_evidence = self._answer(1, title="NO_EVIDENCE_TITLE")
        no_evidence["evidence"] = []
        (self.out / "case-beta" / "VAR_BETA" / "analysis.json").write_text(
            json.dumps(no_evidence, ensure_ascii=False), encoding="utf-8",
        )
        payload = self._prepare()
        self._fill(payload)
        packet = (self.out / "blind-review.md").read_text(encoding="utf-8")
        for warning in (
            "缺 full.diff，不能视为全量复核",
            "存在未配对原文（unpaired.txt），不能视为全量复核",
            "候选答案没有 evidence 条目，属于缺证，不能视为全量复核",
        ):
            self.assertIn(warning, packet)
        path = self.out / "blind-review.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        code, output = self._run_cli("review", "--out", str(self.out), "--submit", str(path))
        self.assertEqual(code, 0, output)
        report = (self.out / "review-report.md").read_text(encoding="utf-8")
        self.assertIn("未纳入：1 条", report)
        self.assertIn("材料告警：2 条（不能视为全量复核）", report)
        self.assertIn("缺 full.diff，不能视为全量复核", report)
        self.assertIn("候选答案没有 evidence 条目，属于缺证，不能视为全量复核", report)

    def test_submit_rejects_stale_answer_and_no_valid_answer_is_rejected(self) -> None:
        self._add_case("case-alpha", "VAR_ALPHA", self._answer(2))
        payload = self._prepare()
        self._fill(payload)
        path = self.out / "blind-review.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        changed = self._answer(2)
        changed["conclusion"] = "盲评后答案发生变化。"
        (self.out / "case-alpha" / "VAR_ALPHA" / "analysis.json").write_text(
            json.dumps(changed, ensure_ascii=False),
            encoding="utf-8",
        )
        code, output = self._run_cli("review", "--out", str(self.out), "--submit", str(path))
        self.assertEqual(code, 1)
        self.assertIn("运行产物已变化", output)

        other = self.root / "bad-run"
        other.mkdir()
        bad_answer = self._answer(title="BAD_ONLY_TITLE", quote="NOT_IN_FILE")
        workdir = other / "case-bad" / "VAR_BAD"
        (workdir / "tools").mkdir(parents=True)
        shutil.copyfile(ROOT / "tools" / "judge_query.py", workdir / "tools" / "q.py")
        (workdir / "old").mkdir()
        (workdir / "new").mkdir()
        (workdir / "old" / "a.txt").write_text("OLD_VALUE\n", encoding="utf-8")
        (workdir / "new" / "a.txt").write_text("BUTTON_IN_MODAL\n", encoding="utf-8")
        (workdir / "full.diff").write_text("-OLD\n+NEW\n", encoding="utf-8")
        (workdir / "analysis.json").write_text(json.dumps(bad_answer, ensure_ascii=False), encoding="utf-8")
        (other / "summary.json").write_text(json.dumps([{
            "group": "case-bad", "variant": "VAR_BAD", "source": "platform",
            "old": "x", "new": "y", "qcheck": {"ok": False}, "error": "",
        }], ensure_ascii=False), encoding="utf-8")
        code, output = self._run_cli("review", "--out", str(other), "--prepare")
        self.assertEqual(code, 1)
        self.assertIn("没有通过现有校验的可复核答案", output)
        self.assertFalse((other / "blind-review.md").exists())


if __name__ == "__main__":
    unittest.main()
