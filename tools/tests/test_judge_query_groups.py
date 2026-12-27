"""tools/judge_query.py 的 groups 命令真实命令行集成测试。"""

from __future__ import annotations

import unittest

from tools.tests.test_judge_query import JudgeQueryTestBase, write


class GroupsCliTests(JudgeQueryTestBase):
    def write_rows(self, *pairs):
        self.write_pairs(*[(name, "\n".join(old), "\n".join(new)) for name, old, new in pairs])

    def run_groups(self, *argv: str) -> str:
        return self.run_q_cli(["groups", *argv])

    def test_multi_file_multi_hunk_exception_pure_add_delete_and_counts(self) -> None:
        a_old = [f"a-{index:02d}" for index in range(1, 31)]
        a_old[1] = "old token"
        a_old[11] = "old token"
        a_old[23] = "rare old"
        a_new = list(a_old)
        a_new[1] = "new token"
        a_new[11] = "new token"
        a_new[23] = "rare new"
        self.write_rows(
            ("a.txt", a_old, a_new),
            ("b.txt",
             ["b-1", "b-3", "b-4", "b-5"],
             ["b-1", "added line", "b-3", "b-4", "b-5"]),
            ("c.txt",
             ["c-1", "removed line", "c-3", "c-4"],
             ["c-1", "c-3", "c-4"]),
            ("d.txt",
             ["d-1", "old token", "d-3", "d-4"],
             ["d-1", "new token", "d-3", "d-4"]),
        )

        out = self.run_groups()

        self.assertIn("原始变更片段总数：6；组数：4", out)
        self.assertIn("组 1 · 出现 3 次 · 对应 H#：H1、H2、H6", out)
        self.assertIn("组 2 · 出现 1 次 · 对应 H#：H3", out)
        self.assertIn("组 3 · 出现 1 次 · 对应 H#：H4", out)
        self.assertIn("组 4 · 出现 1 次 · 对应 H#：H5", out)
        self.assertIn("H1 · 旧 old/a.txt:2 | 新 new/a.txt:2", out)
        self.assertIn("H2 · 旧 old/a.txt:12 | 新 new/a.txt:12", out)
        self.assertIn("H3 · 旧 old/a.txt:24 | 新 new/a.txt:24", out)
        self.assertIn("H4 · 旧 无（纯新增） | 新 new/b.txt:2", out)
        self.assertIn("H5 · 旧 old/c.txt:2 | 新 无（纯删除）", out)
        self.assertIn("H6 · 旧 old/d.txt:2 | 新 new/d.txt:2", out)

        out_lines = out.splitlines()
        self.assertEqual(out_lines.count("    -old token"), 1)
        self.assertEqual(out_lines.count("    +new token"), 1)
        self.assertEqual(out_lines.count("    -rare old"), 1)
        self.assertEqual(out_lines.count("    +added line"), 1)
        self.assertEqual(out_lines.count("    -removed line"), 1)
        self.assertIn("不判级", out)
        self.assertIn("不推断语义", out)

        filtered = self.run_groups("--file", "a.txt")
        self.assertIn("原始变更片段总数：3；组数：2", filtered)
        self.assertIn("组 1 · 出现 2 次 · 对应 H#：H1、H2", filtered)
        self.assertIn("组 2 · 出现 1 次 · 对应 H#：H3", filtered)
        self.assertNotIn("new/b.txt", filtered)

        ranged = self.run_groups("H1-H2")
        self.assertIn("原始变更片段总数：2；组数：1", ranged)
        self.assertIn("组 1 · 出现 2 次 · 对应 H#：H1、H2", ranged)
        self.assertNotIn("H3 ·", ranged)

    def test_context_line_splits_runs_without_changing_grouping_or_line_numbers(self) -> None:
        self.write_rows((
            "x.txt",
            ["head", "same old", "middle", "same old", "tail"],
            ["head", "same new", "middle", "same new", "tail"],
        ))

        out = self.run_groups()

        self.assertIn("原始变更片段总数：2；组数：1", out)
        self.assertIn("组 1 · 出现 2 次 · 对应 H#：H1", out)
        self.assertIn("H1 · 旧 old/x.txt:2 | 新 new/x.txt:2", out)
        self.assertIn("H1 · 旧 old/x.txt:4 | 新 new/x.txt:4", out)
        self.assertEqual(out.splitlines().count("    -same old"), 1)
        self.assertEqual(out.splitlines().count("    +same new"), 1)

    def test_long_lines_are_previewed_with_traceable_quote_locations_and_max_lines(self) -> None:
        old_lines = [f"row-{index}" for index in range(1, 10)]
        new_lines = list(old_lines)
        old_lines[6] = "x" * 1000 + "OLD"
        new_lines[6] = "x" * 1000 + "NEW"
        self.write_rows(("long.js", old_lines, new_lines))

        out = self.run_groups()

        self.assertIn("原始变更片段总数：1；组数：1", out)
        self.assertIn("H1 · 旧 old/long.js:7 | 新 new/long.js:7", out)
        self.assertIn("本行共 1003 字符，仅显示第 1-240", out)
        self.assertIn("python3 tools/q.py quote old/long.js:7", out)
        self.assertIn("python3 tools/q.py quote new/long.js:7", out)
        self.assertIn("x" * 240, out)
        self.assertNotIn("x" * 241, out)

        quoted = self.run_q_process(["quote", "old/long.js:7", "--chars", "1001-1003"])
        self.assertEqual(quoted.returncode, 0, quoted.stderr)
        self.assertIn("OLD", quoted.stdout)

        limited = self.run_groups("--max-lines", "3")
        self.assertIn("已按 --max-lines 3", limited)
        self.assertIn("原输出共", limited)
        self.assertIn("（要看全部：去掉 --max-lines）", limited)
        self.assertNotIn("取全文：", limited)

        help_result = self.run_q_process(["groups", "--help"])
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--max-lines", help_result.stdout)

    def test_page_option_uses_real_pagination_hints(self) -> None:
        parts = ["--- old/many.txt", "+++ new/many.txt"]
        for index in range(1, 101):
            parts.extend([
                f"@@ -{index} +{index} @@",
                "-" + "a" * 220 + f"{index:03d}",
                "+" + "b" * 220 + f"{index:03d}",
            ])
        write(self.root / "full.diff", "\n".join(parts) + "\n")

        first = self.run_groups("--page", "1")
        self.assertTrue(first.startswith("【第 1/"), first[:120])
        self.assertIn("看下一页：python3 tools/q.py groups --page 2", first)

        second = self.run_groups("--page", "2")
        self.assertIn("—— 第 2/", second)
        self.assertIn("看上一页：python3 tools/q.py groups --page 1", second)
        self.assertIn("H100", second)


if __name__ == "__main__":
    unittest.main()
