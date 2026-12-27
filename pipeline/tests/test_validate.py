"""pipeline.validate 自测：只测「形状」这一件事。

2026-12-10 用户拍板把质量检查（字数 / 条数 / 段数 / 模糊词 / 技术量词 / 级别下限 /
标题正则）全部删掉。理由：它们误杀的代价是「一条真实变化永远不上站」，放过的代价
只是「措辞一般」；而检查器自己出错的频率（规则和提示词不同步、字数卡太死）比模型
写坏答案高得多。质量要求全部写在判读提示词里，由模型自己把握。

这里只保证一件事：publish / notify / 站点按下标取字段时不会崩。
"""

from __future__ import annotations

import unittest

from pipeline import validate


def good_answer() -> dict:
    return {
        "level": 2,
        "title": "价格页输入价格从每百万 1 元上调到 2 元",
        "summary_points": ["输入价格上调到每百万 2 元"],
        "conclusion": "输入价格调整，调用方需要重新核预算。",
        "analysis": {"sections": [{"title": "价格", "text": "已按原文核对。"}]},
        "impacts": ["调用方要重新核预算"],
        "evidence": [{"claim": "价格变了", "quote": "2 元",
                      "locator": "new/pricing.html:12"}],
        "no_change_check": {"answer": "有变化", "basis": ["new/pricing.html:12"]},
        "major_topic": {"hit": True, "kind": "价格", "why": "涉及计费"},
    }


class ShapeTests(unittest.TestCase):
    def test_valid_answers_pass(self) -> None:
        """措辞、字数、条数、级别都不再打分——这些交给提示词和模型。"""
        low_quality = good_answer()
        low_quality["level"] = 0          # 级别下限已删，给 0 也不拦
        low_quality["summary_points"] = ["可能变了一点"]
        low_quality["conclusion"] = "短"
        low_quality["impacts"] = []
        low_quality["evidence"] = []
        cases = (("good_answer", good_answer()), ("no_quality_scoring", low_quality))
        for name, answer in cases:
            with self.subTest(case=name):
                self.assertEqual(validate.validate(answer), [])

    def test_missing_field_is_reported(self) -> None:
        for field in validate.REQUIRED_FIELDS:
            with self.subTest(field=field):
                answer = good_answer()
                answer.pop(field)
                self.assertTrue(validate.validate(answer), field)

    def test_bad_field_values_are_reported(self) -> None:
        """每种坏值单独一行；names_field 表示该字段的报错文案必须点到字段名。"""
        cases = (
            ("level_must_be_int_0_to_3", "level", (None, "2", 4, -1, True, 2.5), True),
            ("title_must_be_non_empty", "title", ("", "   ", None, 3), True),
            ("conclusion_must_be_non_empty", "conclusion", ("", "   ", None, 3), True),
            ("summary_points_must_be_non_empty_list", "summary_points",
             (None, "一条", [], {}, [1], [{"text": "一条"}], ["   "]), False),
            ("sections_must_be_list_with_text", "analysis",
             (None, [], "段落", {"sections": "x"}, {"sections": [{"title": "只有标题"}]}),
             False),
            ("impacts_must_be_list", "impacts", ("一条",), True),
            ("evidence_must_be_list", "evidence", ("一条",), True),
        )
        for name, field, bads, names_field in cases:
            for bad in bads:
                with self.subTest(case=name, bad=bad):
                    answer = good_answer()
                    answer[field] = bad
                    reasons = validate.validate(answer)
                    if names_field:
                        self.assertTrue(any(field in item for item in reasons), reasons)
                    else:
                        self.assertTrue(reasons)

    def test_non_dict_never_raises(self) -> None:
        for bad in (None, [], "x", 3):
            with self.subTest(bad=bad):
                self.assertTrue(validate.validate(bad))


class CountCharsTests(unittest.TestCase):
    def test_count_summary_chars(self) -> None:
        cases = (
            ("chinese_chars_count_one_each", "价格上调", 4),
            ("english_and_numbers_count_as_one_word", "tool_update 上线", 3),
            ("english_and_numbers_count_as_one_word", "24.4 版本", 3),
            ("punctuation_and_spaces_do_not_count", "价格，上调。 ", 4),
        )
        for name, text, expected in cases:
            with self.subTest(case=name, text=text):
                self.assertEqual(validate.count_summary_chars(text), expected)


