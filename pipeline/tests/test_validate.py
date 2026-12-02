"""pipeline.validate 自测：十项检查逐条正反覆盖，外加不抛异常的兜底。

测试目标不是复述常量，而是证明「把被保护的行为改坏，这条测试就会红」：
- 每条检查至少一条不合格用例、一条合格用例；
- 不合格用例尽量只触发目标检查，便于审查阶段做 mutation 自检。
"""

from __future__ import annotations

import copy
import time
import unittest

from pipeline import validate

LOCATOR = "page:https://api-docs.deepseek.com/quick_start/pricing 第 12 行"
SOURCE_TEXT = "DeepSeek-V4 价格调整为 2 元/百万 tokens"

# 这里故意写 STEP-01 / 口径里要求的原始词表，而不是 import 模块常量：
# 模块常量被误删一个词时，测试要能红。
REQUIRED_FUZZY_WORDS = (
    "可能",
    "大概",
    "也许",
    "疑似",
    "无法确认",
    "具体位置不明",
    "一定程度上",
    "或许是",
)
REQUIRED_MAJOR_KEYWORDS = (
    "新模型",
    "发布",
    "价格",
    "计费",
    "额度",
    "限流",
    "rate limit",
    "接口",
    "契约",
    "下线",
    "废弃",
    "deprecat",
    "breaking",
)
REQUIRED_NO_CHANGE_PHRASES = (
    "没有变化",
    "无变化",
    "没变化",
    "未发现变化",
    "未检测到变化",
    "没有发现变化",
    "没有任何变化",
    "无明显变化",
    "无显著变化",
    "无实质变化",
)


def base_package() -> dict:
    return {
        "task_id": "docs-pricing",
        "source": "docs",
        "complete": True,
        "signals": [
            {
                "kind": "page_text",
                "page": "https://api-docs.deepseek.com/quick_start/pricing",
                "added_lines": [SOURCE_TEXT],
                "removed_lines": [],
            }
        ],
        "texts": {LOCATOR: SOURCE_TEXT},
        "rule": {"level": 3, "reasons": ["关键页面正文变化"], "by_level": {3: 1}},
        "visible_changes": ["价格从每百万 1 元上调到每百万 2 元"],
        "tech_only": False,
    }


def base_answer() -> dict:
    return {
        "level": 3,
        "summary_points": ["价格从每百万 1 元上调到每百万 2 元"],
        "analysis": {
            "sections": [{"title": "价格调整", "text": "官方文档更新了模型价格。"}]
        },
        "impact": "调用成本上升。",
        "advice": "留意预算变化。",
        "evidence": [
            {
                "claim": "价格调整为 2 元/百万 tokens",
                "quote": SOURCE_TEXT,
                "locator": LOCATOR,
            }
        ],
        "no_change_check": {
            "answer": "本轮确有变化，价格页正文出现新的价格。",
            "basis": ["价格页正文哈希变化", "新增行包含价格"],
        },
        "major_topic": {"hit": True, "kind": "价格", "why": "涉及计费价格"},
    }


class ValidateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.package = base_package()
        self.answer = base_answer()

    def reasons(self, *, answer=None, package=None, rule_level=3) -> list[str]:
        return validate.validate(
            self.answer if answer is None else answer,
            package=self.package if package is None else package,
            rule_level=rule_level,
        )

    def assert_ok(self, *, answer=None, package=None, rule_level=3) -> None:
        reasons = self.reasons(answer=answer, package=package, rule_level=rule_level)
        self.assertEqual(reasons, [])

    def assert_only(self, needle: str, *, answer=None, package=None,
                    rule_level=3) -> None:
        """断言只触发目标检查：mutation 时目标检查被删，这条测试必红。"""
        reasons = self.reasons(answer=answer, package=package, rule_level=rule_level)
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn(needle, reasons[0])

    def set_conclusion(self, answer: dict, field: str, text: str) -> None:
        """把「无可见变化」分别写进每一类会展示给用户的结论字段。"""
        if field == "summary_points":
            answer["summary_points"] = [text]
        elif field == "analysis":
            answer["analysis"] = {"sections": [{"title": "变化", "text": text}]}
        elif field == "no_change_check":
            answer["no_change_check"]["answer"] = text
        else:
            answer[field] = text

    # ---- 基线 ----
    def test_valid_answer_passes(self):
        self.assert_ok()

    # ---- 1. 省流条数 ----
    def test_summary_count_bounds(self):
        for count in (0, 21):
            answer = copy.deepcopy(self.answer)
            answer["summary_points"] = [
                f"第{i}项变化涉及官方文档内容更新" for i in range(count)
            ]
            with self.subTest(count=count):
                self.assert_only("省流条数必须是 1~20 条", answer=answer)

    def test_summary_count_accepts_limits(self):
        for count in (1, 20):
            answer = copy.deepcopy(self.answer)
            answer["summary_points"] = [
                f"第{i}项变化涉及官方文档内容更新" for i in range(count)
            ]
            with self.subTest(count=count):
                self.assert_ok(answer=answer)

    def test_duplicate_summary_points_rejected(self):
        answer = copy.deepcopy(self.answer)
        answer["summary_points"] = [
            "同一个变化点描述内容",
            "  同一个变化点描述内容  ",
        ]
        self.assert_only("省流条目重复", answer=answer)

    def test_summary_points_must_be_list(self):
        answer = copy.deepcopy(self.answer)
        answer["summary_points"] = "价格变化"
        self.assert_only("summary_points 必须是列表", answer=answer)

    def test_non_string_summary_point_rejected(self):
        answer = copy.deepcopy(self.answer)
        answer["summary_points"] = ["价格从每百万 1 元上调到每百万 2 元", 123]
        self.assert_only("第 2 条必须是字符串", answer=answer)

    # ---- 2. 省流字数 ----
    def test_summary_length_bounds(self):
        # 首尾空白不计数：带空白的 9 字 / 31 字仍然越界。
        for name, point in (
            ("too_short", "  " + "短" * 9 + "  "),
            ("too_long", "  " + "长" * 31 + "  "),
        ):
            answer = copy.deepcopy(self.answer)
            answer["summary_points"] = [point]
            with self.subTest(name=name):
                self.assert_only("字数", answer=answer)

    def test_summary_length_accepts_10_and_30_after_strip(self):
        # 带空白的 30 字：按 raw 长度算会越界，按 strip 后算才合格。
        for point in ("十" * 10, "三" * 30, "  " + "三" * 30 + "  "):
            answer = copy.deepcopy(self.answer)
            answer["summary_points"] = [point]
            with self.subTest(point=point):
                self.assert_ok(answer=answer)

    # ---- 3. 空话词 ----
    def test_fuzzy_words_in_summary_impact_advice_rejected(self):
        for word in REQUIRED_FUZZY_WORDS:
            point = f"这次变化{word}需要关注一下"
            answer = copy.deepcopy(self.answer)
            answer["summary_points"] = [point]
            with self.subTest(word=word, field="summary_points"):
                self.assert_only("模糊措辞", answer=answer)

        for field in ("impact", "advice"):
            for word in REQUIRED_FUZZY_WORDS:
                answer = copy.deepcopy(self.answer)
                answer[field] = f"这次变化{word}需要关注一下"
                with self.subTest(word=word, field=field):
                    self.assert_only("模糊措辞", answer=answer)

    def test_fuzzy_words_in_evidence_quote_allowed(self):
        package = copy.deepcopy(self.package)
        quote = "可能这轮没有变化"
        package["texts"] = {LOCATOR: quote}
        answer = copy.deepcopy(self.answer)
        answer["evidence"] = [
            {"claim": "原文含模糊词", "quote": quote, "locator": LOCATOR}
        ]
        self.assert_ok(answer=answer, package=package)

    # ---- 4. 技术量词 ----
    def test_tech_quantifier_without_evidence_support_rejected(self):
        for point in (
            "主包 main.abc123.js 文件改名了",
            "本次共改了 12 个字",
            "整段删除了 30 行",
            "这次是 30 行的改动",
            "升级涉及 3 个字符的调整",
            "构建文件 widget.9f8e7d6c.js 变了",
        ):
            answer = copy.deepcopy(self.answer)
            answer["summary_points"] = [point]
            with self.subTest(point=point):
                self.assert_only("技术量词", answer=answer)

    def test_line_locator_is_not_tech_quantifier(self):
        """「第 12 行」是位置，不是「改了 12 行」这种变化量。"""
        answer = copy.deepcopy(self.answer)
        answer["summary_points"] = ["价格页第 12 行新增免费额度"]
        self.assert_ok(answer=answer)

    def test_short_evidence_claim_does_not_support_tech_quantifier(self):
        """claim 只有「本次」两个字，不能给「改了 12 个字」当证据。"""
        answer = copy.deepcopy(self.answer)
        answer["summary_points"] = ["本次共改了 12 个字"]
        answer["evidence"][0]["claim"] = "本次"
        self.assert_only("技术量词", answer=answer)

    def test_tech_quantifier_with_evidence_support_allowed(self):
        package = copy.deepcopy(self.package)
        package["texts"] = {LOCATOR: "main.abc123.js 文件改名"}
        answer = copy.deepcopy(self.answer)
        answer["summary_points"] = ["主包 main.abc123.js 文件改名了"]
        answer["evidence"] = [
            {
                "claim": "构建产物文件名变化",
                "quote": "main.abc123.js",
                "locator": LOCATOR,
            }
        ]
        self.assert_ok(answer=answer, package=package)

    def test_numeric_user_visible_change_is_not_tech_quantifier(self):
        answer = copy.deepcopy(self.answer)
        answer["summary_points"] = ["上下文长度从 128K 提升到 256K"]
        self.assert_ok(answer=answer)

    def test_very_long_point_does_not_blow_up_tech_scan(self):
        """异常超长省流不能让校验器卡死：旧正则在长字母串上会 O(n²) 回溯。"""
        answer = copy.deepcopy(self.answer)
        answer["summary_points"] = ["a" * 50_000]
        started = time.monotonic()
        reasons = self.reasons(answer=answer)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0, f"校验 5 万字符省流耗时 {elapsed:.1f}s，疑似回溯爆炸")
        self.assertTrue(any("字数" in reason for reason in reasons), reasons)

    # ---- 5. 证据可追溯 ----
    def test_empty_evidence_rejected(self):
        answer = copy.deepcopy(self.answer)
        answer["evidence"] = []
        self.assert_only("证据不能为空", answer=answer)

    def test_evidence_fields_required(self):
        for field in ("claim", "quote", "locator"):
            answer = copy.deepcopy(self.answer)
            answer["evidence"][0][field] = "  "
            with self.subTest(field=field):
                self.assert_only("缺少", answer=answer)

    def test_evidence_locator_must_exist(self):
        answer = copy.deepcopy(self.answer)
        answer["evidence"][0]["locator"] = "page:不存在 第 1 行"
        self.assert_only("locator 不在证据包 texts 中", answer=answer)

    def test_evidence_quote_must_be_verbatim(self):
        answer = copy.deepcopy(self.answer)
        answer["evidence"][0]["quote"] = "价格调整为 3 元"
        self.assert_only("quote 不是 locator 处的逐字原文", answer=answer)

    def test_evidence_quote_outer_whitespace_allowed(self):
        answer = copy.deepcopy(self.answer)
        answer["evidence"][0]["quote"] = "  " + SOURCE_TEXT + "\n"
        self.assert_ok(answer=answer)

    def test_evidence_item_must_be_object(self):
        answer = copy.deepcopy(self.answer)
        answer["evidence"] = ["不是对象"]
        self.assert_only("证据第 1 条必须是对象", answer=answer)

    def test_texts_must_be_dict(self):
        package = copy.deepcopy(self.package)
        package["texts"] = []
        reasons = self.reasons(package=package)
        self.assertTrue(any("texts 必须是" in r for r in reasons), reasons)

    def test_quote_must_exist_at_its_own_locator(self):
        # quote 出现在别的 locator 不算数：必须逐字存在于自己声明的 locator 处。
        package = copy.deepcopy(self.package)
        package["texts"] = {
            "other": SOURCE_TEXT,
            LOCATOR: "价格页这一段没有出现目标句子",
        }
        self.assert_only("quote 不是 locator 处的逐字原文", package=package)

    # ---- 6. 反向一致性 ----
    def test_visible_change_cannot_be_called_no_change_at_level_0(self):
        for field in ("summary_points", "impact", "advice", "analysis", "no_change_check"):
            answer = copy.deepcopy(self.answer)
            answer["level"] = 0
            self.set_conclusion(answer, field, "本轮页面无任何可见变化")
            with self.subTest(field=field):
                self.assert_only("用户可见变化", answer=answer)

    def test_question_style_wording_is_not_a_no_change_claim(self):
        """「有没有变化」是提问不是断言，负向后顾必须放过，否则正常结论被误杀（D0 漏报）。"""
        for wording in ("本轮要确认页面有没有变化",
                        "还得核实是否没有变化",
                        "并不是没有变化，确实改了"):
            answer = copy.deepcopy(self.answer)
            # 必须放在会被反向一致性扫描的结论字段里（level=0 + 有可见变化），
            # 否则负向后顾根本不会被执行，用例就成了假绿。
            answer["level"] = 0
            answer["summary_points"] = [wording]
            with self.subTest(wording=wording):
                self.assert_ok(answer=answer)

    def test_visible_change_hidden_in_section_title_is_still_caught(self):
        """把「无可见变化」写进小节标题一样是结论，不能绕过反向一致性。"""
        answer = copy.deepcopy(self.answer)
        answer["level"] = 0
        answer["analysis"] = {"sections": [{"title": "本轮无任何可见变化", "text": "详见原文。"}]}
        self.assert_only("用户可见变化", answer=answer)

    def test_visible_change_with_no_change_claim_at_nonzero_level_allowed(self):
        answer = copy.deepcopy(self.answer)
        answer["level"] = 1
        answer["summary_points"] = ["本轮页面确实无可见变化"]
        self.assert_ok(answer=answer)

    def test_no_visible_change_allowed_when_package_has_no_visible_changes(self):
        package = copy.deepcopy(self.package)
        package["visible_changes"] = []
        answer = copy.deepcopy(self.answer)
        answer["level"] = 0
        answer["summary_points"] = ["本轮页面确实无可见变化"]
        self.assert_ok(answer=answer, package=package)

    # ---- 7. 技术变化无感知 ----
    def test_tech_only_no_visible_change_requires_level_0(self):
        for field in ("summary_points", "impact", "advice", "analysis", "no_change_check"):
            package = copy.deepcopy(self.package)
            package["tech_only"] = True
            package["visible_changes"] = []
            answer = copy.deepcopy(self.answer)
            answer["level"] = 1
            self.set_conclusion(answer, field, "本轮页面无任何可见变化")
            with self.subTest(field=field):
                self.assert_only("级别必须是 0", answer=answer, package=package)

    def test_tech_only_no_visible_change_at_level_0_allowed(self):
        for field in ("summary_points", "impact", "advice", "analysis", "no_change_check"):
            package = copy.deepcopy(self.package)
            package["tech_only"] = True
            package["visible_changes"] = []
            answer = copy.deepcopy(self.answer)
            answer["level"] = 0
            self.set_conclusion(answer, field, "本轮页面无任何可见变化")
            with self.subTest(field=field):
                self.assert_ok(answer=answer, package=package)

    def test_tech_only_without_no_change_claim_can_be_nonzero(self):
        package = copy.deepcopy(self.package)
        package["tech_only"] = True
        package["visible_changes"] = []
        answer = copy.deepcopy(self.answer)
        answer["level"] = 1
        self.assert_ok(answer=answer, package=package)

    # ---- 8. 级别 ----
    def test_level_must_be_integer_0_to_3(self):
        for bad in (-1, 4, "2", 2.5, None):
            answer = copy.deepcopy(self.answer)
            answer["level"] = bad
            with self.subTest(level=bad):
                self.assert_only("level 必须是 0~3 的整数", answer=answer)

    # ---- 9. D42 重大主题 ----
    def test_major_topic_must_be_hit_when_signals_mention_it(self):
        package = copy.deepcopy(self.package)
        package["signals"] = [{"kind": "page_text", "detail": "新增模型 deepseek-v5 发布"}]
        answer = copy.deepcopy(self.answer)
        answer["major_topic"] = {"hit": False, "kind": "", "why": ""}
        self.assert_only(
            "major_topic.hit 必须为 true", answer=answer, package=package, rule_level=1
        )

    def test_each_major_topic_keyword_triggers_review(self):
        for keyword in REQUIRED_MAJOR_KEYWORDS:
            package = copy.deepcopy(self.package)
            package["signals"] = [
                {"kind": "page_text", "detail": f"页面出现 {keyword} 相关内容"}
            ]
            answer = copy.deepcopy(self.answer)
            answer["major_topic"] = {"hit": False, "kind": "", "why": ""}
            with self.subTest(keyword=keyword):
                self.assert_only(
                    "major_topic.hit 必须为 true",
                    answer=answer,
                    package=package,
                    rule_level=2,
                )

    def test_major_topic_hit_true_allowed(self):
        package = copy.deepcopy(self.package)
        package["signals"] = [{"kind": "page_text", "detail": "价格与计费调整"}]
        answer = copy.deepcopy(self.answer)
        answer["major_topic"] = {"hit": True, "kind": "价格", "why": "涉及计费"}
        self.assert_ok(answer=answer, package=package, rule_level=1)

    def test_major_topic_not_required_when_signals_have_no_keyword(self):
        package = copy.deepcopy(self.package)
        package["signals"] = [{"kind": "page_text", "detail": "页面措辞调整"}]
        answer = copy.deepcopy(self.answer)
        answer["major_topic"] = {"hit": False, "kind": "", "why": ""}
        self.assert_ok(answer=answer, package=package, rule_level=1)

    def test_detail_statistics_do_not_trigger_major_topic(self):
        """detail 里的「下线 0 条」是统计文案；有内容字段时只扫内容字段。"""
        package = copy.deepcopy(self.package)
        package["signals"] = [
            {
                "kind": "banner",
                "added": ["常规公告内容调整"],
                "removed": [],
                "detail": "公告变化：新增 1 条、下线 0 条",
            }
        ]
        answer = copy.deepcopy(self.answer)
        answer["major_topic"] = {"hit": False, "kind": "", "why": ""}
        self.assert_ok(answer=answer, package=package, rule_level=1)

    def test_major_topic_not_required_for_rule_level_3(self):
        package = copy.deepcopy(self.package)
        package["signals"] = [{"kind": "page_text", "detail": "新增模型发布"}]
        answer = copy.deepcopy(self.answer)
        answer["major_topic"] = {"hit": False, "kind": "", "why": ""}
        self.assert_ok(answer=answer, package=package, rule_level=3)

    # ---- 10. D27 反向核对 ----
    def test_no_change_check_answer_required(self):
        answer = copy.deepcopy(self.answer)
        answer["no_change_check"] = {"answer": "   ", "basis": []}
        self.assert_only("no_change_check.answer 不能为空", answer=answer)

    def test_no_change_check_must_be_object(self):
        answer = copy.deepcopy(self.answer)
        answer["no_change_check"] = "没有变化"
        self.assert_only("no_change_check 必须是对象", answer=answer)

    def test_incomplete_cycle_cannot_claim_no_change(self):
        package = copy.deepcopy(self.package)
        package["complete"] = False
        for phrase in REQUIRED_NO_CHANGE_PHRASES:
            answer = copy.deepcopy(self.answer)
            answer["no_change_check"]["answer"] = f"这轮{phrase}。"
            with self.subTest(phrase=phrase):
                self.assert_only("不能回答", answer=answer, package=package)

    def test_incomplete_cycle_cannot_claim_same_as_previous_round(self):
        """不完整轮次说「与上一轮一致」也是断言没变化，必须打回（D24/D27）。"""
        package = copy.deepcopy(self.package)
        package["complete"] = False
        for phrase in ("与上一轮完全一致", "和上一轮一样", "与前一轮相同"):
            answer = copy.deepcopy(self.answer)
            answer["no_change_check"]["answer"] = f"本轮{phrase}。"
            with self.subTest(phrase=phrase):
                self.assert_only("不能回答", answer=answer, package=package)

    def test_incomplete_cycle_allows_non_conclusion_answer(self):
        package = copy.deepcopy(self.package)
        package["complete"] = False
        answer = copy.deepcopy(self.answer)
        answer["no_change_check"]["answer"] = "本轮巡检未完成，不能判断是否有变化。"
        self.assert_ok(answer=answer, package=package)

    def test_complete_cycle_can_say_no_change(self):
        package = copy.deepcopy(self.package)
        package["visible_changes"] = []
        package["complete"] = True
        answer = copy.deepcopy(self.answer)
        answer["level"] = 0
        answer["no_change_check"]["answer"] = "这轮没有变化。"
        self.assert_ok(answer=answer, package=package)

    # ---- 兜底 ----
    def test_validate_never_raises_on_garbage(self):
        cases = (
            (None, None, 0),
            ({}, {}, 0),
            (
                {
                    "summary_points": "x",
                    "evidence": [None, "x"],
                    "analysis": [],
                    "no_change_check": "x",
                },
                {"texts": [], "signals": "x", "visible_changes": "x"},
                1,
            ),
            (
                {"level": [], "major_topic": []},
                {"complete": "false", "tech_only": "true"},
                2,
            ),
        )
        for index, (answer, package, rule_level) in enumerate(cases):
            with self.subTest(case=index):
                reasons = validate.validate(
                    answer, package=package, rule_level=rule_level
                )
                self.assertIsInstance(reasons, list)
                self.assertTrue(reasons)


if __name__ == "__main__":
    unittest.main()
