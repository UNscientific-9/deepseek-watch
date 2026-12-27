"""tools/judge_query.py 的 window --counts 真实命令行集成测试。"""

from __future__ import annotations

import unittest

from tools.tests.test_judge_query import JudgeQueryTestBase, write


class WindowCountsCliTests(JudgeQueryTestBase):
    def run_window(self, *argv: str) -> str:
        return self.run_q_cli(["window", *argv])

    def test_counts_per_word_regex_full_match_diffs_and_first_locations(self) -> None:
        self.write_pairs(("a.js",
                          "prefix color=red color=blue\n"
                          "color=red\n"
                          "only color=old\n"
                          "size=small size=large\n",
                          "prefix color=red color=green\n"
                          "color=red color=green\n"
                          "only color=new\n"
                          "size=small\n"))

        out = self.run_window("--regex", "color=([a-z]+)", "size=([a-z]+)", "--counts")

        self.assertIn("正则按完整匹配", out)
        self.assertIn("差值 = 新 - 旧", out)
        self.assertIn("--skip / --limit 按每个检索词两侧合并后的不同匹配值取", out)
        self.assertIn("=== 检索词 'color=([a-z]+)' · 不同匹配值 5 个 · "
                      "旧共 4 次 / 新共 5 次 ===", out)
        self.assertIn(
            '  [仅新] "color=green" | 旧 0 | 新 2 | 差 +2 | '
            "旧首样 无 | 新首样 new/a.js:1 第 18 列", out)
        self.assertIn(
            '  [仅旧] "color=blue" | 旧 1 | 新 0 | 差 -1 | '
            "旧首样 old/a.js:1 第 18 列 | 新首样 无", out)
        self.assertIn(
            '  [仅新] "color=new" | 旧 0 | 新 1 | 差 +1 | '
            "旧首样 无 | 新首样 new/a.js:3 第 6 列", out)
        self.assertIn(
            '  [仅旧] "color=old" | 旧 1 | 新 0 | 差 -1 | '
            "旧首样 old/a.js:3 第 6 列 | 新首样 无", out)
        self.assertIn(
            '  [相同] "color=red" | 旧 2 | 新 2 | 差 0 | '
            "旧首样 old/a.js:1 第 8 列 | 新首样 new/a.js:1 第 8 列", out)
        self.assertIn("=== 检索词 'size=([a-z]+)' · 不同匹配值 2 个 · "
                      "旧共 2 次 / 新共 1 次 ===", out)
        self.assertIn(
            '  [仅旧] "size=large" | 旧 1 | 新 0 | 差 -1 | '
            "旧首样 old/a.js:4 第 12 列 | 新首样 无", out)
        self.assertIn(
            '  [相同] "size=small" | 旧 1 | 新 1 | 差 0 | '
            "旧首样 old/a.js:4 第 1 列 | 新首样 new/a.js:4 第 1 列", out)
        self.assertLess(out.index('"color=green"'), out.index('"color=red"'))
        self.assertNotIn("prefix", out)
        self.assertNotIn("quote ", out)
        self.assertNotIn("#1 ", out)

    def test_counts_skip_limit_page_values_changes_first_and_keep_single_side_items(self) -> None:
        self.write_pairs(("x.txt",
                          "k=steady1 k=steady2 k=steady3 k=steady4 k=steady5 "
                          "k=decrease k=oldonly\n",
                          "k=steady1 k=steady2 k=steady3 k=steady4 k=steady5 "
                          "k=increase k=increase k=newonly\n"))

        out = self.run_window("--regex", "k=([a-z0-9]+)", "--counts", "--limit", "4")

        for value in ('"k=increase"', '"k=decrease"', '"k=newonly"', '"k=oldonly"'):
            self.assertIn(value, out)
        self.assertNotIn('"k=steady1"', out)
        self.assertIn("续看：本词后续匹配值加 --skip 4 --limit 4（按值取）", out)

        paged = self.run_window(
            "--regex", "k=([a-z0-9]+)", "--counts", "--skip", "2", "--limit", "2")
        self.assertIn('"k=newonly"', paged)
        self.assertIn('"k=oldonly"', paged)
        self.assertNotIn('"k=increase"', paged)
        self.assertNotIn('"k=decrease"', paged)
        self.assertIn("续看：本词后续匹配值加 --skip 4 --limit 2（按值取）", paged)

        zero_width = self.run_window("--regex", "(?=k=)", "--counts")
        self.assertIn("零宽匹配不计入", zero_width)
        self.assertIn("=== 检索词 '(?=k=)' · 不同匹配值 0 个 · "
                      "旧共 0 次 / 新共 0 次 ===", zero_width)
        self.assertIn("（两侧均无命中）", zero_width)

        help_result = self.run_q_process(["window", "--help"])
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--counts", help_result.stdout)
        self.assertIn("--counts 时按不同匹配值", help_result.stdout)

    def test_counts_keeps_file_filter_missing_side_and_unpaired_warning(self) -> None:
        write(self.root / "new" / "a.js", "v=one v=one\n")
        write(self.root / "new" / "b.js", "v=two\n")
        write(self.root / "unpaired.txt", "new/a.js\n")

        out = self.run_window("--regex", "v=([a-z]+)", "--counts", "--file", "a.js")

        self.assertIn("old/ 目录缺失", out)
        self.assertIn("未配对", out)
        self.assertIn("仅查路径含 'a.js' 的文件，未覆盖其他路径。", out)
        self.assertIn("可读文件：old 0 个，new 1 个。", out)
        self.assertIn('"v=one" | 旧 0 | 新 2 | 差 +2 | '
                      "旧首样 无 | 新首样 new/a.js:1 第 1 列", out)
        self.assertNotIn('"v=two"', out)

    def test_diff_counts_only_changes_and_tracks_cancelling_moves(self) -> None:
        self.write_pairs(("a.js", "same\na keyA keyA move\n", "same\na keyA keyB\n"),
                         ("b.js", "same\nb keyB\n", "same\nb keyB move\n"))
        write(self.root / "new/extra.js", "keyA same")
        write(self.root / "unpaired.txt", "new/extra.js\n")
        out = self.run_window("--diff", "--regex", "key[A-Z]", "move", "same")
        self.assertIn("共选 2 块，原始 -2/+2 行", out)
        self.assertIn("未配对", out)
        self.assertIn('"keyA" | 旧 2 | 新 1 | 差 -1', out)
        self.assertIn("旧首样 old/a.js:2 第 3 列", out)
        self.assertIn('"keyB" | 旧 1 | 新 2 | 差 +1', out)
        self.assertIn("H1 0/1、H2 1/1", out)
        self.assertIn('"move" | 旧 1 | 新 1 | 差 0', out)
        self.assertIn("H1 1/0、H2 0/1", out)
        self.assertIn("'same' · 不同匹配值 0 个", out)
        full = self.run_window("--counts", "same")
        self.assertIn("旧共 2 次 / 新共 3 次", full)

    def test_diff_preserves_numbers_when_filtering_and_deduplicating_hunks(self) -> None:
        self.write_pairs(("a.js", "gone", "item1"), ("b.js", "item1", "item2 item2"))
        for options in (["--hunks", "H2,H2"], ["--file", "b.js"]):
            args = ["--diff", "--counts", "--regex", r"item\d", "--limit", "1", *options]
            out = self.run_window(*args)
            self.assertIn("共选 1 块，原始 -1/+1 行", out)
            self.assertIn("H2 0/2", out)
            self.assertIn("旧共 1 次 / 新共 2 次", out)
            self.assertIn("--skip 1", out)
            self.assertIn("H2 1/0", self.run_window(*args, "--skip", "1"))
        for args in (["--hunks", "H1"], ["--diff", "--hunks", "H5"], ["--diff", "--ctx", "0"],
                     ["--diff", "--proof"], ["--diff", "--new"], ["--diff", "--around", "1"]):
            self.assertNotEqual(self.run_q_process(["window", "item", *args]).returncode, 0)

    def test_by_hunk_groups_only_equal_frequency_changes_and_preserves_every_block(self):
        self.write_pairs(("a.js", "x x", "y"),
                         ("b.js", "stable x x", "stable y"),
                         ("c.js", "x", "y"),
                         ("d.js", "xy", "yx"),
                         ("e.js", "other", "still"))
        args = ["--by-hunk", "--regex", "[xy]", "--limit", "1"]
        out = self.run_window(*args)
        self.assertIn("命中 4 块，频次有变 3 块，共 2 组", out)
        self.assertIn("组 1 · H1,H2", out)
        self.assertIn('"x" 2→0、"y" 0→1', out)
        self.assertIn("命中且频次相同 1 块：H4", out)
        self.assertIn("未命中 1 块：H5", out)
        self.assertIn("--skip 1 --limit 1", out)
        self.assertNotIn("组 2 ·", out)
        later = self.run_window(*args, "--skip", "1")
        self.assertIn("组 2 · H3", later)
        self.assertIn('"x" 1→0、"y" 0→1', later)
        self.assertNotIn("组 1 ·", later)
        chosen = self.run_window("--diff", "--by-hunk", "x", "y", "--hunks", "H3,H4")
        self.assertEqual(chosen.count("组 1 · H3"), 2)
        self.assertNotIn("H1", chosen)

    def test_counts_ignore_case_preserves_exact_matched_text(self) -> None:
        self.write_pairs(("case.txt", "Token token\n", "TOKEN token\n"))

        out = self.run_window("token", "-i", "--counts")

        self.assertIn('[仅旧] "Token" | 旧 1 | 新 0 | 差 -1 | '
                      "旧首样 old/case.txt:1 第 1 列 | 新首样 无", out)
        self.assertIn('[仅新] "TOKEN" | 旧 0 | 新 1 | 差 +1 | '
                      "旧首样 无 | 新首样 new/case.txt:1 第 1 列", out)
        self.assertIn('[相同] "token" | 旧 1 | 新 1 | 差 0 | '
                      "旧首样 old/case.txt:1 第 7 列 | 新首样 new/case.txt:1 第 7 列", out)


if __name__ == "__main__":
    unittest.main()
