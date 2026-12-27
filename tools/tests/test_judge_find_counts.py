"""tools/judge_query.py find --old --new 全量统计的真实文件集成测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tools.tests.support import cleanup, temp_dir


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class FindCountTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("judge_find_counts_")
        self.addCleanup(cleanup, self.root)
        source = Path(__file__).resolve().parents[1] / "judge_query.py"
        destination = self.root / "tools" / "q.py"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")

    def run_q(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-B", "tools/q.py", *args],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8", env=env,
        )

    def assert_q_ok(self, *args: str) -> str:
        result = self.run_q(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def build_workspace(self) -> None:
        write(self.root / "old" / "same1.js", "needle alpha\n")
        write(self.root / "new" / "same1.js", "  needle alpha  \n")
        write(self.root / "old" / "same2.js", "needle beta\n")
        write(self.root / "new" / "same2.js", "needle beta\n")
        write(self.root / "old" / "same3.js", "needle gamma\nneedle shared\n")
        write(self.root / "new" / "same3.js", "needle gamma\nneedle shared\n")
        write(self.root / "old" / "oldname.js", "needle renamed\n")
        write(self.root / "new" / "newname.js", "needle renamed\n")
        shared_tail = [f"needle same {index:02d}" for index in range(1, 26)]
        write(self.root / "old" / "tail.js", "\n".join(shared_tail) + "\n")
        write(self.root / "new" / "tail.js", "\n".join(shared_tail + ["needle tail new"]) + "\n")
        write(self.root / "old" / "one_side.js", "needle only old\n")
        write(self.root / "new" / "one_side.js", "other line\n")
        write(self.root / "old" / "gone.js", "needle gone\n")
        write(self.root / "new" / "added.js", "needle added\n")
        write(self.root / "old" / "unpaired_old.js", "needle unpaired old\n")
        write(self.root / "new" / "unpaired_new.js", "needle unpaired new\n")
        write(self.root / "unpaired.txt", "old/unpaired_old.js\nnew/unpaired_new.js\n")
        write(self.root / "metadata.json", json.dumps({
            "files": [
                {"old_name": "same1.js", "new_name": "same1.js"},
                {"old_name": "same2.js", "new_name": "same2.js"},
                {"old_name": "same3.js", "new_name": "same3.js"},
                {"old_name": "oldname.js", "new_name": "newname.js"},
                {"old_name": "tail.js", "new_name": "tail.js"},
                {"old_name": "one_side.js", "new_name": "one_side.js"},
            ],
        }))

    def assert_full_stats(self, out: str) -> None:
        stats = out.splitlines()[1]
        self.assertTrue(stats.startswith("全量事实（不受 --limit 影响）"), out)
        for text in (
            "已确认配对中有命中 6 对",
            "去首尾空白后命中行内容及次数相同 4 对、不同 2 对",
            "不同含仅一侧命中",
            "旧侧命中文件 8 个、新侧命中文件 7 个",
            "配对外命中文件：未配对 2 个",
            "new/unpaired_new.js",
            "old/unpaired_old.js",
            "单侧/未确认配对 2 个",
            "new/added.js",
            "old/gone.js",
            "仅计数，不作业务判断",
        ):
            self.assertIn(text, stats)

    def test_limit_still_reports_full_pair_file_and_outside_counts(self) -> None:
        self.build_workspace()

        out = self.assert_q_ok("find", "needle", "--old", "--new", "--limit", "1")
        self.assert_full_stats(out)
        self.assertIn("共 36 行，已显示前 1 行，用 --limit 看全部", out)
        self.assertNotIn("needle tail new", out)

    def test_larger_limit_reveals_original_rows_and_tail_difference(self) -> None:
        self.build_workspace()

        out = self.assert_q_ok("find", "needle", "--old", "--new", "--limit", "100")
        self.assert_full_stats(out)
        self.assertNotIn("已显示前", out)
        for text in (
            "old/oldname.js → new/newname.js",
            "needle tail new",
            "? 新 1 | needle unpaired new",
            "? 旧 1 | needle unpaired old",
            "- 旧 1 | needle gone",
            "+ 新 1 | needle added",
        ):
            self.assertIn(text, out)

    def test_reordered_identical_lines_stay_same_with_both_line_numbers(self) -> None:
        write(self.root / "old" / "a.js", "needle alpha\nneedle beta\n")
        write(self.root / "new" / "a.js", "needle beta\nneedle alpha\n")

        out = self.assert_q_ok("find", "needle", "--old", "--new", "--limit", "100")

        self.assertIn("已确认配对中有命中 1 对", out)
        self.assertIn("命中行内容及次数相同 1 对、不同 0 对", out)
        self.assertIn("= 新 1 / 旧 2 | needle beta", out)
        self.assertIn("= 新 2 / 旧 1 | needle alpha", out)
        self.assertNotIn("已显示前", out)

    def test_duplicate_counts_differ_and_limit_preserves_full_total(self) -> None:
        write(self.root / "old" / "down.js", "needle repeat\nneedle repeat\n")
        write(self.root / "new" / "down.js", "needle repeat\n")
        write(self.root / "old" / "up.js", "needle repeat\n")
        write(self.root / "new" / "up.js", "needle repeat\nneedle repeat\n")

        limited = self.assert_q_ok("find", "needle", "--old", "--new", "--limit", "1")
        self.assertIn("已确认配对中有命中 2 对", limited)
        self.assertIn("命中行内容及次数相同 0 对、不同 2 对", limited)
        self.assertIn("共 4 行，已显示前 1 行，用 --limit 看全部", limited)
        self.assertIn("该文件还有 1 行未列出", limited)
        self.assertIn("= 新 1 / 旧 1 | needle repeat", limited)
        self.assertNotIn("- 旧 2", limited)
        self.assertNotIn("+ 新 2", limited)

        full = self.assert_q_ok("find", "needle", "--old", "--new", "--limit", "100")
        self.assertIn("命中行内容及次数相同 0 对、不同 2 对", full)
        down = full[full.index("down.js"):full.index("up.js")]
        up = full[full.index("up.js"):]
        self.assertIn("= 新 1 / 旧 1 | needle repeat", down)
        self.assertIn("- 旧 2 | needle repeat", down)
        self.assertNotIn("+ 新 2", down)
        self.assertIn("= 新 1 / 旧 1 | needle repeat", up)
        self.assertIn("+ 新 2 | needle repeat", up)
        self.assertNotIn("- 旧 2", up)
        self.assertNotIn("已显示前", full)


if __name__ == "__main__":
    unittest.main()
