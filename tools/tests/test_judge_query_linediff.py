"""tools/judge_query.py 的 linediff（长行词法对比）与 --max-lines 测试。"""

from __future__ import annotations

import unittest

from tools import judge_query as q
from tools.tests.test_judge_query import JudgeQueryTestBase


class LinDiffTests(JudgeQueryTestBase):
    def test_same_name_at_an_unchanged_position_can_break_a_rename_mapping(self) -> None:
        self.write_pairs(("call.js", "call(a,a);", "call(a,b);"))
        out = self.run_q_cli(["linediff", "H1"])
        self.assertIn("逐位一一对应：否", out)
        self.assertNotIn("逐位一一对应：是", out)

    def test_identifier_only_diff_is_unverified_wordform_clue_not_verdict(self) -> None:
        self.write_pairs(("x.js",
                          'const alpha=foo(1,"文字");\n',
                          'const beta=bar(1,"文字");\n'))
        out = self.run_q_cli(["linediff", "old/x.js:1", "new/x.js:1"])
        self.assertIn("标识符 token 差异 2", out)
        self.assertIn("非标识符差异 0", out)
        self.assertIn("未验证作用域", out)
        self.assertIn("不判级", out)
        for verdict in ("无实质变化", "仅改名", "实质变化"):
            self.assertNotIn(verdict, out)

    def test_string_and_number_differences_are_listed_as_non_identifier(self) -> None:
        self.write_pairs(("x.js",
                          'const x=call("alipay_wap",1);\n',
                          'const x=call("wechat_h5",2);\n'))
        out = self.run_q_cli(["linediff", "old/x.js:1", "new/x.js:1"])
        self.assertIn("非标识符差异 2", out)
        self.assertIn("string", out)
        self.assertIn("number", out)
        self.assertNotIn("可能是压缩变量名变动", out)

    def test_token_count_difference_is_not_compared_positionally(self) -> None:
        self.write_pairs(("x.js", "foo(1);\n", "foo(1,2);\n"))
        out = self.run_q_cli(["linediff", "old/x.js:1", "new/x.js:1"])
        self.assertIn("token 数不同", out)
        self.assertNotIn("标识符 token 差异 1", out)

    def test_hunk_mode_and_alias_share_same_entry(self) -> None:
        self.write_pairs(("x.js", "const alpha = foo();\n", "const beta = bar();\n"))
        by_alias = self.run_q_cli(["linecmp", "H1"])
        self.assertIn("=== H1", by_alias)
        self.assertIn("标识符 token 差异", by_alias)

    def test_unpaired_locator_is_rejected(self) -> None:
        result = self.run_q_process(["linediff", "old/x.js:1"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("成对", result.stderr)

    def test_reversed_line_range_is_rejected(self) -> None:
        self.write_pairs(("x.js", "a\na\na\na\na\n", "a\na\na\na\na\n"))
        result = self.run_q_process(
            ["linediff", "old/x.js:5-3", "new/x.js:6-4"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("不合法", result.stderr)

    def test_mixed_non_identifier_difference_does_not_claim_all_identifier(self) -> None:
        self.write_pairs(("x.js", "foo(1);\n", "bar(2);\n"))
        out = self.run_q_cli(["linediff", "old/x.js:1", "new/x.js:1"])
        self.assertIn("非标识符差异 1", out)
        self.assertNotIn("所有不同都是标识符 token", out)


class MaxLinesTests(JudgeQueryTestBase):
    def test_max_lines_is_explicit_and_reports_the_total(self) -> None:
        lines = [f"line {number}" for number in range(1, 21)]
        self.write_pairs(("x.txt", "\n".join(lines) + "\n", "\n".join(lines) + "\n"))
        out = self.run_q_cli(["range", "new/x.txt:1-20", "--max-lines", "3"])
        self.assertIn("已按 --max-lines 3", out)
        self.assertIn("原输出共", out)
        self.assertIn("line 1", out)
        self.assertNotIn("line 20", out)

    def test_default_output_is_unchanged_without_max_lines(self) -> None:
        lines = [f"line {number}" for number in range(1, 21)]
        self.write_pairs(("x.txt", "\n".join(lines) + "\n", "\n".join(lines) + "\n"))
        out = self.run_q_cli(["range", "new/x.txt:1-20"])
        self.assertNotIn("--max-lines", out)
        self.assertIn("line 20", out)

    def test_quote_rejects_max_lines_with_json_or_expect(self) -> None:
        self.write_pairs(("x.js", "a\n", "a\n"))
        for flag in (["--json"], ["--expect", "a"]):
            with self.subTest(flag=flag):
                result = self.run_q_process(
                    ["quote", "new/x.js:1", "--max-lines", "1", *flag])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--max-lines", result.stderr)

    def test_high_frequency_commands_advertise_max_lines(self) -> None:
        for command in ("get", "range", "quote", "find", "trace", "strings"):
            with self.subTest(command=command):
                result = self.run_q_process([command, "--help"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--max-lines", result.stdout)

    def test_get_honours_max_lines(self) -> None:
        lines = [f"line {number}" for number in range(1, 41)]
        self.write_pairs(("x.txt", "\n".join(lines) + "\n",
                          "\n".join(lines[:20] + ["changed"] + lines[21:]) + "\n"))
        out = self.run_q_cli(["get", "H1", "--max-lines", "2"])
        self.assertIn("已按 --max-lines 2", out)



class PageHeaderTests(JudgeQueryTestBase):
    def test_multipage_header_shows_next_hint_before_body(self) -> None:
        old_limit = q.OUTPUT_LIMIT
        q.OUTPUT_LIMIT = 500
        self.addCleanup(setattr, q, "OUTPUT_LIMIT", old_limit)
        lines = [f"line {number} " + "z" * 40 for number in range(1, 31)]
        self.write_pairs(("x.txt", "\n".join(lines) + "\n", "\n".join(lines) + "\n"))
        out = self.run_q(["range", "new/x.txt:1-30"])
        first_lines = out.splitlines()
        self.assertTrue(first_lines[0].startswith("【第 1/"), first_lines[:3])
        self.assertIn("看下一页：", "\n".join(first_lines[:5]))
        self.assertIn("第 1/", out)


if __name__ == "__main__":
    unittest.main()
