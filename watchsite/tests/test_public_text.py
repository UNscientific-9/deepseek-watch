from __future__ import annotations

import unittest

from watchsite import public_text, recheck_apply, recheck_verdict
from watchsite.tests.test_recheck import make_event, make_verdict


class PublicTextTests(unittest.TestCase):
    def test_exact_terms(self) -> None:
        cases = [
            "具体可见效果尚待核对",
            "该变化待核实",
            "具体位置无法确认",
            "目前无法判断影响",
            "具体位置无法定位",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(public_text.text_problem(text), text)

    def test_synonym_and_normalization(self) -> None:
        cases = [
            "具体可见效果尚待核\u200b对",  # 零宽字符
            "无\u3000法\u3000确\u3000认",  # 全角空格
            "尚-待-核-对",  # 拆字分隔符
            "具体细节未知",
            "目前还看不出具体变化",
            "有待进一步观察",
            "有待后续观察",
            "尚待进一步核实",
            "实际影响目前无法判断",
            "无法逐一确认",
            "尚无定论",
            "具体以实际页面为准",
            "This is TBD",
            "ＴＢＤ",  # 全角英文
            "unable_to_confirm",  # 下划线拆分
            "We were unable to confirm the result",
            "The change could not be determined",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(public_text.text_problem(text), text)

    def test_normal_english_is_not_blocked(self) -> None:
        for text in (
            "Please confirm your password before continuing.",
            "Enter the confirmation code sent to your email.",
            "Unknown device",
            "This device is unknown.",
        ):
            with self.subTest(text=text):
                self.assertEqual(public_text.text_problem(text), "")

    def test_scan_event_paths(self) -> None:
        event = make_event()
        event["title"] = "标题尚待核对"
        event["summary"] = "摘要无法判断"
        event["impact"] = "影响无法确认"
        event["action"] = "建议待核实"
        event["payload"]["what_changed"] = "变化尚待核对"
        event["payload"]["analysis"]["tldr"] = "省流无法确认"
        event["payload"]["analysis"]["visible_changes"] = ["具体位置无法定位"]
        event["payload"]["recheck"] = {
            "basis": "依据尚待核对",
            "reason": "理由无法判断",
            "level_suggestion": {"reason": "级别理由待核实"},
            "evidence": [{"url": "https://chat.deepseek.com/", "finding": "发现无法确认"}],
        }
        event["changes_detail"] = [
            {"page": "测试", "bullets": ["变化细节未知"], "note": "备注无法确认", "diff": ""}
        ]
        paths = {item["path"] for item in public_text.scan_event(event)}
        for wanted in (
            "title",
            "summary",
            "impact",
            "action",
            "payload.what_changed",
            "payload.analysis.tldr",
            "payload.analysis.visible_changes[0]",
            "payload.recheck.basis",
            "payload.recheck.reason",
            "payload.recheck.level_suggestion.reason",
            "payload.recheck.evidence[0].finding",
            "changes_detail[0].bullets[0]",
            "changes_detail[0].note",
        ):
            self.assertIn(wanted, paths)

    def test_scan_event_analysis_sections_and_diff_exempt(self) -> None:
        event = make_event()
        event["payload"]["analysis"]["tldr_points"] = ["要点尚待核对"]
        event["payload"]["analysis"]["sections"] = [
            {"title": "标题待核实", "paragraphs": ["段落无法确认"]}
        ]
        event["changes_detail"] = [
            {"page": "测试", "bullets": [], "note": "", "diff": "- 无法确认\n+ 尚待核对"}
        ]
        paths = {item["path"] for item in public_text.scan_event(event)}
        self.assertIn("payload.analysis.tldr_points[0]", paths)
        self.assertIn("payload.analysis.sections[0].title", paths)
        self.assertIn("payload.analysis.sections[0].paragraphs[0]", paths)
        self.assertFalse(any("diff" in path for path in paths))

    def test_gap_fields_are_exempt(self) -> None:
        event = make_event()
        event["payload"]["analysis"]["evidence_gaps"] = ["无法确认的部分"]
        event["payload"]["analysis"]["model_note"] = "无法确认"
        event["payload"]["recheck"] = {
            "limitations": ["无法确认"],
            "checks": ["无法确认"],
        }
        self.assertEqual(public_text.scan_event(event), [])

    def test_public_fields_constant(self) -> None:
        for path in ("title", "summary", "payload.what_changed", "payload.analysis.tldr"):
            self.assertIn(path, public_text.PUBLIC_FIELDS)


class VerdictPublicTextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.event = make_event()

    def assert_rejected(self, **overrides) -> None:
        with self.assertRaises(recheck_verdict.VerdictError):
            recheck_verdict.validate_verdict(
                make_verdict(self.event, **overrides), event=self.event
            )

    def test_confirmed_partial_rejected(self) -> None:
        self.assert_rejected(quality="partial")

    def test_quality_verdict_matrix(self) -> None:
        # partial 只能配 uncertain；uncertain 也必须 partial；confirmed 只能 ok/internal。
        self.assert_rejected(verdict="uncertain", quality="ok")
        self.assert_rejected(verdict="confirmed", quality="repaired")
        value = recheck_verdict.validate_verdict(
            make_verdict(self.event, verdict="uncertain", quality="partial"),
            event=self.event,
        )
        self.assertEqual((value["verdict"], value["quality"]), ("uncertain", "partial"))

    def test_confirmed_internal_allowed(self) -> None:
        value = recheck_verdict.validate_verdict(
            make_verdict(self.event, quality="internal"), event=self.event
        )
        self.assertEqual(value["quality"], "internal")

    def test_public_fields_rejected(self) -> None:
        self.assert_rejected(title="标题尚待核对")
        self.assert_rejected(summary="具体可见效果尚待核对")
        self.assert_rejected(impact="影响无法确认")
        self.assert_rejected(action="建议待核实")
        self.assert_rejected(basis="依据无法判断")
        self.assert_rejected(basis="依据尚\u200b待核对")
        self.assert_rejected(reason="理由无法定位")
        self.assert_rejected(title="ＴＢＤ")
        self.assert_rejected(
            level_suggestion={
                "suggested": 2,
                "reason": "级别理由待核实",
                "evidence": [],
            }
        )

    def test_evidence_finding_rejected(self) -> None:
        self.assert_rejected(
            evidence=[{"url": "https://chat.deepseek.com/", "finding": "无法确认"}]
        )

    def test_normal_english_valid(self) -> None:
        value = recheck_verdict.validate_verdict(
            make_verdict(
                self.event,
                summary="Please confirm your password before continuing.",
            ),
            event=self.event,
        )
        self.assertIn("confirm your password", value["summary"])


class ApplyPublicTextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.event = make_event()

    def test_partial_does_not_apply_text(self) -> None:
        original_title = self.event["title"]
        original_summary = self.event["summary"]
        verdict = make_verdict(
            self.event,
            quality="partial",
            title="新的标题",
            summary="新的摘要",
        )
        result = recheck_apply.apply_recheck(self.event, verdict, apply_level=False)
        self.assertEqual(self.event["title"], original_title)
        self.assertEqual(self.event["summary"], original_summary)
        self.assertNotIn("title", result["applied"])
        self.assertNotIn("summary", result["applied"])
        self.assertEqual(result["applied"], ["quality"])

    def test_partial_does_not_touch_vague_old_copy(self) -> None:
        self.event["summary"] = "具体可见效果尚待核对。"
        verdict = make_verdict(
            self.event,
            verdict="uncertain",
            quality="partial",
            title="新标题",
            summary="新摘要",
            impact="新影响",
            action="新建议",
        )
        result = recheck_apply.apply_recheck(self.event, verdict, apply_level=False)
        self.assertEqual(self.event["summary"], "具体可见效果尚待核对。")
        self.assertEqual(result["applied"], ["quality"])

    def test_confirmed_ok_empty_replacement_with_vague_old_text_raises(self) -> None:
        self.event["summary"] = "具体可见效果尚待核对。"
        verdict = make_verdict(self.event, summary="")
        with self.assertRaises(recheck_apply.ApplyError):
            recheck_apply.apply_recheck(self.event, verdict, apply_level=False)

    def test_apply_rejects_vague_replacement_even_if_verdict_skipped_validation(self) -> None:
        verdict = make_verdict(self.event, title="标题无法确认")
        with self.assertRaises(recheck_apply.ApplyError):
            recheck_apply.apply_recheck(self.event, verdict, apply_level=False)
        self.assertEqual(self.event["title"], "对话页新增提示")

    def test_confirmed_ok_with_replacement_writes_and_records(self) -> None:
        self.event["summary"] = "具体可见效果尚待核对。"
        verdict = make_verdict(self.event, summary="对话页新增一条可看到的提示。")
        result = recheck_apply.apply_recheck(self.event, verdict, apply_level=False)
        self.assertIn("summary", result["applied"])
        self.assertEqual(self.event["summary"], "对话页新增一条可看到的提示。")
        record = self.event["payload"]["recheck"]
        self.assertEqual(record["quality"], "ok")
        self.assertIn("evidence_version", record)
        self.assertTrue(record["for_summary"])
        self.assertFalse(record["for_title"])
        self.assertFalse(record["for_impact"])
        self.assertFalse(record["for_action"])
        self.assertEqual(record["for_fields"], ["summary"])


if __name__ == "__main__":
    unittest.main()
