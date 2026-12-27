# -*- coding: utf-8 -*-
"""judge_answers.direct_answer 自测：直接事件不调模型、文案必须能过 validate。

用户 2026-12-10 拍板：GitHub Release / npm / 提交 / 桌面端 / 模型目录 / 价格页版本 /
余额 / App 版本这些机械变化不交给模型解释，由代码直接生成可发布文案。
"""

from __future__ import annotations

import copy
import unittest
from unittest import mock

from pipeline import judge, judge_answers, judge_policy, levels, validate


def outcome_for(task_id: str, signals: list[dict]) -> dict:
    return {"task_id": task_id, "source": task_id.split(".")[0], "complete": True,
            "signals": signals}


def build(task_id: str, level: int, signals: list[dict]) -> tuple[dict, dict]:
    decision = {"level": level, "reasons": ["测试"], "by_level": {level: 1}}
    return judge.build_package(outcome_for(task_id, signals), decision), decision


def direct(task_id: str, rule_level: int, signals: list[dict]) -> tuple[dict, dict]:
    """直接事件的一对产物：证据包（查原文用）与文案。"""
    package, _ = build(task_id, rule_level, signals)
    return package, judge_answers.direct_answer(package, rule_level)


FINGERPRINT = [{"kind": "fingerprint_change",
                "detail": "deepseek-chat 指纹 fp_a18b → fp_v41f",
                "before": "fp_a18b", "after": "fp_v41f"}]

TASK_CASES = (
    ("harness.release", 3,
     [{"kind": "release", "tag": "v1.2.3", "detail": "新版本 v1.2.3",
       "release_note": {"blocks": [{"type": "heading", "text": "新功能"},
                                   {"type": "bullet", "text": "支持新工具"}]}}],
     levels.LEVEL_IMPORTANT),
    ("harness.npm", 3,
     [{"kind": "release", "detail": "npm latest → 1.2.3", "version": "1.2.3"}],
     levels.LEVEL_IMPORTANT),
    ("harness.commits", 1,
     [{"kind": "commits", "sha": "abc123", "previous_sha": "def456",
       "detail": "DSH 仓库有新的提交"}], levels.LEVEL_MINOR),
    ("harness.desktop", 2,
     [{"kind": "desktop_release", "detail": "stable 版本 1.2.3 → 1.2.4",
       "download_url": "https://example.test/dsh-1.2.4.exe",
       "platform": "windows", "version": "1.2.4"}], levels.LEVEL_NOTABLE),
    ("fingerprint.catalog", 3,
     [{"kind": "catalog_change",
       "detail": "模型目录变化：新增 ['deepseek-v4']，下线 []"}], levels.LEVEL_IMPORTANT),
    ("fingerprint.balance", 0,
     [{"kind": "balance_change", "detail": "API 余额采样：100.00 CNY"}], levels.LEVEL_NOISE),
    ("app.versions", 1,
     [{"kind": "app_version", "detail": "ios app-store → 1.2.3",
       "platform": "ios", "version": "1.2.3"}], levels.LEVEL_MINOR),
)


class DirectAnswerTests(unittest.TestCase):
    def test_all_direct_tasks_pass_validate(self):
        for task_id, rule_level, signals, expected_level in TASK_CASES:
            with self.subTest(task_id=task_id):
                package, answer = direct(task_id, rule_level, signals)
                self.assertEqual(judge_policy.classify(package), judge_policy.DIRECT)
                self.assertEqual(answer["level"], expected_level)
                self.assertEqual(validate.validate(answer), [])

    def test_answer_fields_are_complete(self):
        for task_id, rule_level, signals, _expected in TASK_CASES:
            with self.subTest(task_id=task_id):
                _package, answer = direct(task_id, rule_level, signals)
                for field in judge.ANSWER_FIELDS:
                    self.assertIn(field, answer)
                self.assertEqual(len(answer["summary_points"]), len(answer["impacts"]))
                self.assertTrue(answer["evidence"])

    def test_evidence_quotes_are_verbatim(self):
        for task_id, rule_level, signals, _expected in TASK_CASES:
            with self.subTest(task_id=task_id):
                package, answer = direct(task_id, rule_level, signals)
                for item in answer["evidence"]:
                    source = package["texts"][item["locator"]]
                    self.assertIn(item["quote"], source)

    def test_deterministic(self):
        package, first = direct("harness.release", 3, TASK_CASES[0][2])
        self.assertEqual(judge_answers.direct_answer(package, 3), first)

    def test_package_not_mutated(self):
        package, _ = build("harness.release", 3, TASK_CASES[0][2])
        before = copy.deepcopy(package)
        judge_answers.direct_answer(package, 3)
        self.assertEqual(package, before)

    def test_many_signals_are_capped_at_eight_points(self):
        signals = [{"kind": "release", "tag": "v1.2." + str(index),
                    "detail": "新版本 v1.2." + str(index)} for index in range(9)]
        _package, answer = direct("harness.release", 3, signals)
        self.assertEqual(len(answer["summary_points"]), 8)
        self.assertEqual(len(answer["analysis"]["sections"]), 8)
        self.assertEqual(len(answer["impacts"]), 8)
        self.assertEqual(validate.validate(answer), [])
        self.assertIn("另有 2 项", answer["summary_points"][-1])

    def test_signal_without_detail_falls_back_to_registered_text(self):
        _package, answer = direct("app.versions", 1,
                                  [{"kind": "app_version", "platform": "android",
                                    "version": "2.0.0"}])
        self.assertEqual(validate.validate(answer), [])
        self.assertIn("2.0.0", answer["summary_points"][0])

    def test_no_signal_uses_first_citable_text(self):
        package = {"task_id": "fingerprint.balance", "source": "fingerprint", "signals": [],
                   "texts": {"notes": "本轮余额采样完成"}, "rule": {"level": 0}}
        self.assertEqual(validate.validate(judge_answers.direct_answer(package, 0)), [])

    def test_no_citable_text_raises(self):
        package = {"task_id": "fingerprint.balance", "signals": [], "texts": {}}
        with self.assertRaises(ValueError):
            judge_answers.direct_answer(package, 0)

    def test_rule_level_floor_is_respected(self):
        # 调用方传 0 级（现在判读前不再有初判），也不能把发版写成噪音。
        package, _ = build("harness.release", 3, TASK_CASES[0][2])
        answer = judge_answers.direct_answer(package, 0)
        self.assertEqual(answer["level"], levels.LEVEL_IMPORTANT)
        self.assertEqual(validate.validate(answer), [])

    def test_fingerprint_package_direct_answer_also_valid(self):
        _package, answer = direct("fingerprint.fp", 3, FINGERPRINT)
        self.assertEqual(validate.validate(answer), [])


