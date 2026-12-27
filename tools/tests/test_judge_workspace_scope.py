from __future__ import annotations

import os
import subprocess
import sys
import unittest

from pipeline.judge_agent import build_workspace
from tools.tests.support import cleanup, temp_dir

READABLE_TOKEN = "readable-token"
ADDED_NEW = "new/nested/only-new.txt"
DELETED_OLD = "old/nested/only-old.txt"


class JudgeWorkspaceScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("judge_workspace_scope_")
        self.addCleanup(cleanup, self.root)
        self.workspace = self.root / "workspace"
        build_workspace(
            self.workspace,
            task_id="task-d",
            source="test",
            level=0,
            reasons=[],
            pairs=[
                (
                    "old-name.txt",
                    "new-name.txt",
                    b'label = "old-renamed-value"\n',
                    b'label = "readable-token"\n',
                ),
                (
                    None,
                    "nested/only-new.txt",
                    None,
                    b'label = "added-only-value"\n',
                ),
                (
                    "nested/only-old.txt",
                    None,
                    b'label = "deleted-only-value"\n',
                    None,
                ),
            ],
        )

    def run_q(self, *args: str) -> str:
        env = dict(os.environ)
        env.update(
            {
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        result = subprocess.run(
            [sys.executable, "-B", "tools/q.py", *args],
            cwd=self.workspace,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def assert_readable_match(self, output: str) -> None:
        self.assertIn("new/new-name.txt", output)
        self.assertIn(READABLE_TOKEN, output)

    def assert_missing_new(self, output: str) -> None:
        lines = [line for line in output.splitlines() if ADDED_NEW in line]
        self.assertTrue(lines, output)
        self.assertTrue(any("缺" in line for line in lines), output)

    def test_complete_single_side_entries_are_not_reported_missing(self) -> None:
        for args in (
            ("find", READABLE_TOKEN),
            ("find", "--any", READABLE_TOKEN),
            ("find", READABLE_TOKEN, "--old", "--new"),
            ("trace", READABLE_TOKEN, "--ctx", "0"),
        ):
            with self.subTest(args=args):
                output = self.run_q(*args)
                self.assert_readable_match(output)
                self.assertNotIn(ADDED_NEW, output)
                self.assertNotIn(DELETED_OLD, output)

        output = self.run_q("strings", "--sides")
        self.assert_readable_match(output)
        for path in (ADDED_NEW, DELETED_OLD):
            lines = [line for line in output.splitlines() if path in line]
            self.assertTrue(lines, output)
            self.assertTrue(all("缺" not in line for line in lines), output)

    def test_missing_new_view_is_reported_and_readable_match_stays_visible(self) -> None:
        moved = self.root / "outside-workspace"
        moved.mkdir()
        (self.workspace / "new/nested/only-new.txt").replace(moved / "only-new.txt")

        for args in (
            ("find", READABLE_TOKEN),
            ("find", "--any", READABLE_TOKEN),
            ("find", READABLE_TOKEN, "--old", "--new"),
            ("trace", READABLE_TOKEN, "--ctx", "0"),
            ("strings", "--sides"),
        ):
            with self.subTest(args=args):
                output = self.run_q(*args)
                self.assert_missing_new(output)
                self.assert_readable_match(output)


if __name__ == "__main__":
    unittest.main()
