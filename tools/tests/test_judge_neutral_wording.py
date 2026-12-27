"""tools/judge_query.py 中性差异描述的真实临时工作区集成测试。"""

from __future__ import annotations

import difflib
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


def unified(old_text: str, new_text: str, name: str) -> list[str]:
    return list(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=name, tofile=name, lineterm="",
    ))


class NeutralWordingIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="judge_neutral_")
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        old_a = "call(gA, valueB);\n"
        new_a = "call(gI, valueC);\n"
        old_b = "const enabled = false;\n"
        new_b = "const enabled = true;\n"
        write(self.root / "old/a.js", old_a)
        write(self.root / "new/a.js", new_a)
        write(self.root / "old/b.js", old_b)
        write(self.root / "new/b.js", new_b)
        diff = unified(old_a, new_a, "a.js") + unified(old_b, new_b, "b.js")
        write(self.root / "full.diff", "\n".join(diff) + "\n")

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

    def test_scan_lists_only_normalized_differences_with_verification_hint(self) -> None:
        out = self.assert_ok("scan", "--top", "10", "--lines", "6")
        self.assertIn("1 处归一化后仍有差异", out)
        self.assertIn("其余 1 处归一化后相同、未在上文列出", out)
        self.assertIn("可用 hunks / get H# 核实", out)
        self.assertIn("是否重要仍以两侧原文为准", out)
        self.assertNotIn("实质变化", out)
        self.assertNotIn("实质不同", out)

    def test_digest_heading_and_note_are_neutral(self) -> None:
        out = self.assert_ok("digest")
        self.assertIn("## 归一化后仍有差异", out)
        self.assertIn("未列出的项仍可用 q.py hunks / get H# 核实", out)
        self.assertIn("不能据此视为没有变化或没有业务价值", out)
        self.assertNotIn("实质变化", out)

    def test_help_and_guide_use_the_same_neutral_terms(self) -> None:
        for argv in (("scan", "--help"), ("digest", "--help"), ("guide",)):
            with self.subTest(argv=argv):
                out = self.assert_ok(*argv)
                self.assertIn("归一化后仍有差异", out)
                self.assertNotIn("实质变化", out)


if __name__ == "__main__":
    unittest.main()