PAGE = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"


def ai_answer(page: str) -> dict:
    """一份能过 validate 的 AI 答案（deep / light / unknown 路由测试用）。"""
    conclusion = (
        "这是一次价格变化：价格页的输入价格上调，属于计费口径变化，不涉及模型能力调整。"
        "变化面限于输入价格这一项，输出价格、缓存价格与免费额度本轮都没有变化。"
        "本轮没有新增或下线接口，也没有新的硬性限制，现有调用方式不受影响。"
    )
    locator = "signal:0 page:" + page
    return {
        "level": 3,
        "title": "价格页输入价格从每百万 1 元上调到 2 元",
        "summary_points": ["输入价格从每百万 1 元上调到 2 元"],
        "conclusion": conclusion,
        "analysis": {"sections": [{"title": "价格页", "text": "价格页正文出现新的价格。"}]},
        "impacts": ["调用方按新价格核对预算"],
        "evidence": [{"claim": "输入价格上调", "quote": "输入价格 2 元/百万 tokens",
                      "locator": locator}],
        "no_change_check": {"answer": "本轮有变化。", "basis": [locator]},
        "major_topic": {"hit": True, "kind": "价格", "why": "涉及计费价格"},
    }


def page_outcome(task_id: str) -> dict:
    return outcome_for(task_id, [{"kind": "page_text", "page": PAGE,
                                  "before": "输入价格 1 元/百万 tokens",
                                  "after": "输入价格 2 元/百万 tokens",
                                  "detail": "价格变化"}])


class FinalizeRoutingTests(unittest.TestCase):
    def _finalize(self, outcome: dict, level: int = 3) -> dict:
        """跑一遍终审并断言出了答案；level 只是旧的规则初判，代码已不看它判级。"""
        loader = mock.Mock()
        answer = judge.finalize(None, outcome, {"level": level, "reasons": [], "by_level": {level: 1}},
                                load_material=loader)
        loader.assert_not_called()
        self.assertIsNotNone(answer)
        return answer

    def test_direct_event_skips_ai(self):
        answer = self._finalize(outcome_for("harness.release",
                                            [{"kind": "release", "tag": "v1.2.3",
                                              "detail": "新版本 v1.2.3"}]))
        self.assertEqual(answer["level"], 3)

    def test_all_direct_tasks_skip_ai(self):
        for task_id, rule_level, signals, _expected in TASK_CASES:
            with self.subTest(task_id=task_id):
                self._finalize(outcome_for(task_id, signals), rule_level)

    def test_model_routes_load_originals_once(self) -> None:
        pairs = [("a", "a", b"1", b"2")]
        for task in ("platform.page", "docs.pages", "mystery.page", "harness.release"):
            loader = mock.Mock(return_value=(pairs, ["事实"]))
            # harness.release 的直出校验失败也必须按完整模型路径读取原件。
            with self.subTest(task=task), mock.patch.object(judge, "_agent_env_ok", return_value=True), \
                    mock.patch.object(judge, "_direct_answer_and_validate", return_value=None), \
                    mock.patch.object(judge, "_judge_with_agent", return_value=ai_answer(PAGE)) as agent:
                answer = judge.finalize(None, page_outcome(task), {"level": 3}, load_material=loader)
                self.assertIsNotNone(answer)
                loader.assert_called_once_with()
                agent.assert_called_once()
                self.assertEqual(agent.call_args.args[1], pairs)
                self.assertEqual(agent.call_args.kwargs["hints"], ["事实"])

    def test_fingerprint_branch_still_deterministic(self):
        answer = self._finalize(outcome_for("fingerprint.fp", FINGERPRINT))
        self.assertEqual(answer["level"], 3)


if __name__ == "__main__":
    unittest.main()
