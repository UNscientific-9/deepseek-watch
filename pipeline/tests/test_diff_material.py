"""pipeline.diff_material 自测：超长单行必须切开，并写清「这是加工过的视图」。

2026-12-10 实测（20 个历史现场）：「超过 4MB 就不切分」这条老口径让 8.7MB / 11.8MB
的差异组只剩 0.9KB 索引——文件保持一条 670 万字符的单行，diff 只有 1 行可定位，
模型 get 一次就是几百页。这组测试守两件事：

  1. 超上限的正文照样被切分，只是不送 prettier（prettier 才是慢的那部分）；
  2. 「加工过的视图」这句话能被生成出来（原始单行字符数 → 材料行数）。

切分本身必须无损：非空白字符数与原文逐字一致，否则退回原文。
"""

from __future__ import annotations

import unittest
from unittest import mock

from pipeline import diff_material


class QuotedMaterialTests(unittest.TestCase):
    def test_failed_window_can_extend_to_a_valid_closer(self):
        # 上一窗口里排除的转义候选不能令下一窗口略过刚出现的真结束符。
        slash = chr(92)
        value = "'" + slash + "',a," + slash + "',b," + slash + "',c,';{d};"
        expected = "'" + slash + "',\na,\n" + slash + "',\nb,\n" + slash + "',c,';\n{\n  d\n}\n;"
        with mock.patch.object(diff_material, "_MAX_QUOTED_SPAN", 8):
            self.assertEqual(diff_material.split_js(value), expected)

    def test_many_escaped_candidates_do_not_rescan_prior_windows(self):
        class MeasuredText(str):
            calls = 0
            def find(self, *args):
                self.calls += 1
                return super().find(*args)
        text = MeasuredText(("x=" + chr(92) + '"' + "v" + chr(92) + '";') * 500)
        with mock.patch.object(diff_material, "_MAX_QUOTED_SPAN", 128):
            actual = diff_material.split_js(text)
        self.assertEqual("".join(text.split()), "".join(actual.split()))
        self.assertLess(text.calls, 500 * 8)

    def test_closing_delimiter_at_span_limit_is_included(self):
        with mock.patch.object(diff_material, "_MAX_QUOTED_SPAN", 6):
            self.assertEqual(diff_material.split_js("'ab,c';"), "'ab,c';")
            self.assertEqual(diff_material.split_js("'abc,d';"), "'abc,\nd';")
            self.assertEqual(diff_material.split_js("'a,b"), "'a,\nb")

    def test_quote_escape_parity_does_not_move_breakpoints(self):
        one = chr(92)
        odd = "'ab" + one + "',cd';x;"
        even = "'ab" + one * 2 + "',cd;x;"
        self.assertEqual(diff_material.split_js(odd), "'ab" + one + "',cd';\nx;")
        self.assertEqual(diff_material.split_js(even), "'ab" + one * 2 + "',\ncd;\nx;")


class OversizeSplitTests(unittest.TestCase):
    """限额只管「要不要送 prettier」，不能拿来当「要不要切分」的开关。"""

    def test_oversized_text_is_split_not_prettified(self) -> None:
        text = "var a=1;" * 400  # 3200 字符，一整行
        with mock.patch.object(diff_material, "MAX_PRETTIER_CHARS", 100):
            with self.subTest(case="still_split"):
                split, ok = diff_material.split_verified(text)
                self.assertTrue(ok, "超上限的正文被直接放弃了")
                self.assertGreater(len(split.splitlines()), 100)
                self.assertEqual(diff_material._non_space_len(split),
                                 diff_material._non_space_len(text), "切分不允许丢字符")
            with self.subTest(case="prepare_returns_split"):
                with mock.patch.object(diff_material, "_format_many_with_prettier",
                                       return_value=[None]):
                    prepared, how, ok = diff_material._prepare(text)
                self.assertEqual(how, "split")
                self.assertTrue(ok)
                self.assertIn(chr(10), prepared, "超上限也必须切成多行，否则 diff 无法定位")
            with self.subTest(case="needs_format"):
                self.assertFalse(diff_material._needs_format("x" * 200))
                self.assertTrue(diff_material._needs_format("x" * 50))
        with self.subTest(case="five_megabyte"):
            # 真实体量：08 / 09 组的 bundle_facts 就是这种一行几百万字符的文件。
            huge = "var a=1;" * 700_000  # 4,900,000 字符，单行
            huge_split, huge_ok = diff_material.split_verified(huge)
            self.assertTrue(huge_ok, "5MB 单行被放弃了，材料会退化成一条巨型单行")
            self.assertGreater(len(huge_split.splitlines()), 100_000)

    def test_empty_text_is_still_rejected(self) -> None:
        self.assertEqual(diff_material.split_verified(""), ("", False))
        self.assertEqual(diff_material.split_verified("   "), ("", False))

    def test_one_megabyte_bundle_is_not_sent_to_prettier(self) -> None:
        """2026-12-15：1.66MB 单行 JS 在 1.7GB 服务器上让 node 约 250MB 堆 OOM 两次；
        阈值收到 1MB 后这种包直接走内置切分器，不再启动 prettier。"""
        self.assertEqual(diff_material.MAX_PRETTIER_CHARS, 1024 * 1024)
        at_limit = "var a=1;" * 131_072  # 1,048,576 字符
        self.assertTrue(diff_material._needs_format(at_limit))
        bundle = "var a=1;" * 200_000  # 1,600,000 字符，一整行
        self.assertFalse(diff_material._needs_format(bundle))
        self.assertEqual(diff_material._format_many_with_prettier([bundle]), [None])
        prepared, how, ok = diff_material._prepare(bundle)
        self.assertEqual(how, "split")
        self.assertTrue(ok)
        self.assertGreater(len(prepared.splitlines()), 10_000)
        self.assertEqual(diff_material._non_space_len(prepared),
                         diff_material._non_space_len(bundle))


class ViewNoteTests(unittest.TestCase):
    """材料里的行号不是官网原文的行号，这件事必须能写成一句话。"""

    def test_single_line_original_is_described(self) -> None:
        original = "var a=1;" * 20_000  # 160,000 字符，一整行
        prepared = diff_material.split_js(original)
        note = diff_material.view_note(original, prepared, "split")
        self.assertIsNotNone(note)
        self.assertIn("原始为单行", note["note"])
        self.assertIn("非空白字符数一致", note["note"])
        self.assertEqual(note["original_lines"], 1)
        self.assertEqual(note["original_chars"], len(original))
        self.assertEqual(note["engine"], "split")
        self.assertGreater(note["view_lines"], 1)

    def test_prettier_view_is_described_differently(self) -> None:
        original = "x" * 200_000
        prepared = "\n".join(["x"] * 5_000)
        note = diff_material.view_note(original, prepared, "prettier")
        self.assertIsNotNone(note)
        self.assertIn("prettier", note["note"])
        self.assertNotIn("非空白字符数一致", note["note"])

    def test_cases_without_note(self) -> None:
        """多行文件 / 单行小文件 / 原始视图都不需要「加工过的视图」说明。"""
        multi_line = "\n".join(f"line {index}" for index in range(100))
        small = "var a=1;" * 10
        cases = (("multi_line_file", multi_line, multi_line + chr(10), "prettier"),
                 ("small_single_line_file", small, diff_material.split_js(small), "split"),
                 ("raw_engine", "x" * 200_000, "x" * 200_000, "raw"))
        for name, original, prepared, engine in cases:
            with self.subTest(case=name):
                self.assertIsNone(diff_material.view_note(original, prepared, engine))


if __name__ == "__main__":
    unittest.main()