class SecretLeakTests(unittest.TestCase):
    def test_detects_secret_in_model_text_without_echoing_value(self) -> None:
        answer = good_answer()
        answer["conclusion"] = "配置里出现 sk-" + "a" * 32
        hits = validate.secret_leaks(answer)
        self.assertTrue(any("conclusion" in hit and "API key" in hit for hit in hits), hits)
        self.assertNotIn("a" * 32, " ".join(hits))

    def test_detects_secret_in_quote_and_legacy_fields(self) -> None:
        """R2-1：引文与旧版 impact/advice 也会上站，必须在扫描范围内。"""
        answer = good_answer()
        answer["evidence"][0]["quote"] = "sk-" + "b" * 32
        self.assertTrue(any("evidence[1].quote" in hit for hit in validate.secret_leaks(answer)))
        legacy = good_answer()
        legacy["analysis"]["impact"] = "api_key = \"" + "c" * 24 + "\""
        legacy["analysis"]["advice"] = "Bearer " + "d" * 32
        hits = validate.secret_leaks(legacy)
        self.assertTrue(any("analysis.impact" in hit for hit in hits), hits)
        self.assertTrue(any("analysis.advice" in hit for hit in hits), hits)

    def test_js_property_reference_is_not_a_secret_assignment(self) -> None:
        """R2-2/P1-4：官网压缩 JS 的属性引用（含数字值）不能触发密钥拦截。"""
        texts = (
            "tooltip:o?i.projectsCreateApiKey:i.projectsDshKeyNotAllowed",
            "ApiKey:i.projectsDshKeyNotAllowed",
            "ApiKey:i.projectsDshKeyNotAllowed2",
            "{ApiKey:i.projectsDshKeyNotAllowed2}",
            "apiKey:i.projectsDshKeyNotAllowed2",
            "tooltip:o?i.projectsCreateApiKey:i.projectsDshKeyNotAllowed2",
        )
        for text in texts:
            with self.subTest(text=text):
                answer = good_answer()
                answer["analysis"]["sections"][0]["text"] = text
                answer["evidence"][0]["claim"] = text
                self.assertEqual(validate.secret_leaks(answer), [])

    def test_detects_padded_base64_and_camelcase_assignments(self) -> None:
        """P1-1/PM-3：带 = 填充、驼峰变量名和纯字母赋值仍要命中。"""
        secrets = (
            'api_key = "' + "a" * 32 + '=="',
            "password = '" + "b" * 24 + "=='",
            "secret = " + "c" * 32 + "==",
            'clientSecret = "' + "x9" * 12 + '"',
            "dbPassword: abcdefghijklmnopqrstuvwx",
            "myApiKey=abc123def456ghi789jkl012",
        )
        for text in secrets:
            with self.subTest(text=text[:30]):
                answer = good_answer()
                answer["evidence"][0]["quote"] = text
                hits = validate.secret_leaks(answer)
                self.assertTrue(any("疑似密钥赋值" in hit for hit in hits), (text, hits))

    def test_placeholders_and_routes_are_not_secret_assignments(self) -> None:
        """P1-2：文档占位符、短示例值和前端路由不能当密钥拦截。"""
        benign = (
            'api_key: "your_api_key_here"',
            'secret: "0123456789abcdef"',
            'password: "xxxxxxxxxxxxxxxx"',
            'eh.FORGOT_PASSWORD="/forgot_password",',
            'api_key = "your-api-key-here"',
            'api_key = "https://example.com/api-key-placeholder"',
        )
        for text in benign:
            with self.subTest(text=text):
                answer = good_answer()
                answer["evidence"][0]["quote"] = text
                self.assertEqual(validate.secret_leaks(answer), [])

    def test_clean_answer_has_no_hits(self) -> None:
        self.assertEqual(validate.secret_leaks(good_answer()), [])


if __name__ == "__main__":
    unittest.main()
