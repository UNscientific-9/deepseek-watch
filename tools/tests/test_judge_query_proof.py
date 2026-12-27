"""tools/judge_query.py 的 window --proof / --ctx 真实命令行集成测试。"""

from __future__ import annotations

import json
import re
import unittest

from tools.judge_query import check_quote
from tools.tests.test_judge_query import JudgeQueryTestBase


class WindowProofCliTests(JudgeQueryTestBase):
    def run_window(self, *argv: str) -> str:
        return self.run_q_cli(["window", *argv])

    def proof_rows(self, output: str) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = []
        for raw_line in output.splitlines():
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            row = json.loads(line)
            self.assertIsInstance(row, dict)
            self.assertEqual(set(row), {"locator", "quote"})
            self.assertIsInstance(row["locator"], str)
            self.assertIsInstance(row["quote"], str)
            rows.append(row)
        return rows

    def word_totals(self, output: str, word: str) -> list[int]:
        marker = repr(word)
        totals: list[int] = []
        for line in output.splitlines():
            start = line.find(marker)
            if start < 0:
                continue
            number = re.search(r"\d+", line[start + len(marker):])
            if number is not None:
                totals.append(int(number.group()))
        return totals

    def assert_proof_verbatim(self, row: dict[str, str]) -> None:
        self.assertNotIn("…", row["quote"])
        result = check_quote(
            row["quote"], row["locator"], root=self.root, tolerance=0
        )
        self.assertTrue(result["ok"], result["detail"])
        self.assertEqual(result["offset"], 0)

    @staticmethod
    def char_window(text: str, start: int, stop: int,
                    before: int, after: int) -> str:
        return text[max(0, start - before):min(len(text), stop + after)]

    def test_default_character_window_is_unchanged_and_proof_uses_raw_slice(self):
        line = "L" * 400 + "needle" + "R" * 400
        self.write_pairs(("a.js", line, line))

        plain = self.run_window("needle", "--new", "--limit", "1")
        self.assertEqual(self.proof_rows(plain), [])
        self.assertEqual(self.word_totals(plain, "needle"), [1])
        expected = self.char_window(line, 400, 406, 160, 160)
        self.assertIn(json.dumps(expected, ensure_ascii=False), plain)
        self.assertNotIn(json.dumps(line, ensure_ascii=False), plain)

        proved = self.run_window(
            "needle", "--new", "--limit", "1", "--proof"
        )
        self.assertEqual(self.word_totals(proved, "needle"), [1])
        rows = self.proof_rows(proved)
        self.assertEqual(
            rows, [{"locator": "new/a.js:1", "quote": expected}]
        )
        self.assert_proof_verbatim(rows[0])

    def test_proof_merges_overlapping_windows_for_repeated_words_on_long_line(self):
        line = (
            "x" * 40
            + "alpha"
            + "a" * 18
            + "beta"
            + "b" * 18
            + "alpha"
            + "c" * 18
            + "beta"
            + "y" * 40
        )
        self.write_pairs(("a.js", "none", line))

        out = self.run_window(
            "alpha", "beta", "--new", "--before", "20", "--after", "20",
            "--proof",
        )

        self.assertEqual(self.word_totals(out, "alpha"), [2])
        self.assertEqual(self.word_totals(out, "beta"), [2])
        matches = [
            match
            for word in ("alpha", "beta")
            for match in re.finditer(word, line)
        ]
        left = min(match.start() - 20 for match in matches)
        right = max(match.end() + 20 for match in matches)
        expected = line[left:right]

        rows = self.proof_rows(out)
        self.assertEqual(
            rows, [{"locator": "new/a.js:1", "quote": expected}]
        )
        self.assert_proof_verbatim(rows[0])

    def test_proof_does_not_join_across_files_sides_or_gaps(self):
        old_a = "needle" + "x" * 30 + "needle"
        new_a = "a" * 12 + "needle" + "b" * 12
        new_b = "z" * 8 + "needle" + "q" * 8
        self.write_pairs(
            ("a.js", old_a, new_a),
            ("b.js", "nothing", new_b),
        )

        out = self.run_window(
            "needle", "--before", "3", "--after", "3",
            "--limit", "10", "--proof",
        )

        self.assertEqual(self.word_totals(out, "needle"), [2, 2])
        old_a_windows = [
            self.char_window(old_a, match.start(), match.end(), 3, 3)
            for match in re.finditer("needle", old_a)
        ]
        new_a_window = self.char_window(
            new_a, new_a.index("needle"), new_a.index("needle") + 6, 3, 3
        )
        new_b_window = self.char_window(
            new_b, new_b.index("needle"), new_b.index("needle") + 6, 3, 3
        )
        expected = sorted([
            ("old/a.js:1", old_a_windows[0]),
            ("old/a.js:1", old_a_windows[1]),
            ("new/a.js:1", new_a_window),
            ("new/b.js:1", new_b_window),
        ])

        rows = self.proof_rows(out)
        self.assertEqual(len(rows), 4)
        actual = sorted(
            (row["locator"], row["quote"]) for row in rows
        )
        self.assertEqual(actual, expected)
        for row in rows:
            self.assert_proof_verbatim(row)

    def test_cross_line_regex_keeps_chinese_and_escaped_raw_text(self):
        lines = [
            "before",
            'P start "甲"',
            "M middle \\path\tTAB",
            "Z end Q",
            "after",
        ]
        text = "\n".join(lines)
        pattern = r'start\s+"甲"\s+M\s+middle\s+\\path\s+TAB\s+Z\s+end'
        match = re.search(pattern, text)
        self.assertIsNotNone(match)
        self.write_pairs(("a.js", "old", text))

        proof_out = self.run_window(
            "--new", "--regex", pattern, "--before", "0", "--after", "0",
            "--proof",
        )
        self.assertEqual(self.word_totals(proof_out, pattern), [1])
        rows = self.proof_rows(proof_out)
        self.assertEqual(
            rows,
            [{"locator": "new/a.js:2-4", "quote": match.group(0)}],
        )
        self.assert_proof_verbatim(rows[0])

        ctx_out = self.run_window(
            "--new", "--regex", pattern, "--ctx", "0", "--proof"
        )
        self.assertEqual(self.word_totals(ctx_out, pattern), [1])
        rows = self.proof_rows(ctx_out)
        self.assertEqual(
            rows,
            [{
                "locator": "new/a.js:2-4",
                "quote": "\n".join(lines[1:4]),
            }],
        )
        self.assert_proof_verbatim(rows[0])

    def test_ctx_zero_and_expansion_merge_at_file_boundaries(self):
        new_text = "N1\nN2 命中\nN3\nN4 命中\nN5\n"
        self.write_pairs(("a.js", "old", new_text))

        zero = self.run_window(
            "命中", "--new", "--ctx", "0", "--limit", "10", "--proof"
        )
        self.assertEqual(self.word_totals(zero, "命中"), [2])
        rows = self.proof_rows(zero)
        self.assertEqual(
            sorted((row["locator"], row["quote"]) for row in rows),
            [
                ("new/a.js:2", "N2 命中"),
                ("new/a.js:4", "N4 命中"),
            ],
        )
        for row in rows:
            self.assert_proof_verbatim(row)

        expanded = self.run_window(
            "命中", "--new", "--ctx", "1", "--limit", "10", "--proof"
        )
        self.assertEqual(self.word_totals(expanded, "命中"), [2])
        rows = self.proof_rows(expanded)
        self.assertEqual(
            rows,
            [{
                "locator": "new/a.js:1-5",
                "quote": "N1\nN2 命中\nN3\nN4 命中\nN5",
            }],
        )
        self.assert_proof_verbatim(rows[0])

    def test_ctx_expands_exactly_and_omits_separator_at_eof(self):
        new_text = "L1\nL2\nL3 middle\nL4\nL5 tail\n"
        self.write_pairs(("a.js", "old", new_text))

        middle = self.run_window(
            "middle", "--new", "--ctx", "1", "--proof"
        )
        rows = self.proof_rows(middle)
        self.assertEqual(
            rows,
            [{
                "locator": "new/a.js:2-4",
                "quote": "L2\nL3 middle\nL4",
            }],
        )
        self.assert_proof_verbatim(rows[0])

        tail = self.run_window("tail", "--new", "--ctx", "1", "--proof")
        rows = self.proof_rows(tail)
        self.assertEqual(
            rows,
            [{
                "locator": "new/a.js:4-5",
                "quote": "L4\nL5 tail",
            }],
        )
        self.assert_proof_verbatim(rows[0])

        standalone = self.run_window("middle", "--new", "--ctx", "0")
        self.assertEqual(self.proof_rows(standalone), [])
        self.assertIn(
            json.dumps("L3 middle", ensure_ascii=False), standalone
        )

    def test_proof_keeps_full_counts_and_applies_limit_and_skip(self):
        line = (
            "needle" + "x" * 20
            + "needle" + "y" * 20
            + "needle" + "z" * 20
            + "needle"
        )
        self.write_pairs(("a.js", "none", line))

        out = self.run_window(
            "needle", "--new", "--before", "2", "--after", "2",
            "--skip", "1", "--limit", "2", "--proof",
        )

        self.assertEqual(self.word_totals(out, "needle"), [4])
        starts = [match.start() for match in re.finditer("needle", line)]
        expected = [
            self.char_window(line, start, start + 6, 2, 2)
            for start in starts[1:3]
        ]
        rows = self.proof_rows(out)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["locator"] == "new/a.js:1" for row in rows))
        self.assertEqual(sorted(row["quote"] for row in rows), sorted(expected))
        for row in rows:
            self.assert_proof_verbatim(row)

    def test_max_chars_limits_proof_quotes_in_character_and_ctx_modes(self):
        line = "p" * 80 + "needle" + "s" * 80
        self.write_pairs(("a.js", "none", line))

        modes = [
            ("--before", "60", "--after", "60"),
            ("--ctx", "0"),
        ]
        for options in modes:
            with self.subTest(options=options):
                out = self.run_window(
                    "needle", "--new", "--max-chars", "24", "--proof",
                    *options,
                )
                self.assertEqual(self.word_totals(out, "needle"), [1])
                rows = self.proof_rows(out)
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["locator"], "new/a.js:1")
                self.assertGreater(len(row["quote"]), 0)
                self.assertLessEqual(len(row["quote"]), 24)
                self.assertIn(row["quote"], line)
                self.assert_proof_verbatim(row)

    def test_blank_lines_and_unicode_separators_round_trip_without_hiding_text(self):
        text = "\ufefffirst\n\nthen\u2028next\u0085end"
        self.write_pairs(("script.js", "old", text))
        rows = self.proof_rows(self.run_window("then", "--new", "--ctx", "2", "--proof"))
        self.assertEqual(rows, [{"locator": "new/script.js:1-5", "quote": text}])
        self.assert_proof_verbatim(rows[0])
        tail = self.proof_rows(self.run_window("end", "--ctx", "0", "--proof"))
        self.assertEqual(tail, [{"locator": "new/script.js:5", "quote": "end"}])
        self.assert_proof_verbatim(tail[0])
        self.assertFalse(check_quote("then\n\nend", "new/script.js:3-5", root=self.root)["ok"])

    def test_long_proof_survives_pagination_as_complete_json_rows(self):
        line = "甲" * 17000 + "match" + "乙" * 17000
        self.write_pairs(("large.js", "old", line))
        args = ["match", "--new", "--ctx", "0", "--proof"]
        pages = [self.run_window(*args)]
        while "看下一页" in pages[-1]:
            self.assertLess(len(pages), 10)
            pages.append(self.run_window(*args, "--page", str(len(pages) + 1)))
        rows = [row for page in pages for row in self.proof_rows(page)]
        self.assertGreater(len(pages), 1)
        self.assertEqual("".join(row["quote"] for row in rows), line)
        for row in rows:
            self.assert_proof_verbatim(row)

    def test_proof_and_ctx_reject_conflicting_options(self):
        self.write_pairs(("a.js", "needle", "needle"))

        invalid = [
            ("proof_counts", ["needle", "--proof", "--counts"]),
            ("ctx_counts", ["needle", "--ctx", "0", "--counts"]),
            ("ctx_before", ["needle", "--ctx", "0", "--before", "1"]),
            ("ctx_after", ["needle", "--ctx", "0", "--after", "1"]),
            ("ctx_around", ["needle", "--ctx", "0", "--around", "1"]),
            ("ctx_negative", ["needle", "--ctx", "-1", "--proof"]),
        ]
        for label, argv in invalid:
            with self.subTest(label=label):
                proc = self.run_q_process(["window", *argv])
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, "")


if __name__ == "__main__":
    unittest.main()
