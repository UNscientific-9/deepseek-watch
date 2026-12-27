"""tools/judge_query.py trace 的真实临时目录集成测试。"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


QUERY_SOURCE = Path(__file__).resolve().parents[1] / "judge_query.py"
WINDOW_RE = re.compile(r"^\s+(\d+):(\d+)-(\d+)\((全文|截断)\) \[(.*?)\] \| (.*)$")
LEGACY_BASELINE = {
    "zh": {"chars": 1832, "bytes": 3204, "lines": 42},
    "en": {"chars": 2079, "bytes": 3181, "lines": 42},
}


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def normalized(text: str) -> str:
    return text.replace("\r\n", "\n").rstrip("\n")


def file_block(out: str, rel: str) -> list[str]:
    lines = out.splitlines()
    header = f"  {rel}"
    for index, line in enumerate(lines):
        if line != header:
            continue
        block: list[str] = []
        for row in lines[index + 1:]:
            if row.startswith("[") or (row.startswith("  ") and not row.startswith("    ")):
                break
            block.append(row)
        return block
    raise AssertionError(f"找不到文件块 {rel!r}:\n{out}")


class TraceIntegrationTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="judge_trace_")
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)

    def run_q_in(self, root: Path, *argv: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-B", str(QUERY_SOURCE), *argv],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

    def run_q(self, *argv: str) -> subprocess.CompletedProcess[str]:
        return self.run_q_in(self.root, *argv)

    def trace_in(self, root: Path, *argv: str) -> str:
        proc = self.run_q_in(root, "trace", *argv)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def trace(self, *argv: str) -> str:
        return self.trace_in(self.root, *argv)

    def assert_hit_row(self, out: str, rel: str, line_no: int, mark: str = ">") -> None:
        block = file_block(out, rel)
        prefix = f"    {mark} {line_no} "
        self.assertTrue(any(row.startswith(prefix) for row in block),
                        f"{rel}:{line_no} 缺少 {mark} 行:\n" + "\n".join(block))


class TraceIntegrationTests(TraceIntegrationTestBase):
    def test_multi_file_overlap_order_exclusions_and_zero_hits(self) -> None:
        write(
            self.root / "old/a.js",
            "\n".join([
                'const branch = "AlphaOldOne";',
                'const shared = "ALPHA beta together";',
                'const middle = "between old hits";',
                'const tail = "alpha old two";',
                'const beta = "beta old only";',
            ]) + "\n",
        )
        write(
            self.root / "old/b.js",
            "\n".join([
                'const b1 = "beta old b1";',
                'const b2 = "alpha old b2";',
            ]) + "\n",
        )
        write(
            self.root / "new/a.js",
            "\n".join([
                'const branch = "AlphaNewOne";',
                'const shared = "alpha BETA together";',
                'const middle = "between new hits";',
                'const tail = "ALPHA new two";',
                'const beta = "BETA new only";',
            ]) + "\n",
        )
        write(
            self.root / "new/b.js",
            "\n".join([
                'const b1 = "BETA new b1";',
                'const b2 = "Alpha new b2";',
                'const b3 = "beta new b3";',
                'const b4 = "alpha new b4";',
            ]) + "\n",
        )
        write(self.root / "new/chat.page/manifest.json", '{"marker": "officialmarker"}\n')
        write(self.root / "old/manifest.json", '{"marker": "ghostword alpha"}\n')
        write(self.root / "new/manifest.json", '{"marker": "ghostword alpha"}\n')
        write(self.root / "manifest.json", '{"marker": "ghostword alpha"}\n')
        write(self.root / "derived/old/fake.js", 'const x = "ghostword alpha";\n')
        write(self.root / "derived/new/fake.js", 'const x = "ghostword alpha";\n')

        out = self.trace(
            "BETA", "alpha", "ghostword", "officialmarker",
            "--ctx", "2", "--limit", "3",
        )

        positions = [
            out.index("1. BETA"),
            out.index("2. alpha"),
            out.index("3. ghostword"),
            out.index("4. officialmarker"),
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("1. BETA | old 3/3 | new 4/4", out)
        self.assertIn("2. alpha | old 4/4 | new 4/5 隐1(--limit≥5)", out)
        self.assertIn("3. ghostword | old 0/0 | new 0/0", out)
        self.assertIn("4. officialmarker | old 0/0 | new 1/1", out)
        self.assert_hit_row(out, "old/a.js", 2)
        self.assert_hit_row(out, "new/a.js", 2)
        self.assert_hit_row(out, "old/b.js", 1)
        self.assert_hit_row(out, "new/b.js", 1)

        shared_old = 'const shared = "ALPHA beta together";'
        self.assertEqual(out.count(shared_old), 1)
        shared_row = next(line for line in out.splitlines() if shared_old in line)
        self.assertIn("BETA@", shared_row)
        self.assertIn("alpha@", shared_row)
        self.assertLess(shared_row.index("BETA@"), shared_row.index("alpha@"))
        self.assertEqual(out.count('const middle = "between old hits";'), 1)
        self.assertEqual(out.count('const middle = "between new hits";'), 1)

        self.assertIn("  new/chat.page/manifest.json", out)
        self.assert_hit_row(out, "new/chat.page/manifest.json", 1)
        self.assertNotIn("new/manifest.json", out)
        self.assertNotIn("old/manifest.json", out)
        self.assertNotIn("derived/new/fake.js", out)
        self.assertNotIn("derived/old/fake.js", out)
        self.assertNotIn("新增", out)
        self.assertNotIn("删除", out)

    def test_unbalanced_sides_have_independent_budgets_and_hidden_hints(self) -> None:
        write(
            self.root / "old/unbalanced.js",
            "needle old one\nfiller\nneedle old two\n",
        )
        new_lines: list[str] = []
        for index in range(12):
            new_lines.append(f"needle new {index + 1}")
            new_lines.extend(["filler", "filler"])
        write(self.root / "new/unbalanced.js", "\n".join(new_lines) + "\n")

        out = self.trace("needle", "--ctx", "1", "--limit", "2")
        self.assertIn("1. needle | old 2/2 | new 2/12 隐10(--limit≥12)", out)
        self.assert_hit_row(out, "old/unbalanced.js", 1)
        self.assert_hit_row(out, "old/unbalanced.js", 3)
        self.assert_hit_row(out, "new/unbalanced.js", 1)
        self.assert_hit_row(out, "new/unbalanced.js", 4)
        self.assertNotIn("needle new 3", out)

        expanded = self.trace("needle", "--ctx", "0", "--limit", "12")
        self.assertIn("1. needle | old 2/2 | new 12/12", expanded)
        self.assert_hit_row(expanded, "new/unbalanced.js", 34)
        summary_line = next(line for line in expanded.splitlines() if line.startswith("1. needle"))
        self.assertNotIn("隐", summary_line)

    def test_long_line_distant_matches_have_merged_verbatim_windows(self) -> None:
        line = ("a" * 500 + "AlphaToken" + "b" * 1500 + "BetaToken"
                + "c" * 50 + "GammaToken" + "d" * 2000)
        context = "C" * 1200 + "OldContextTail"
        body = line + "\n" + context + "\n"
        write(self.root / "old/long.js", body)
        write(self.root / "new/long.js", body)

        out = self.trace("AlphaToken", "BetaToken", "GammaToken", "--ctx", "1", "--limit", "1")
        self.assertIn("1. AlphaToken | old 1/1 | new 1/1", out)
        self.assertIn("2. BetaToken | old 1/1 | new 1/1", out)
        self.assertIn("3. GammaToken | old 1/1 | new 1/1", out)
        self.assertNotIn(line, out)
        self.assertEqual(out.count("q.py quote"), 1)

        for side in ("old", "new"):
            block = file_block(out, f"{side}/long.js")
            windows = []
            for row in block:
                match = WINDOW_RE.match(row)
                if match and int(match.group(1)) == 1:
                    windows.append(match)
            self.assertEqual(len(windows), 2, "\n".join(block))
            slices = []
            for match in windows:
                start, end = int(match.group(2)), int(match.group(3))
                raw = match.group(6)
                self.assertEqual(raw, line[start - 1:end])
                self.assertIn("(截断)", match.group(0))
                slices.append((start, end, raw))
            self.assertIn("AlphaToken", slices[0][2])
            self.assertNotIn("BetaToken", slices[0][2])
            self.assertIn("BetaToken", slices[1][2])
            self.assertIn("GammaToken", slices[1][2])
            self.assertIn(f"2:1-360(截断,长行{len(context)}字符)", "\n".join(block))

        old_block = file_block(out, "old/long.js")
        for match in (WINDOW_RE.match(row) for row in old_block):
            if not match or int(match.group(1)) != 1:
                continue
            start, end, raw = int(match.group(2)), int(match.group(3)), match.group(6)
            quoted = self.run_q("quote", "old/long.js:1", "--chars", f"{start}-{end}")
            self.assertEqual(quoted.returncode, 0, quoted.stderr)
            self.assertIn(raw, quoted.stdout)

    def test_super_long_word_marks_truncation_and_exposes_full_range(self) -> None:
        word = "Z" * 500
        line = "p" * 200 + word + "q" * 200
        write(self.root / "old/word.js", line + "\n")
        write(self.root / "new/word.js", line + "\n")

        out = self.trace(word, "--ctx", "0", "--limit", "1")
        block = file_block(out, "old/word.js")
        block_text = "\n".join(block)
        self.assertIn("1:201-560(截断)", block_text)
        self.assertIn("超窗截断,完整201-700", block_text)
        self.assertIn(f"(长{len(word)})", out)
        self.assertNotIn(word, out)
        self.assertIn(word[:360], out)
        self.assertIn("old 1/1 | new 1/1", out)

        quoted = self.run_q("quote", "old/word.js:1", "--chars", "201-700")
        self.assertEqual(quoted.returncode, 0, quoted.stderr)
        self.assertIn(word, quoted.stdout)

    def test_ordinary_chinese_and_english_multiword_savings_are_quantified(self) -> None:
        fixtures = {
            "zh": {
                "words": ("登录", "支付", "退款"),
                "app_old": [
                    'const login = "登录入口";',
                    'const pay = "支付按钮";',
                    'const refund = "退款说明";',
                    'const login2 = "旧版登录提示";',
                    'const pay2 = "旧版支付状态";',
                    'const refund2 = "旧版退款流程";',
                ],
                "app_new": [
                    'const login = "新版登录入口";',
                    'const pay = "新版支付按钮";',
                    'const refund = "新版退款说明";',
                    'const login2 = "新版登录提示";',
                    'const pay2 = "新版支付状态";',
                    'const refund2 = "新版退款流程";',
                ],
                "page_old": [
                    'const login3 = "登录弹窗";',
                    'const pay3 = "支付回调";',
                    'const refund3 = "退款结果";',
                ],
                "page_new": [
                    'const login3 = "登录弹窗新";',
                    'const pay3 = "支付回调新";',
                    'const refund3 = "退款结果新";',
                ],
            },
            "en": {
                "words": ("login", "payment", "refund"),
                "app_old": [
                    'const login = "login entry";',
                    'const pay = "payment button";',
                    'const refund = "refund note";',
                    'const login2 = "old login hint";',
                    'const pay2 = "old payment state";',
                    'const refund2 = "old refund flow";',
                ],
                "app_new": [
                    'const login = "new login entry";',
                    'const pay = "new payment button";',
                    'const refund = "new refund note";',
                    'const login2 = "new login hint";',
                    'const pay2 = "new payment state";',
                    'const refund2 = "new refund flow";',
                ],
                "page_old": [
                    'const login3 = "login modal";',
                    'const pay3 = "payment callback";',
                    'const refund3 = "refund result";',
                ],
                "page_new": [
                    'const login3 = "new login modal";',
                    'const pay3 = "new payment callback";',
                    'const refund3 = "new refund result";',
                ],
            },
        }
        for language, fixture in fixtures.items():
            with self.subTest(language=language):
                root = self.root / language
                write(root / "old/app.js", "\n".join(fixture["app_old"]) + "\n")
                write(root / "new/app.js", "\n".join(fixture["app_new"]) + "\n")
                write(root / "old/page.js", "\n".join(fixture["page_old"]) + "\n")
                write(root / "new/page.js", "\n".join(fixture["page_new"]) + "\n")
                out = normalized(self.trace_in(root, *fixture["words"], "--ctx", "2", "--limit", "5"))
                first_word = fixture["words"][0]
                self.assertIn(f"1. {first_word} | old 3/3 | new 3/3", out)
                self.assertEqual(out.count("old/app.js"), 1)
                self.assertEqual(out.count("new/page.js"), 1)
                self.assertEqual(out.count("q.py quote"), 1)

                legacy = LEGACY_BASELINE[language]
                chars = len(out)
                byte_count = len(out.encode("utf-8"))
                lines = len(out.splitlines())
                self.assertGreaterEqual(legacy["chars"] - chars, int(legacy["chars"] * 0.30))
                self.assertGreaterEqual(legacy["bytes"] - byte_count, int(legacy["bytes"] * 0.45))
                self.assertLessEqual(lines, legacy["lines"] - 8)

    def test_missing_file_and_missing_side_are_explicit(self) -> None:
        write(self.root / "old/other.js", "unrelated\n")
        write(self.root / "new/only-new.js", "orphantoken appears here\n")
        out = self.trace("orphantoken", "--ctx", "0")
        self.assertIn("1. orphantoken | old 0/0 | new 1/1", out)
        self.assertIn("[old/] 0命中", out)
        self.assertIn("[new/]", out)
        self.assert_hit_row(out, "new/only-new.js", 1)
        self.assertNotIn("新增", out)
        self.assertNotIn("删除", out)

        missing_side = self.root / "missing-side"
        write(missing_side / "new/only-new.js", "missingtoken appears here\n")
        proc = self.run_q_in(missing_side, "trace", "missingtoken", "--ctx", "0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("old/缺", proc.stdout)
        self.assertIn("1. missingtoken | old 缺 | new 1/1", proc.stdout)
        self.assertIn("[old/] 缺", proc.stdout)
        self.assert_hit_row(proc.stdout, "new/only-new.js", 1)
        self.assertNotIn("新增", proc.stdout)
        self.assertNotIn("删除", proc.stdout)

    def test_cross_page_output_replays_full_trace_command(self) -> None:
        words = [f"token{name}" for name in ("zero", "one", "two", "three", "four", "five")]
        lines: list[str] = []
        for word in words:
            for hit_index in range(6):
                lines.append(f"{word} row {hit_index} " + "x" * 280)
                lines.extend(["context " + "y" * 280 for _ in range(5)])
        body = "\n".join(lines) + "\n"
        write(self.root / "old/big.js", body)
        write(self.root / "new/big.js", body)

        argv = ["trace", *words, "--ctx", "2", "--limit", "6"]
        first = self.run_q(*argv)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("第 1/", first.stdout)
        self.assertIn("1. tokenzero | old 6/6 | new 6/6", first.stdout)
        match = re.search(r"看下一页：(.+?) --page (\d+)", first.stdout)
        self.assertIsNotNone(match, first.stdout[-500:])
        replay = shlex.split(match.group(1))[2:]
        page = int(match.group(2))
        self.assertEqual(replay, argv)
        self.assertEqual(page, 2)

        second = self.run_q(*replay, "--page", str(page))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("第 2/", second.stdout)
        self.assertNotEqual(second.stdout, first.stdout)

        beyond = self.run_q(*argv, "--page", "999")
        self.assertNotEqual(beyond.returncode, 0)
        self.assertIn("超出范围", beyond.stderr)

    def test_help_guide_and_single_file_copy_stay_in_sync(self) -> None:
        help_proc = self.run_q("trace", "--help")
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        for text in ("--ctx", "--limit", "--page", "默认 4", "默认 5",
                     "不区分大小写", "manifest.json", "derived/", "分窗", "截断"):
            self.assertIn(text, help_proc.stdout)
        main_help = self.run_q("--help")
        self.assertEqual(main_help.returncode, 0, main_help.stderr)
        command_lines = [line.strip() for line in main_help.stdout.splitlines()]
        self.assertTrue(any(line.startswith("trace ") for line in command_lines))
        guide = self.run_q("guide")
        self.assertEqual(guide.returncode, 0, guide.stderr)
        self.assertIn("q.py trace 词1 词2 [--ctx 4] [--limit 5] [--page 1]", guide.stdout)

        write(self.root / "old/a.txt", "singlefiletoken old\n")
        write(self.root / "new/a.txt", "singlefiletoken new\n")
        copied = self.root / "tools" / "q.py"
        copied.parent.mkdir(parents=True, exist_ok=True)
        copied.write_text(QUERY_SOURCE.read_text(encoding="utf-8"), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-B", "tools/q.py", "trace", "singlefiletoken", "--ctx", "0"],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_hit_row(proc.stdout, "old/a.txt", 1)
        self.assert_hit_row(proc.stdout, "new/a.txt", 1)
        self.assertNotIn("old/a.txt:", proc.stdout)

    def test_negative_ctx_or_limit_is_rejected(self) -> None:
        write(self.root / "new/a.txt", "token\n")
        for flag in ("--ctx", "--limit"):
            with self.subTest(flag=flag):
                proc = self.run_q("trace", "token", flag, "-1")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("不能小于 0", proc.stderr)


if __name__ == "__main__":
    unittest.main()
