"""tools/judge_query.py 缺证、不可读与未配对材料的真实 CLI 集成测试。"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
QUERY_SOURCE = PROJECT_ROOT / "tools" / "judge_query.py"
TMP_ROOT = PROJECT_ROOT / ".tmp"


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def run_q(root: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-B", str(QUERY_SOURCE), *argv],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


@contextlib.contextmanager
def exclusive_lock(path: Path):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.CreateFileW(
            str(path), 0x80000000, 0, None, 3, 0x80, None)
        invalid = ctypes.c_void_p(-1).value
        if handle in (None, invalid):
            raise OSError(ctypes.get_last_error(), f"无法锁定文件：{path}")
        try:
            yield True
        finally:
            kernel32.CloseHandle(handle)
        return
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        yield not os.access(path, os.R_OK)
    finally:
        path.chmod(mode)


class MissingEvidenceCliTests(unittest.TestCase):
    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.root = TMP_ROOT / f"judge_missing_evidence_{uuid.uuid4().hex[:10]}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, True)

    def assert_ok(self, *argv: str) -> str:
        proc = run_q(self.root, *argv)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_missing_old_side_is_unknown_and_other_evidence_stays_visible(self) -> None:
        write(self.root / "old/normal.js", "needle shared\n")
        write(self.root / "new/normal.js", "needle shared\n")
        write(self.root / "new/platform.page/config.txt", "needle missing old\n")
        write(self.root / "old/gone.js", "needle gone\n")
        write(self.root / "new/added.js", "needle added\n")
        write(self.root / "old/manifest.json", "{}\n")
        write(self.root / "new/manifest.json", "{}\n")
        write(self.root / "derived/old/bundle_facts.json", "{}\n")
        write(self.root / "derived/new/bundle_facts.json", "{}\n")
        write(self.root / "old/assets/icon.png", "[二进制 图片] old\n")
        write(self.root / "new/assets/icon.png", "[二进制 图片] new\n")
        write(self.root / "metadata.json", json.dumps({
            "files": [
                {"origin": "official", "old_name": "normal.js", "new_name": "normal.js"},
                {"origin": "official", "old_name": "platform.page/config.txt",
                 "new_name": "platform.page/config.txt"},
                {"origin": "official", "old_name": "gone.js", "new_name": None},
                {"origin": "official", "old_name": None, "new_name": "added.js"},
                {"origin": "collector", "old_name": "manifest.json", "new_name": "manifest.json"},
                {"origin": "derived", "old_name": "bundle_facts.json",
                 "new_name": "bundle_facts.json"},
                {"origin": "official", "binary": True, "old_name": "assets/icon.png",
                 "new_name": "assets/icon.png"},
            ],
        }))

        out = self.assert_ok("find", "needle", "--old", "--new", "--limit", "100")
        scope = next(line for line in out.splitlines() if line.startswith("已声明官网配对缺文件"))
        self.assertIn("部分缺（仅缺旧侧） 1 对", scope)
        self.assertIn("old/platform.page/config.txt", scope)
        self.assertIn("new/platform.page/config.txt", scope)
        for name in ("manifest.json", "bundle_facts.json", "assets/icon.png"):
            self.assertNotIn(name, scope)
        self.assertIn("? 新 1 | needle missing old", out)
        self.assertNotIn("+ 新 1 | needle missing old", out)
        self.assertIn("= 新 1 / 旧 1 | needle shared", out)
        self.assertIn("+ 新 1 | needle added", out)
        self.assertIn("- 旧 1 | needle gone", out)

        trace = self.assert_ok("trace", "needle", "--ctx", "0")
        self.assertIn("缺证", trace)
        self.assertIn("old/platform.page/config.txt", trace)
        self.assertIn("old/normal.js", trace)
        self.assertIn("new/platform.page/config.txt", trace)

    def test_fully_missing_and_partially_missing_are_distinct(self) -> None:
        (self.root / "old").mkdir()
        (self.root / "new").mkdir()
        write(self.root / "new/platform.page/config.txt", "needle new only\n")
        write(self.root / "metadata.json", json.dumps({
            "files": [
                {"origin": "official", "old_name": "both/old.txt",
                 "new_name": "both/new.txt"},
                {"origin": "official", "old_name": "platform.page/config.txt",
                 "new_name": "platform.page/config.txt"},
            ],
        }))

        out = self.assert_ok("find", "needle", "--old", "--new", "--limit", "10")
        self.assertIn("全缺（两侧均缺） 1 对", out)
        self.assertIn("old/both/old.txt", out)
        self.assertIn("部分缺（仅缺旧侧） 1 对", out)
        self.assertIn("? 新 1 | needle new only", out)
        self.assertNotIn("+ 新 1 | needle new only", out)

        trace = self.assert_ok("trace", "needle", "--ctx", "0")
        self.assertIn("old 缺证2", trace)
        self.assertIn("new 可读1/1（另有1文件缺证）", trace)
        self.assertNotIn("old 0/0", trace)
        self.assertIn("[old/] 2文件缺证", trace)

    def test_only_unpaired_materials_are_not_compared_as_same(self) -> None:
        write(self.root / "old/a.js", "needle old\n")
        write(self.root / "new/b.js", "needle new\n")
        write(self.root / "unpaired.txt", "old/a.js\nnew/b.js\n")
        write(self.root / "metadata.json", '{"files":[]}')

        out = self.assert_ok("find", "needle", "--old", "--new", "--limit", "10")
        self.assertIn("? 新 1 | needle new", out)
        self.assertIn("? 旧 1 | needle old", out)
        self.assertFalse(any(line.startswith(("    +", "    -")) for line in out.splitlines()))

        trace = self.assert_ok("trace", "needle", "--ctx", "0")
        self.assertIn("未确认任何配对", trace)
        self.assertIn("不能据此判定相同或单侧增删", trace)
        self.assertIn("old 1/1（未配对） | new 1/1（未配对）", trace)

    def test_unreadable_file_is_reported_without_false_comparison(self) -> None:
        write(self.root / "old/a.js", "needle old a\n")
        write(self.root / "new/a.js", "needle new a\n")
        write(self.root / "old/b.js", "needle shared\n")
        write(self.root / "new/b.js", "needle shared\n")
        write(self.root / "metadata.json", json.dumps({
            "files": [
                {"origin": "official", "old_name": "a.js", "new_name": "a.js"},
                {"origin": "official", "old_name": "b.js", "new_name": "b.js"},
            ],
        }))

        with exclusive_lock(self.root / "old/a.js") as locked:
            if not locked:
                self.skipTest("当前权限环境无法制造不可读文件")
            out = self.assert_ok("find", "needle", "--old", "--new", "--limit", "100")
            self.assertIn("不可读文件 1 个", out)
            self.assertIn("old/a.js", out)
            self.assertIn("? 新 1 | needle new a", out)
            self.assertNotIn("= 新 1 / 旧 1 | needle new a", out)
            self.assertIn("= 新 1 / 旧 1 | needle shared", out)

            trace = self.assert_ok("trace", "needle", "--ctx", "0")
            self.assertIn("old 可读1/1（1文件不可读）", trace)
            self.assertIn("new 2/2", trace)
            self.assertNotIn("old 0/0", trace)
            self.assertIn("old/b.js", trace)
            self.assertIn("new/a.js", trace)

    def test_single_side_filters_unscanned_gaps_and_distinguishes_zero(self) -> None:
        write(self.root / "old/only_new.js", "needle old only\n")
        write(self.root / "new/only_old.js", "needle new only\n")
        write(self.root / "metadata.json", json.dumps({
            "files": [
                {"origin": "official", "old_name": "both_missing.js",
                 "new_name": "both_missing.js"},
                {"origin": "official", "old_name": "only_new.js",
                 "new_name": "only_new.js"},
                {"origin": "official", "old_name": "only_old.js",
                 "new_name": "only_old.js"},
            ],
        }))

        for argv in (("find", "needle", "--ctx", "0"),
                     ("find", "needle", "--new", "--ctx", "0")):
            out = self.assert_ok(*argv)
            self.assertIn("全缺（两侧均缺） 1 对", out)
            self.assertIn("old/only_new.js ↔ new/only_new.js", out)
            self.assertNotIn("old/only_old.js ↔ new/only_old.js", out)
            self.assertIn("new/only_old.js:1", out)
            self.assertNotIn("old/only_new.js:1", out)
            self.assertNotIn("needle old only", out)
            self.assertNotIn("old/：", out)

        old = self.assert_ok("find", "needle", "--old", "--ctx", "0")
        for text in ("全缺（两侧均缺） 1 对", "部分缺（仅缺旧侧） 1 对",
                     "部分缺（仅缺新侧） 1 对", "old/only_new.js:1", "new/only_old.js:1",
                     "needle old only", "needle new only",
                     "old/：1 处命中", "new/：1 处命中"):
            self.assertIn(text, old)

        no_hit = self.assert_ok("find", "absent", "--ctx", "0")
        self.assertTrue(no_hit.startswith("new/：可读范围内 0 处命中\n"), no_hit)
        self.assertIn("当前可读材料没有命中；缺证范围见上", no_hit)
        self.assertNotIn("\n没有命中\n", f"\n{no_hit}\n")

        any_out = self.assert_ok("find", "--any", "needle", "absent")
        self.assertIn("old/only_new.js ↔ new/only_new.js", any_out)
        self.assertNotIn("old/only_old.js ↔ new/only_old.js", any_out)
        self.assertIn("new/only_old.js:1", any_out)
        self.assertNotIn("old/only_new.js:1", any_out)
        self.assertNotIn("needle old only", any_out)
        self.assertIn("当前可读材料 0 处；缺证范围见上", any_out)

        write(self.root / "new/literal.js", "（0 处）\n")
        literal = self.assert_ok("find", "--any", "（0 处）")
        self.assertIn("new/literal.js:1", literal)
        self.assertIn("\n  （0 处）\n", literal)
        self.assertIn("  共 1 处", literal)

        clean = self.root / "clean"
        write(clean / "new/a.js", "other\n")
        clean_find = run_q(clean, "find", "absent", "--ctx", "0")
        self.assertEqual(clean_find.returncode, 0, clean_find.stderr)
        self.assertEqual(clean_find.stdout, "new/：0 处命中\n没有命中\n")
        clean_any = run_q(clean, "find", "--any", "absent")
        self.assertEqual(clean_any.returncode, 0, clean_any.stderr)
        self.assertEqual(
            clean_any.stdout,
            "按字面量定位 1 个片段（不区分大小写；每处给命中点前后各 200 字符）\n"
            "\n### absent\n"
            "  （0 处）\n",
        )

    def test_missing_new_directory_does_not_hide_readable_old_matches(self) -> None:
        write(self.root / "old/a.js", "needle still readable\n")
        for argv in (("find", "needle", "--old"), ("find", "--old", "--any", "needle"),
                     ("find", "needle", "--old", "--new")):
            with self.subTest(argv=argv):
                out = self.assert_ok(*argv)
                self.assertIn("new/ 目录缺失", out)
                self.assertIn("needle still readable", out)
                self.assertNotIn("- 旧 1 |", out)
        new_only = self.assert_ok("find", "needle")
        self.assertIn("new/ 目录缺失", new_only)
        self.assertNotIn("needle still readable", new_only)

    def test_single_side_and_any_report_unpaired_for_scanned_sides(self) -> None:
        write(self.root / "old/u.js", "needle old unpaired\n")
        write(self.root / "new/u.js", "needle new unpaired\n")
        write(self.root / "unpaired.txt",
              "old/u.js\nnew/u.js\nold/stale.js\nnew/stale.js\n")
        write(self.root / "metadata.json", '{"files":[]}')

        for argv in (("find", "needle", "--ctx", "0"),
                     ("find", "needle", "--new", "--ctx", "0"),
                     ("find", "--any", "needle")):
            out = self.assert_ok(*argv)
            self.assertIn("本次扫描侧有 1 个未配对文件（new/u.js）", out)
            self.assertIn("未可靠配对", out)
            self.assertNotIn("old/u.js", out)
            self.assertIn("文件缺失", out)
            self.assertIn("new/stale.js", out)
            self.assertNotIn("old/stale.js", out)
            self.assertIn("needle new unpaired", out)
            self.assertNotIn("needle old unpaired", out)

        for argv in (("find", "needle", "--old", "--ctx", "0"),
                     ("find", "--any", "needle", "--old")):
            out = self.assert_ok(*argv)
            for text in ("本次扫描侧有 2 个未配对文件", "old/u.js", "new/u.js",
                         "未可靠配对", "needle old unpaired", "needle new unpaired"):
                self.assertIn(text, out)
            self.assertIn("文件缺失", out)
            self.assertIn("new/stale.js", out)
            self.assertIn("old/stale.js", out)

    def test_single_side_and_any_continue_past_unreadable_and_paginate(self) -> None:
        write(self.root / "old/a.js", "needle old locked\n")
        write(self.root / "new/a.js", "needle new locked\n")
        write(self.root / "old/b.js", "needle old readable\n")
        rows = [f"needle row {index:03d} " + "x" * 700 for index in range(1, 91)]
        write(self.root / "new/b.js", "\n".join(rows) + "\n")

        with exclusive_lock(self.root / "new/a.js") as locked:
            if not locked:
                self.skipTest("当前权限环境无法制造不可读文件")
            first = self.assert_ok("find", "needle", "--full", "--ctx", "0", "--page", "1")
            second = self.assert_ok("find", "needle", "--full", "--ctx", "0", "--page", "2")
            self.assertIn("不可读文件 1 个", first)
            self.assertIn("new/a.js", first)
            self.assertIn("new/b.js:1", first)
            self.assertIn("第 1/", first)
            self.assertIn("new/b.js:90", second)
            self.assertIn("第 2/", second)

            default = self.assert_ok("find", "needle", "--ctx", "0")
            self.assertIn("不可读文件 1 个", default)
            self.assertIn("new/b.js:1", default)

            old = self.assert_ok("find", "needle", "--old", "--ctx", "0")
            self.assertIn("不可读文件 1 个", old)
            self.assertIn("old/b.js:1", old)
            self.assertIn("new/b.js:1", old)

            any_new = self.assert_ok("find", "--any", "needle", "--new")
            self.assertIn("不可读文件 1 个", any_new)
            self.assertIn("new/b.js:1", any_new)

            any_old = self.assert_ok("find", "--any", "needle", "--old")
            self.assertIn("不可读文件 1 个", any_old)
            self.assertIn("old/b.js:1", any_old)
            self.assertIn("new/b.js:1", any_old)

            missing_batch = [f"missing-{index}" for index in range(8)]
            any_batches = self.assert_ok(
                "find", "--any", *missing_batch, "needle", "--new")
            self.assertIn("new/b.js:1", any_batches)
            unreadable_lines = [
                line for line in any_batches.splitlines()
                if line.startswith("不可读文件 ")]
            self.assertEqual(len(unreadable_lines), 1, any_batches)
            self.assertIn("不可读文件 1 个", unreadable_lines[0])
            self.assertEqual(unreadable_lines[0].count("new/a.js"), 1)

        with exclusive_lock(self.root / "old/a.js") as locked:
            if not locked:
                self.skipTest("当前权限环境无法制造不可读文件")
            new_only = self.assert_ok("find", "needle", "--new", "--ctx", "0")
            self.assertNotIn("不可读文件", new_only)
            self.assertNotIn("old/a.js", new_only)
            self.assertIn("new/b.js:1", new_only)

            both_old = self.assert_ok("find", "needle", "--old", "--ctx", "0")
            self.assertIn("不可读文件 1 个", both_old)
            self.assertIn("old/a.js", both_old)
            self.assertIn("old/b.js:1", both_old)
            self.assertIn("new/b.js:1", both_old)

    def test_corrupt_metadata_does_not_crash_or_claim_comparison(self) -> None:
        write(self.root / "old/a.js", "needle old\n")
        write(self.root / "new/a.js", "needle new\n")
        write(self.root / "metadata.json", "{broken")

        out = self.assert_ok("find", "needle", "--old", "--new", "--limit", "10")
        self.assertIn("metadata.json 不可读或格式无效", out)
        self.assertIn("? 新 1 | needle new", out)
        self.assertIn("? 旧 1 | needle old", out)
        self.assertFalse(any(line.startswith(("    =", "    +", "    -"))
                             for line in out.splitlines()))

        trace = self.assert_ok("trace", "needle", "--ctx", "0")
        self.assertIn("metadata.json 不可读或格式无效", trace)

        for argv in (("find", "needle", "--ctx", "0"),
                     ("find", "needle", "--new", "--ctx", "0"),
                     ("find", "needle", "--old", "--ctx", "0"),
                     ("find", "--any", "needle")):
            out = self.assert_ok(*argv)
            self.assertIn("metadata.json 不可读或格式无效", out)
            self.assertIn("new/a.js:1", out)
            if "--old" in argv:
                self.assertIn("old/a.js:1", out)
                self.assertIn("needle old", out)
            else:
                self.assertNotIn("old/a.js:1", out)
                self.assertNotIn("needle old", out)

    def test_locate_any_paginates_per_word_and_honors_limit_and_full(self) -> None:
        alpha_rows = [
            f"alpha {index:03d} " + "a" * 650 + " FULL-TAIL"
            for index in range(1, 61)
        ]
        beta_rows = [
            f"beta {index:03d} " + "b" * 650 + " FULL-TAIL"
            for index in range(1, 61)
        ]
        write(self.root / "new/hits.txt", "\n".join(alpha_rows + beta_rows) + "\n")
        full_rows = [
            f"gamma {index} " + "g" * 300 + " FULL-ONLY-TAIL"
            for index in range(1, 8)
        ]
        write(self.root / "new/full.txt", "\n".join(full_rows) + "\n")

        page1 = self.assert_ok(
            "find", "--any", "alpha", "beta", "--around", "300",
            "--limit", "50", "--page", "1")
        self.assertIn("### alpha", page1)
        self.assertIn("### beta", page1)
        self.assertLess(page1.index("### alpha"), page1.index("### beta"))
        self.assertIn("命中第 1 列", page1)
        self.assertIn("第 1/", page1)
        self.assertNotIn("已显示前 0 处", page1)

        next_line = next(
            line for line in page1.splitlines() if line.startswith("看下一页："))
        replay = next_line.removeprefix("看下一页：").split()[2:]
        self.assertEqual(
            replay,
            ["find", "--any", "alpha", "beta", "--around", "300",
             "--limit", "50", "--page", "2"],
        )
        page2_proc = run_q(self.root, *replay)
        self.assertEqual(page2_proc.returncode, 0, page2_proc.stderr)
        page2 = page2_proc.stdout
        self.assertIn("第 2/", page2)
        self.assertIn("new/hits.txt:110（", page2)
        self.assertIn("共 60 处，已显示前 50 处", page2)
        self.assertNotIn("已显示前 0 处", page2)

        default = self.assert_ok("find", "--any", "alpha", "beta", "--around", "10")
        self.assertEqual(default.count("共 60 处，已显示前 5 处"), 2)
        for text in ("new/hits.txt:1（", "new/hits.txt:5（",
                     "new/hits.txt:61（", "new/hits.txt:65（"):
            self.assertIn(text, default)
        for text in ("new/hits.txt:6（", "new/hits.txt:66（"):
            self.assertNotIn(text, default)

        limited_full = self.assert_ok(
            "find", "--any", "alpha", "beta", "--full", "--limit", "2")
        self.assertEqual(limited_full.count("共 60 处，已显示前 2 处"), 2)
        self.assertIn("FULL-TAIL", limited_full)
        self.assertNotIn("…[本行", limited_full)
        for text in ("new/hits.txt:1（", "new/hits.txt:2（",
                     "new/hits.txt:61（", "new/hits.txt:62（"):
            self.assertIn(text, limited_full)
        for text in ("new/hits.txt:3（", "new/hits.txt:63（"):
            self.assertNotIn(text, limited_full)

        full_only = self.assert_ok("find", "--any", "gamma", "--full")
        self.assertIn("显示完整命中行", full_only)
        self.assertIn("共 7 处", full_only)
        self.assertNotIn("已显示前", full_only)
        self.assertNotIn("…[本行", full_only)
        for index in range(1, 8):
            self.assertIn(f"new/full.txt:{index}（", full_only)
        self.assertIn("FULL-ONLY-TAIL", full_only)


if __name__ == "__main__":
    unittest.main()
