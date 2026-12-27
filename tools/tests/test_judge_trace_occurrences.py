"""tools/judge_query.py trace 长行重复命中的真实 CLI 集成测试。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


QUERY_SOURCE = Path(__file__).resolve().parents[1] / "judge_query.py"


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def repeated_token_line(fill: str, prefix_len: int, gap_one: int, gap_two: int,
                        gap_three: int) -> str:
    return (
        "start " + fill * prefix_len + "TOKEN" + "B" * gap_one + "TOKEN"
        + "C" * gap_two + "TOKEN" + "D" * gap_three
    )


class TraceOccurrenceIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="judge_trace_occ_")
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        write(
            self.root / "old/token.js",
            repeated_token_line("A", 600, 700, 800, 500) + "\n",
        )
        write(
            self.root / "new/token.js",
            repeated_token_line("N", 650, 750, 900, 500) + "\n",
        )

    def run_q(self, *argv: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-B", str(QUERY_SOURCE), *argv],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

    def assert_ok(self, *argv: str) -> str:
        proc = self.run_q(*argv)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_default_reports_bounded_extra_columns_without_changing_line_counts(self) -> None:
        out = self.assert_ok("trace", "TOKEN", "--ctx", "0", "--limit", "5")
        self.assertIn("1. TOKEN | old 1/1 | new 1/1", out)
        self.assertIn("TOKEN@607", out)
        self.assertIn("TOKEN@657", out)
        self.assertNotIn("TOKEN#2@", out)
        self.assertEqual(out.count("同词另有命中（未另计行数）"), 2)
        self.assertIn("#2@列", out)
        self.assertIn("#3@列", out)
        self.assertIn("加 --occurrence 2 看该窗", out)
        self.assertIn("quote old/token.js:1 --chars", out)
        self.assertIn("quote new/token.js:1 --chars", out)

    def test_occurrence_selects_second_window_on_both_versions(self) -> None:
        out = self.assert_ok(
            "trace", "TOKEN", "--ctx", "0", "--limit", "5", "--occurrence", "2")
        self.assertIn("1. TOKEN | old 1/1 | new 1/1", out)
        self.assertIn("TOKEN#2@", out)
        self.assertIn("列=第2处", out)
        self.assertIn("当前显示每词第 2 个匹配，行计数不变", out)
        self.assertIn("加 --occurrence 3 看该窗", out)
        self.assertNotIn("TOKEN#3@", out)

    def test_missing_occurrence_falls_back_and_says_so(self) -> None:
        out = self.assert_ok(
            "trace", "TOKEN", "--ctx", "0", "--limit", "5", "--occurrence", "9")
        self.assertIn("1. TOKEN | old 1/1 | new 1/1", out)
        self.assertEqual(
            out.count("本行仅 3 处，--occurrence 9 不存在；仍显示第 1 处"), 2)
        self.assertIn("TOKEN@607", out)
        self.assertIn("TOKEN@657", out)

    def test_dense_line_extra_hint_stays_bounded(self) -> None:
        dense = "aa" * 5000
        write(self.root / "old/dense.js", dense + "\n")
        write(self.root / "new/dense.js", dense + "\n")
        out = self.assert_ok("trace", "aa", "--ctx", "0", "--limit", "1")
        hints = [line for line in out.splitlines() if "同词另有命中" in line]
        self.assertEqual(len(hints), 2, out)
        for line in hints:
            self.assertLessEqual(line.count("@列"), 3, line)
            self.assertIn(" 等", line)

    def test_occurrence_range_is_validated(self) -> None:
        for value in ("0", "1001"):
            with self.subTest(value=value):
                proc = self.run_q("trace", "TOKEN", "--occurrence", value)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("--occurrence 必须在 1~1000 之间", proc.stderr)

    def test_help_and_guide_document_occurrence_without_changing_counts(self) -> None:
        help_out = self.assert_ok("trace", "--help")
        self.assertIn("--occurrence", help_out)
        self.assertIn("1~1000", help_out)
        self.assertIn("不改变行计数", help_out)
        guide = self.assert_ok("guide")
        self.assertIn("q.py trace 词 --occurrence 2", guide)
        self.assertIn("每词每行计数仍为 1", guide)


if __name__ == "__main__":
    unittest.main()
