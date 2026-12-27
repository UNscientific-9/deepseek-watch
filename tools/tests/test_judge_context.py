"""tools/judge_query.py get --ctx 的真实临时工作区集成测试。"""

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


def unified(old_text: str, new_text: str, old_name: str, new_name: str) -> list[str]:
    return list(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=old_name, tofile=new_name, lineterm="",
    ))


def row(old_no: int | None, new_no: int | None, tag: str, text: str) -> str:
    left = "" if old_no is None else str(old_no)
    right = "" if new_no is None else str(new_no)
    return f"{left:>6} {right:>6} |{tag} {text}"


def parsed_rows(out: str) -> list[tuple[int | None, int | None, str, str]]:
    rows = []
    for line in out.splitlines():
        if len(line) < 17 or line[14] != "|":
            continue
        old_s, new_s = line[:6].strip(), line[7:13].strip()
        if not (old_s or new_s):
            continue
        if (old_s and not old_s.isdigit()) or (new_s and not new_s.isdigit()):
            continue
        rows.append((
            int(old_s) if old_s else None,
            int(new_s) if new_s else None,
            line[15],
            line[17:],
        ))
    return rows


def hunk_block(out: str, number: int) -> str:
    marker = f"### H{number}"
    start = out.find(marker)
    if start < 0:
        raise AssertionError(f"找不到 {marker}:\n{out}")
    next_start = out.find("\n### H", start + len(marker))
    return out[start:] if next_start < 0 else out[start:next_start]


class JudgeContextIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="judge_context_")
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)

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

    def test_adjacent_hunks_keep_both_sides_and_respect_boundaries(self) -> None:
        old_lines = [f"line {index:02d} common" for index in range(1, 16)]
        new_lines = list(old_lines)
        old_lines[2], new_lines[2] = "OLD one", "NEW one"
        old_lines[11], new_lines[11] = "OLD two", "NEW two"
        write(self.root / "old/a.txt", "\n".join(old_lines) + "\n")
        write(self.root / "new/a.txt", "\n".join(new_lines) + "\n")
        write(self.root / "full.diff", "\n".join(
            unified("\n".join(old_lines) + "\n", "\n".join(new_lines) + "\n",
                    "old/a.txt", "new/a.txt")
        ) + "\n")

        proc = self.run_q("get", "H2", "--ctx", "9")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        rows = parsed_rows(out)

        self.assertEqual([item for item in rows if item[3] == "OLD one"],
                         [(3, None, " ", "OLD one")])
        self.assertEqual([item for item in rows if item[3] == "NEW one"],
                         [(None, 3, " ", "NEW one")])
        self.assertNotIn((3, 3, " ", "OLD one"), rows)
        self.assertNotIn((3, 3, " ", "NEW one"), rows)
        self.assertIn((4, 4, " ", "line 04 common"), rows)
        self.assertIn((1, 1, " ", "line 01 common"), rows)
        self.assertIn((15, 15, " ", "line 15 common"), rows)
        for old_no, new_no, _tag, _text in rows:
            if old_no is not None:
                self.assertGreaterEqual(old_no, 1)
                self.assertLessEqual(old_no, len(old_lines))
            if new_no is not None:
                self.assertGreaterEqual(new_no, 1)
                self.assertLessEqual(new_no, len(new_lines))

    def test_rename_and_whole_file_add_delete_use_real_paths_and_no_zero(self) -> None:
        old_rename = "top\nOLD body\nbottom\n"
        new_rename = "top\nNEW body\nbottom\n"
        write(self.root / "old/oldname.js", old_rename)
        write(self.root / "new/newname.js", new_rename)
        diff = unified(old_rename, new_rename, "old/oldname.js", "new/newname.js")
        diff.insert(2, "# 这是改名：old/oldname.js → new/newname.js")

        added = "a1\na2\n"
        write(self.root / "new/added.txt", added)
        diff.extend(unified("", added, "/dev/null", "new/added.txt"))

        deleted = "g1\ng2\n"
        write(self.root / "old/gone.txt", deleted)
        diff.extend(unified(deleted, "", "old/gone.txt", "/dev/null"))
        write(self.root / "full.diff", "\n".join(diff) + "\n")

        proc = self.run_q("get", "H1-H3", "--ctx", "3")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        h1, h2, h3 = (hunk_block(out, number) for number in (1, 2, 3))

        self.assertIn("### H1 · old/oldname.js → new/newname.js · 旧 2 / 新 2", h1)
        self.assertIn(row(1, 1, " ", "top"), h1)
        self.assertIn(row(3, 3, " ", "bottom"), h1)

        self.assertIn("### H2 · new/added.txt · 旧缺 / 新 1", h2)
        self.assertNotIn("/dev/null", h2)
        self.assertEqual(parsed_rows(h2), [
            (None, 1, "+", "a1"),
            (None, 2, "+", "a2"),
        ])

        self.assertIn("### H3 · old/gone.txt · 旧 1 / 新缺", h3)
        self.assertNotIn("/dev/null", h3)
        self.assertEqual(parsed_rows(h3), [
            (1, None, "-", "g1"),
            (2, None, "-", "g2"),
        ])
        self.assertNotIn("/dev/null", out)
        self.assertNotIn("旧 0", out)
        self.assertNotIn("新 0", out)


if __name__ == "__main__":
    unittest.main()
