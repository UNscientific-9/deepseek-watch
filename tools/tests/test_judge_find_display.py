from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "tools" / "judge_query.py"


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class FindDisplayTests(unittest.TestCase):
    def setUp(self) -> None:
        base = REPO_ROOT / ".tmp"
        base.mkdir(parents=True, exist_ok=True)
        self.root = base / f"find_display_{uuid.uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def run_q(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )

    def assert_q_ok(self, *args: str) -> str:
        result = self.run_q(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def write_pair(self, old_name: str, new_name: str, old_text: str, new_text: str) -> None:
        write(self.root / "old" / old_name, old_text)
        write(self.root / "new" / new_name, new_text)

    def test_full_prints_complete_hit_line_and_respects_limit(self) -> None:
        old_line = "A" * 700 + " needle " + "B" * 900
        new_line = "A" * 700 + " needle " + "B" * 600 + "C" * 300
        self.write_pair("long.js", "long.js", old_line + "\n", new_line + "\n")

        full = self.assert_q_ok("find", "needle", "--old", "--new", "--full", "--limit", "2")

        self.assertIn(old_line, full)
        self.assertIn(new_line, full)
        self.assertNotIn("要看全行用 quote", full)

        limited = self.assert_q_ok("find", "needle", "--old", "--new", "--full", "--limit", "1")

        self.assertIn("共 2 行，已显示前 1 行", limited)
        self.assertNotEqual(old_line in limited, new_line in limited)

    def test_full_paginates_all_rows_without_loss(self) -> None:
        lines = [f"needle p{index:03d} " + "x" * 330 for index in range(1, 151)]
        content = "\n".join(lines) + "\n"
        self.write_pair("many.js", "many.js", content, content)

        first = self.assert_q_ok("find", "needle", "--old", "--new", "--full", "--page", "1")
        second = self.assert_q_ok("find", "needle", "--old", "--new", "--full", "--page", "2")
        numbers = [
            int(value)
            for page in (first, second)
            for value in re.findall(r"(?m)^\s+= 新 (\d+) / 旧 \d+ \|", page)
        ]

        self.assertIn("第 1/2 页", first)
        self.assertIn("find needle --old --new --full --page 2", first)
        self.assertIn("第 2/2 页", second)
        self.assertEqual(numbers, list(range(1, 151)))

    def test_explicit_ctx_shows_old_and_new_context_for_renamed_pair(self) -> None:
        self.write_pair(
            "legacy.js",
            "modern.js",
            "old top\nneedle\nold tail\n",
            "new top\nneedle\nnew tail\n",
        )
        write(
            self.root / "metadata.json",
            json.dumps({"files": [{"old_name": "legacy.js", "new_name": "modern.js"}]}),
        )

        out = self.assert_q_ok("find", "needle", "--old", "--new", "--ctx", "1", "--limit", "10")

        self.assertIn("old/legacy.js → new/modern.js", out)
        self.assertIn("旧 old/legacy.js:2", out)
        self.assertIn("新 new/modern.js:2", out)
        for text in ("old top", "old tail", "new top", "new tail", ">    2| needle"):
            self.assertIn(text, out)

    def test_explicit_ctx_clamps_file_boundaries(self) -> None:
        self.write_pair(
            "edge.js",
            "edge.js",
            "needle edge\nold second\n",
            "needle edge\nnew second\n",
        )

        out = self.assert_q_ok("find", "needle", "--old", "--new", "--ctx", "3", "--limit", "10")
        context_numbers = {
            int(value)
            for value in re.findall(r"(?m)^ {6}[> ]\s+(\d+)\|", out)
        }

        self.assertIn("旧 old/edge.js:1", out)
        self.assertIn("新 new/edge.js:1", out)
        self.assertIn(">    1| needle edge", out)
        self.assertIn("2| old second", out)
        self.assertIn("2| new second", out)
        self.assertEqual(context_numbers, {1, 2})

    def test_compare_default_is_compact_and_single_side_keeps_default_four(self) -> None:
        lines = [f"ctx {index:02d}" for index in range(1, 12)]
        lines[5] = "needle center"
        content = "\n".join(lines) + "\n"
        self.write_pair("context.js", "context.js", content, content)

        both = self.assert_q_ok("find", "needle", "--old", "--new", "--limit", "10")

        self.assertIn("= 新 6 / 旧 6 | needle center", both)
        self.assertNotIn("ctx 05", both)
        self.assertNotIn("ctx 07", both)

        single = self.assert_q_ok("find", "needle", "--limit", "10")

        self.assertIn("ctx 02", single)
        self.assertIn("ctx 10", single)
        self.assertNotIn("ctx 01", single)
        self.assertNotIn("ctx 11", single)

        zero = self.assert_q_ok("find", "needle", "--old", "--new", "--ctx", "0", "--limit", "10")
        context_numbers = {
            int(value)
            for value in re.findall(r"(?m)^ {6}[> ]\s+(\d+)\|", zero)
        }

        self.assertIn("旧 old/context.js:6", zero)
        self.assertIn("新 new/context.js:6", zero)
        self.assertEqual(context_numbers, {6})


if __name__ == "__main__":
    unittest.main()
