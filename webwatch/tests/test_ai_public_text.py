"""公共文案去模糊回归：AI 提示词、normalize、fallback 与质量闸门。"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from webwatch import ai, quality


def _evidence(**extra) -> dict:
    evidence = {
        "source": "chat",
        "label": "Chat 网页",
        "old_commit": "old",
        "new_commit": "new",
        "totals": {"manifest": 10, "added": 0, "removed": 0, "changed": 2},
        "main_js": {"old_size": 100, "new_size": 120},
        "cjk_added": ["使用额度已达上限，请额度恢复后再试"],
        "i18n": {"checked": 1, "changed_chunks": 1, "added": {}, "removed": {}},
    }
    evidence.update(extra)
    return evidence


def _payload(**overrides) -> dict:
    payload = {
        "headline": "额度用完时会出现提示",
        "tldr": "这次更新增加了额度提示。",
        "visible_changes": ["额度用完时，输入框上方会出现提示。"],
        "impact": ["使用受限额度的用户会看到提示。"],
        "action": "无需操作",
        "confidence": "medium",
    }
    payload.update(overrides)
    return payload


def _event(evidence: dict, analysis: dict) -> dict:
    return {
        "source": "chat",
        "kind": "page_change",
        "level": 2,
        "title": "旧标题",
        "payload": {"frontend": evidence, "analysis": analysis},
    }


class AiPublicTextTests(unittest.TestCase):
    def test_normalize_rejects_hedge_in_each_public_field(self) -> None:
        cases = (
            {"headline": "具体可见效果尚待核对"},
            {"tldr": "具体位置无法确认"},
            {"visible_changes": ["尚待核对：登录页有调整"]},
            {"impact": ["具体影响无法确认"]},
            {"visible_changes": ["待核实"]},
            {"tldr": "无法判断这次改动"},
            {"headline": "无法定位界面位置"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.assertIsNone(
                    ai._normalize_analysis(_payload(**overrides), {"title": "旧标题"}, _evidence())
                )

    def test_normalize_does_not_flag_english_confirm_password(self) -> None:
        parsed = _payload(
            headline="Password confirmation updated",
            tldr="The dialog now asks you to confirm password before continuing.",
            visible_changes=["Please confirm password before continuing."],
            impact=["Users changing passwords see the new prompt."],
        )
        analysis = ai._normalize_analysis(parsed, {"title": "旧标题"}, _evidence())
        self.assertIsNotNone(analysis)

    def test_fallback_never_contains_hedge_phrase(self) -> None:
        cases = (
            {"totals": {"manifest": 1}, "chunk_changes": {"changed": 1, "changed_checked": 1}},
            {"totals": {"manifest": 1}, "api_removed": ["/api/v0/old"]},
            {"totals": {"manifest": 1}, "css_rule_changes": {"added": [".modal{x:1}"]}},
            {"totals": {"manifest": 1}, "changed_code_snippets": [{"file": "main.js", "text": "x"}]},
            {"totals": {"manifest": 1}, "cjk_added": ["新的提示"]},
        )
        for evidence in cases:
            with self.subTest(evidence=evidence):
                fallback = ai.fallback_analysis({"title": "规则标题"}, evidence, "llm down")
                text = " ".join(
                    [fallback["headline"], fallback["tldr"]]
                    + list(fallback["visible_changes"])
                    + list(fallback["impact"])
                    + [fallback["action"]]
                )
                self.assertIsNone(ai._HEDGE_RE.search(text), text)
                for old in ("具体位置无法确认", "具体效果无法确认", "具体影响无法确认"):
                    self.assertNotIn(old, text)

    def test_quality_marks_hedged_analysis_as_contradiction(self) -> None:
        evidence = _evidence(cjk_added=["登录页新增了提示"])
        event = _event(
            evidence,
            {
                "headline": "登录页有调整",
                "tldr": "具体可见效果尚待核对",
                "visible_changes": ["登录页有调整"],
                "impact": [],
                "action": "无需操作",
            },
        )
        result = quality.assess_event(event)
        self.assertEqual(result["status"], "contradiction")

    def test_quality_marks_legacy_hedge_with_code_evidence_as_contradiction(self) -> None:
        """有确定变化（代码片段）时，旧兜底句「具体位置无法确认」不能再算合格。"""
        evidence = _evidence(
            cjk_added=[],
            i18n={"checked": 1, "changed_chunks": 1, "added": {}, "removed": {}},
            changed_code_snippets=[{"file": "main.js", "text": "let a=1;"}],
        )
        event = _event(
            evidence,
            {
                "headline": "检测到界面交互调整",
                "tldr": "检测到界面交互或布局有调整，具体位置无法确认。",
                "visible_changes": ["检测到界面交互或布局有调整，具体位置无法确认。"],
                "impact": [],
                "action": "如需确认，请打开原始页面。",
            },
        )
        result = quality.assess_event(event)
        self.assertEqual(result["status"], "contradiction")

    def test_quality_does_not_treat_english_confirm_password_as_hedge(self) -> None:
        evidence = _evidence(cjk_added=["登录页新增了提示"])
        event = _event(
            evidence,
            {
                "headline": "Password prompt updated",
                "tldr": "Please confirm password before continuing.",
                "visible_changes": ["Please confirm password before continuing."],
                "impact": [],
                "action": "无需操作",
            },
        )
        result = quality.assess_event(event)
        self.assertNotEqual(result["status"], "contradiction")

    def test_analyze_event_retries_after_hedged_output(self) -> None:
        """模型第一次输出带模糊词时必须被拒绝，并用下一次输出重试成功。"""
        calls: list[str] = []
        responses = [
            json.dumps(
                {
                    "headline": "界面有调整",
                    "tldr": "具体可见效果尚待核对",
                    "visible_changes": ["登录页有调整"],
                    "impact": ["用户会看到变化"],
                    "action": "无需操作",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "headline": "登录页新增提示",
                    "tldr": "登录页新增了一条额度提示。",
                    "visible_changes": ["登录页新增了一条额度提示。"],
                    "impact": ["使用受限额度的用户会看到提示。"],
                    "action": "无需操作",
                },
                ensure_ascii=False,
            ),
        ]

        def fake_call(model, prompt, timeout=None):
            calls.append(prompt)
            return responses.pop(0), model

        with mock.patch.object(ai, "_call_model", side_effect=fake_call):
            analysis = ai.analyze_event({"title": "旧标题"}, _evidence())
        self.assertIsNotNone(analysis)
        self.assertEqual(len(calls), 2)

    def test_prompt_and_strict_prompt_do_not_ask_for_hedging(self) -> None:
        self.assertNotIn("具体位置无法确认", ai.SYSTEM_PROMPT)
        strict = ai._strict_prompt(["接口 /api/v0/x"])
        self.assertNotIn("无法确认就写", strict)
        self.assertIn("evidence_gaps", strict)


if __name__ == "__main__":
    unittest.main()
