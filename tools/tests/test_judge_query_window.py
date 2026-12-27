from __future__ import annotations

import json

from tools.tests.test_judge_query import JudgeQueryTestBase, write


class WindowTests(JudgeQueryTestBase):
    def test_multi_file_range_reads_both_sides_in_order_and_rejects_invalid_tail(self):
        self.write_pairs(("a.js", "AA\nBB\nCC", "DD\nEE\nFF"))
        args = ["range", "old/a.js:1-1,3-3", "new/a.js:2-3"]
        out = self.run_q_cli(args)
        self.assertLess(out.index("old/a.js"), out.index("new/a.js"))
        self.assertIn("| CC", out)
        self.assertIn("| FF", out)
        self.assertNotIn("| BB", out)
        proc = self.run_q_process([*args, "new/a.js:10-12"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_replay_side_flags_and_clipped_matches(self):
        self.write_pairs(("main.js", "xxLONGWORDzz", "new LONGWORD!"),
                         ("aux.js", "LONGWORD", "LONGWORD"))
        out = self.run_q_cli(["window", "LONGWORD", "--file", "main", "--old",
                              "--regex", "--before", "2", "--after", "2", "--max-chars", "4"])
        self.assertIn("仅查 old/", out)
        self.assertIn("命中本身未显示完整", out)
        self.assertIn('"LONG"', out)
        self.assertNotIn("new/main.js:", out)
        new = self.run_q_cli(["window", "LONGWORD", "--new", "--max-chars", "10"])
        self.assertNotIn("old/main.js:", new)
        self.assertIn('" LONGWORD!"', new)
        both = self.run_q_cli(["window", "LONGWORD", "--old", "--new"])
        self.assertIn("new/main.js:", both)
        self.assertIn("old/main.js:", both)
        for options in (["--old", "--counts"], ["--max-chars", "0"]):
            self.assertNotEqual(self.run_q_process(["window", "LONGWORD", *options]).returncode, 0)

    def test_trace_supports_file_filter_and_warns_about_unsearched_paths(self):
        self.write_pairs(("main.js", "key=1", "key=2"), ("extra.js", "key=3", "key=4"))
        out = self.run_q_cli(["trace", "key", "--file", "main", "--ctx", "2", "--limit", "3"])
        self.assertIn("改名后可能只命中一侧", out)
        self.assertIn("old/main.js", out)
        self.assertIn("new/main.js", out)
        self.assertNotIn("extra.js", out)

    def test_align_preserves_inserted_guard_properties_numbers_and_original_counts(self):
        self.write_pairs(("a.js", 'a.b(1);\nc.d(2);\ne.f("A");\n',
                          'x.b(1);\nif (fail) return;\ny.d(2);\nz.g("B");\n'))
        exact = self.run_q_cli(["align"])
        self.assertIn("原始 -3/+4 行", exact)
        self.assertIn("替换 1 段", exact)
        out = self.run_q_cli(["align", "H1", "--short-names"])
        self.assertIn("原始 -3/+4 行", out)
        self.assertIn("H1 插入 -0/+1 无 → new/a.js:2", out)
        self.assertIn("H1 替换 -1/+1 old/a.js:3", out)
        self.assertIn("对齐键相同 2 段", out)
        self.assertIn("可能掩盖差异", out)
        self.assertIn("H1 对齐键相同 -1/+1 old/a.js:1", out)
        self.assertLess(out.index("H1 插入"), out.index("H1 对齐键相同"))

    def test_align_filters_keep_hunk_ids_and_whole_large_sections(self):
        self.write_pairs(("old.txt", "removed", ""), ("new.txt", "", "added"),
                         ("big.js", "a\n" * 2100, "b\n" * 2100))
        out = self.run_q_cli(["align", "--file", ".txt"])
        self.assertIn("范围：2 块", out)
        self.assertIn("H1 删除", out)
        self.assertIn("H2 插入", out)
        self.assertNotIn("big.js", out)
        out = self.run_q_cli(["align", "H3"])
        self.assertIn("H3 超大段未细分 -2100/+2100 old/big.js:1-2100", out)
        self.assertIn("new/big.js:1-2100", out)
        self.assertNotEqual(self.run_q_process(["align", "H4"]).returncode, 0)

    def test_multiline_windows_keep_all_occurrences_and_exact_columns(self):
        self.write_pairs(("main.js", "old\nfoo\n", "甲\n甲 foo+foo\n乙\nfoo\n"))
        out = self.run_q_cli(["window", "foo", "乙", "--before", "3", "--after", "4"])
        self.assertIn("'foo'：1 次，起点在 1 行", out)
        self.assertIn("'foo'：3 次，起点在 2 行", out)
        self.assertIn("#2 new/main.js:2 第 7 列", out)
        self.assertIn("#3 new/main.js:4 第 1 列", out)
        self.assertIn('foo+foo', out)
        self.assertIn(r'foo\n乙\n', out)
        self.assertIn("quote new/main.js:1-2", out)
        self.assertIn("quote new/main.js:2-4", out)
        self.assertIn("不代表调用次数", out)

    def test_regex_and_per_side_limit_keep_scope_and_counts(self):
        self.write_pairs(("a.js", "K:K:", "k:\nk\n :"),
                         ("a.txt", "k:", "k:"))
        write(self.root / "old/manifest.json", "k:")
        write(self.root / "unpaired.txt", "new/a.js\n")
        out = self.run_q_cli(["window", "--regex", r"k\s*:", "-i", "--file", ".js",
                              "--limit", "1", "--around", "0"])
        self.assertEqual(out.count("2 次，起点在"), 2)
        self.assertEqual(out.count("--skip 1"), 2)
        self.assertIn("未配对", out)
        self.assertNotIn("a.txt:", out)
        self.assertIn("未覆盖其他路径", out)
        out = self.run_q_cli(["window", "--regex", r"k\s*:", "-i", "--skip", "1"])
        self.assertIn("#2 new/a.js:2 第 1 列", out)
        self.assertNotIn("manifest.json", out)
        self.assertNotIn("#1 ", out)

    def test_exact_literal_on_long_line_and_pagination(self):
        self.write_pairs(("a.js", "A+", "x" * 100000 + 'a+"\\'))
        out = self.run_q_cli(["window", "a+", "--around", "2"])
        self.assertIn("'a+'：0 次", out)
        self.assertIn('第 100001 列', out)
        self.assertIn(r'xxa+\"\\', out)
        self.assertLess(len(out), 1000)
        out = self.run_q_cli(["window", "a+", "--before", "100000"])
        self.assertIn("window a+ --before 100000 --page 2", out)
        self.assertIn("只显示前 2 行", self.run_q_cli(["window", "a+", "--max-lines", "2"]))

    def test_bad_options_and_missing_side(self):
        for args in [["--regex", "["], ["a", "--skip", "-1"], ["b", "--limit", "0"]]:
            self.assertNotEqual(self.run_q_process(["window", *args]).returncode, 0)
        write(self.root / "new/a.js", "first\u2028last")
        out = self.run_q_cli(["window", "last"])
        self.assertIn("old/ 目录缺失", out)
        self.assertIn("new/a.js:2 第 1 列", out)

    def test_batch_quotes_original_order_and_single_result_compatibility(self):
        self.write_pairs(("x.js", "旧\n内容", "新\n内容"))
        locators = ["new/x.js:2", "old/x.js:1-2", "new/x.js:1"]
        data = json.loads(self.run_q_cli(["quote", *locators, "--json"]))
        self.assertEqual([row["text"] for row in data], ["内容", "旧\n内容", "新"])
        self.assertEqual(json.loads(self.run_q_cli(["quote", locators[0], "--json"])), data[0])
        out = self.run_q_cli(["quote", *locators, "--chars", "1-1"])
        self.assertIn("old/x.js:2:", out)
        for extra in [["--expect", "新"], ["new/x.js:12"]]:
            proc = self.run_q_process(["quote", *locators, *extra])
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
