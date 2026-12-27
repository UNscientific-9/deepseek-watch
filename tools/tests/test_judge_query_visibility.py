"""长文案可见性与原文可达性的本地集成测试（真实文件 + 真实 CLI，不 mock）。"""

from __future__ import annotations

import difflib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import unittest
from pathlib import Path

from tools import judge_query as q
from tools.tests.support import cleanup, temp_dir


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def unified(old: str, new: str, name: str) -> list[str]:
    return list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"old/{name}", tofile=f"new/{name}", lineterm="",
    ))


def section(text: str, title: str) -> str:
    start = text.find(title)
    if start < 0:
        return ""
    rest = text[start:]
    next_header = rest.find("\n## ", 1)
    return rest if next_header < 0 else rest[:next_header]


class VisibilityTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("judge_query_visibility_")
        self.addCleanup(cleanup, self.root)
        source = Path(__file__).resolve().parents[2] / "tools" / "judge_query.py"
        destination = self.root / "tools" / "q.py"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")

    def run_q(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-B", "tools/q.py", *args],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8", env=env,
        )

    def printed_commands(self, text: str) -> list[str]:
        arg = r"(?:'[^']*'|\"[^\"]*\"|[^\s\]）]+)"
        patterns = (
            rf"python3 tools/q\.py quote {arg}",
            r"python3 tools/q\.py get H\d+ --changes-only",
            rf"python3 tools/q\.py find {arg} --full",
            rf"python3 tools/q\.py strings --file {arg} --all",
            r"python3 tools/q\.py digest --full(?: --page \d+)?",
        )
        commands: list[str] = []
        for pattern in patterns:
            commands.extend(re.findall(pattern, text))
        return list(dict.fromkeys(commands))

    def run_printed_command(self, command: str) -> subprocess.CompletedProcess:
        tokens = shlex.split(command)
        self.assertEqual(tokens[:2], ["python3", "tools/q.py"], command)
        return self.run_q(*tokens[2:])


class StringsByFileVisibilityTests(VisibilityTestBase):
    def build_two_long_strings(self) -> tuple[str, str]:
        prefix = "甲" * 180
        first = prefix + "乙" + "尾部一"
        second = prefix + "丙" + "尾部二"
        old = 'var a = "旧一";\nvar b = "旧二";\n'
        new = f'var a = "{first}";\nvar b = "{second}";\n'
        write(self.root / "old" / "a.js", old)
        write(self.root / "new" / "a.js", new)
        write(self.root / "full.diff", "\n".join(unified(old, new, "a.js")) + "\n")
        return first, second

    def test_by_file_all_shows_full_strings_instead_of_silent_180_clip(self) -> None:
        first, second = self.build_two_long_strings()
        proc = self.run_q("strings", "--by-file", "--all")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("  + " + first, proc.stdout)
        self.assertIn("  + " + second, proc.stdout)
        self.assertNotIn("省略第", proc.stdout)
        self.assertNotIn("--page", proc.stdout)

    def test_by_file_preview_marks_omission_and_quote_reaches_full_text(self) -> None:
        first, second = self.build_two_long_strings()
        proc = self.run_q("strings", "--by-file")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertNotIn(first, out)
        self.assertNotIn(second, out)
        self.assertIn("共 184 字", out)
        self.assertIn("省略第", out)
        self.assertIn("第 181 字起不同", out)
        self.assertIn("仅定位，非变化结论", out)
        quote_commands = [command for command in self.printed_commands(out)
                          if " quote " in command]
        self.assertGreaterEqual(len(quote_commands), 2, out)
        quoted = ""
        for command in quote_commands:
            quote = self.run_printed_command(command)
            self.assertEqual(quote.returncode, 0, quote.stderr)
            quoted += quote.stdout
        self.assertIn(first, quoted)
        self.assertIn(second, quoted)
        self.assertLess(len(out), q.OUTPUT_LIMIT)

    def test_by_file_cap_stays_bounded_and_file_all_reveals_remainder(self) -> None:
        prefix = "A" * 180
        values = [prefix + chr(ord("B") + index) + "Z" * 300 for index in range(10)]
        old_lines = [f'var s{index:02d} = "old{index:02d}";' for index in range(10)]
        new_lines = [f'var s{index:02d} = "{value}";' for index, value in enumerate(values)]
        old, new = "\n".join(old_lines), "\n".join(new_lines)
        write(self.root / "old" / "a.js", old + "\n")
        write(self.root / "new" / "a.js", new + "\n")
        write(self.root / "full.diff", "\n".join(unified(old, new, "a.js")) + "\n")

        proc = self.run_q("strings", "--by-file")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertIn("省略第", out)
        self.assertIn("第 181 字起不同", out)
        self.assertIn("仅定位，非变化结论", out)
        self.assertIn("还有新增 2 / 删除 2 条", out)
        self.assertIn("python3 tools/q.py strings --file new/a.js --all", out)
        self.assertNotIn(values[8], out)
        self.assertNotIn(values[9], out)
        self.assertLess(len(out), q.OUTPUT_LIMIT)

        file_all = next(command for command in self.printed_commands(out)
                        if " strings --file " in command)
        full = self.run_printed_command(file_all)
        self.assertEqual(full.returncode, 0, full.stderr)
        for value in values:
            self.assertIn(value, full.stdout)
        self.assertNotIn("省略第", full.stdout)

    def test_missing_source_falls_back_to_get_hunk_full_text(self) -> None:
        value = "甲" * 180 + "乙" + "尾" * 80
        old = 'var a = "旧";\n'
        new = f'var a = "{value}";\n'
        write(self.root / "full.diff", "\n".join(unified(old, new, "a.js")) + "\n")

        proc = self.run_q("strings", "--by-file")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        commands = [command for command in self.printed_commands(proc.stdout)
                    if " get H1 --changes-only" in command]
        self.assertEqual(len(commands), 1, proc.stdout)
        hunk = self.run_printed_command(commands[0])
        self.assertEqual(hunk.returncode, 0, hunk.stderr)
        self.assertIn(value, hunk.stdout)


class DigestPreviewVisibilityTests(VisibilityTestBase):
    def test_rare_value_edits_are_locatable_among_repeated_key_additions(self) -> None:
        chunks = []
        for i in range(85):
            old = 'deleteAccountRefund: "old balance wording",'
            new = old.replace("old", "revised") if i in (18, 83) else old
            new += '\ndeleteAccountApiDisabled: "access disabled",'
            name = f"chat.page/lang/{i}.js"
            write(self.root / "old" / name, old)
            write(self.root / "new" / name, new)
            chunks.extend(unified(old, new, name))
        (self.root / "full.diff").write_text("\n".join(chunks) + "\n", encoding="utf8")
        result = self.run_q("digest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("旧行和新行都有此键 2 处（H19,H84）", result.stdout)
        self.assertIn("deleteAccountApiDisabled", result.stdout)

    def build_workspace(self) -> tuple[str, str]:
        prefix = "文" * 180
        first = prefix + "甲" + "后" * 317
        second = prefix + "乙" + "后" * 317
        filler = [f"// filler {index:03d} " + "x" * 1000 for index in range(55)]
        new_lines = filler + [
            f'revokeAddedKey: "{first}",',
            f'revokeAddedOther: "{second}",',
            'revokeAddedNewKey: "新增短提示",',
            f'derivedLongOne: "{first}",',
            f'derivedLongTwo: "{second}",',
        ]
        old = "var old = 1;\n"
        new = "\n".join(new_lines) + "\n"
        write(self.root / "old" / "task" / "a.js", old)
        write(self.root / "new" / "task" / "a.js", new)
        write(self.root / "full.diff",
              "\n".join(unified(old, new, "task/a.js")) + "\n")
        old_entries = {
            "revokeAddedKey": ["旧一"],
            "revokeAddedOther": ["旧二"],
        }
        new_entries = {
            "revokeAddedKey": [first],
            "revokeAddedOther": [second],
            "revokeAddedNewKey": ["新增短提示"],
            "derivedLongOne": [first],
            "derivedLongTwo": [second],
        }
        old_strings = ["旧短句"]
        new_strings = ["旧短句", first, second, "新增短提示"]
        write(self.root / "derived" / "old" / "task" / "bundle_facts.json", json.dumps({
            "bundle": {
                "i18n_keys": list(old_entries),
                "api_paths": [],
                "i18n_language_entries": old_entries,
                "string_literals": old_strings,
            },
        }, ensure_ascii=False))
        write(self.root / "derived" / "new" / "task" / "bundle_facts.json", json.dumps({
            "bundle": {
                "i18n_keys": list(new_entries),
                "api_paths": [],
                "i18n_language_entries": new_entries,
                "string_literals": new_strings,
            },
        }, ensure_ascii=False))
        return first, second

    def test_digest_preview_surfaces_char_181_difference_and_full_text_hint(self) -> None:
        first, second = self.build_workspace()
        proc = self.run_q("digest")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertNotIn(first, out)
        self.assertNotIn(second, out)
        self.assertIn("共 498 字", out)
        self.assertIn("省略第", out)
        self.assertIn("第 181 字起不同", out)
        self.assertIn("仅定位，非变化结论", out)
        self.assertIn("不代表 full.diff 多处有变化", out)
        self.assertIn("不能当业务结论", out)
        self.assertIn("甲", out)
        self.assertIn("乙", out)
        candidate_lines = [
            line for line in out.splitlines()
            if line.startswith("- revokeAddedKey：")
            or line.startswith("- revokeAddedOther：")
        ]
        self.assertEqual(len(candidate_lines), 2, out)
        self.assertNotEqual(candidate_lines[0], candidate_lines[1])
        self.assertTrue(all("第 181 字起不同" in line for line in candidate_lines))
        self.assertTrue(all("python3 tools/q.py quote new/task/a.js:" in line
                            for line in candidate_lines))

        derived = section(out, "## 派生事实")
        self.assertIn("derivedLongOne", derived)
        self.assertIn("第 181 字起不同", derived)
        self.assertIn("python3 tools/q.py find derivedLongOne --full", derived)
        self.assertLess(len(out), q.OUTPUT_LIMIT)

        commands = self.printed_commands(out)
        self.assertTrue(any(" quote " in command for command in commands), commands)
        self.assertTrue(any(" find derivedLongOne --full" in command for command in commands), commands)
        self.assertTrue(any(" strings --file task --all" in command for command in commands), commands)
        self.assertTrue(any(" digest --full" in command for command in commands), commands)
        outputs: dict[str, str] = {}
        for command in commands:
            result = self.run_printed_command(command)
            self.assertEqual(result.returncode, 0, f"{command}\n{result.stderr}")
            outputs[command] = result.stdout
        quoted = "\n".join(text for command, text in outputs.items() if " quote " in command)
        self.assertTrue(first in quoted or second in quoted)
        found = "\n".join(text for command, text in outputs.items() if " find " in command)
        self.assertIn(first, found)
        strings_out = "\n".join(text for command, text in outputs.items()
                                if " strings --file " in command)
        self.assertIn(first, strings_out)
        self.assertIn(second, strings_out)


class DigestMissingSourceFallbackTests(VisibilityTestBase):
    def test_digest_candidate_falls_back_to_get_hunk_full_text(self) -> None:
        value = "甲" * 180 + "乙" + "尾" * 80
        old = "var old = 1;\n"
        new = f'revokeAddedKey: "{value}",\n'
        (self.root / "new").mkdir()
        write(self.root / "full.diff", "\n".join(unified(old, new, "a.js")) + "\n")

        proc = self.run_q("digest")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        commands = [command for command in self.printed_commands(proc.stdout)
                    if " get H1 --changes-only" in command]
        self.assertTrue(commands, proc.stdout)
        hunk = self.run_printed_command(commands[0])
        self.assertEqual(hunk.returncode, 0, hunk.stderr)
        self.assertIn(value, hunk.stdout)


class DigestCandidateOverflowTests(VisibilityTestBase):
    def build_workspace(self, count: int = 35) -> None:
        filler = [f"// filler {index:03d} " + "x" * 1000 for index in range(55)]
        candidates = [
            f'revokeSignalKey{index:02d}: "候选文案 {index:02d}",'
            for index in range(count)
        ]
        old = "var old = 1;\n"
        new = "\n".join(filler + candidates) + "\n"
        write(self.root / "old" / "a.js", old)
        write(self.root / "new" / "a.js", new)
        write(self.root / "full.diff", "\n".join(unified(old, new, "a.js")) + "\n")

    def test_over_30_candidates_report_remainder_and_digest_full_lists_all(self) -> None:
        self.build_workspace()
        compact = self.run_q("digest")
        self.assertEqual(compact.returncode, 0, compact.stderr)
        compact_keys = section(compact.stdout, "## 新增高信号键名")
        self.assertIn("revokeSignalKey00", compact_keys)
        self.assertIn("revokeSignalKey29", compact_keys)
        self.assertNotIn("revokeSignalKey30", compact_keys)
        self.assertNotIn("revokeSignalKey34", compact_keys)
        self.assertIn("共 35 个高信号候选键名，只列前 30 个", compact_keys)
        self.assertIn("其余 5 个用 python3 tools/q.py digest --full 查看", compact_keys)
        self.assertLess(len(compact.stdout), q.OUTPUT_LIMIT)

        full = self.run_q("digest", "--full")
        self.assertEqual(full.returncode, 0, full.stderr)
        full_keys = section(full.stdout, "## 新增高信号键名")
        listed = [
            line for line in full_keys.splitlines()
            if line.startswith("- revokeSignalKey")
        ]
        self.assertEqual(len(listed), 35, full_keys)
        self.assertIn("revokeSignalKey34", full_keys)
        self.assertNotIn("其余 5 个用", full_keys)
        self.assertNotIn("只列前 30 个", full_keys)

    def test_digest_full_pagination_keeps_full_and_reaches_all_candidates(self) -> None:
        self.build_workspace(count=200)
        compact = self.run_q("digest")
        self.assertEqual(compact.returncode, 0, compact.stderr)
        self.assertIn("其余 170 个用 python3 tools/q.py digest --full 查看", compact.stdout)
        self.assertNotIn("revokeSignalKey199", compact.stdout)
        self.assertLess(len(compact.stdout.encode("utf-8")), q.OUTPUT_LIMIT)

        first = self.run_q("digest", "--full")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("看下一页：python3 tools/q.py digest --full --page 2", first.stdout)
        self.assertNotIn("看下一页：python3 tools/q.py digest --page 2", first.stdout)

        pages = [first.stdout]
        current = first
        seen = {1}
        while True:
            match = re.search(
                r"看下一页：(python3 tools/q\.py .+?) --page (\d+)", current.stdout)
            if not match:
                break
            page = int(match.group(2))
            self.assertNotIn(page, seen)
            seen.add(page)
            current = self.run_printed_command(f"{match.group(1)} --page {page}")
            self.assertEqual(current.returncode, 0, current.stderr)
            pages.append(current.stdout)
            self.assertLess(len(seen), 20)

        self.assertGreaterEqual(len(pages), 2)
        combined = "\n".join(pages)
        listed = [line for line in combined.splitlines()
                  if line.startswith("- revokeSignalKey")]
        self.assertEqual(len(listed), 200)
        self.assertIn("- revokeSignalKey30：", combined)
        self.assertIn("- revokeSignalKey199：", combined)
        self.assertNotIn("只列前 30 个", combined)
        self.assertNotIn("其余 170 个用", combined)

    def test_digest_subcommands_never_paginate_before_final_output(self) -> None:
        chunks: list[str] = []
        expected: set[str] = set()
        for file_index in range(24):
            name = f"f{file_index:02d}-" + "x" * 48 + ".js"
            old_lines = [f'var k{index} = "old";' for index in range(8)]
            new_lines = []
            for index in range(8):
                marker = f"UNIQUE-END-{file_index:02d}-{index}"
                expected.add(marker)
                new_lines.append(
                    f'var k{index} = "f{file_index:02d}s{index}-'
                    + "x" * 500 + f'-{marker}";'
                )
            old_text = "\n".join(old_lines) + "\n"
            new_text = "\n".join(new_lines) + "\n"
            write(self.root / "old" / name, old_text)
            write(self.root / "new" / name, new_text)
            chunks.extend(unified(old_text, new_text, name))
        write(self.root / "full.diff", "\n".join(chunks) + "\n")

        first = self.run_q("digest")
        self.assertEqual(first.returncode, 0, first.stderr)
        pages = [first.stdout]
        current = first
        seen = {1}
        while True:
            match = re.search(
                r"看下一页：(python3 tools/q\.py .+?) --page (\d+)", current.stdout)
            if not match:
                break
            page = int(match.group(2))
            self.assertNotIn(page, seen)
            seen.add(page)
            current = self.run_printed_command(f"{match.group(1)} --page {page}")
            self.assertEqual(current.returncode, 0, current.stderr)
            pages.append(current.stdout)
            self.assertLess(len(seen), 20)

        self.assertGreaterEqual(len(pages), 2)
        combined = "\n".join(pages)
        self.assertEqual(combined.count("—— 第 "), len(pages))
        self.assertNotIn("python3 tools/q.py --page", combined)
        self.assertEqual([marker for marker in sorted(expected) if marker not in combined], [])


class PreviewGroupTests(unittest.TestCase):
    def test_same_prefix_long_strings_scale_and_mark_difference(self) -> None:
        prefix = "甲" * 180
        values = [prefix + chr(0x4E00 + index) + "尾" * 200 for index in range(1000)]
        hints = [f"python3 tools/q.py quote new/a.js:{index + 1}"
                 for index in range(len(values))]

        started = time.perf_counter()
        rendered = q._render_preview_group(values, limit=120, hints=hints)
        elapsed = time.perf_counter() - started

        self.assertEqual(len(rendered), len(values))
        self.assertLess(elapsed, 3.0)
        for value, hint, preview in zip(values, hints, rendered):
            self.assertNotIn(value, preview)
            self.assertLess(len(preview), 600)
            self.assertIn("同组预览第 181 字起不同（仅定位，非变化结论）", preview)
            self.assertIn(f"全文：{hint}", preview)

    def test_identical_long_strings_do_not_claim_difference(self) -> None:
        value = "同" * 300
        rendered = q._render_preview_group(
            [value, value], limit=120, hints=["全文A", "全文B"])
        for hint, preview in zip(["全文A", "全文B"], rendered):
            self.assertIn("省略第", preview)
            self.assertNotIn("字起不同", preview)
            self.assertIn(f"全文：{hint}", preview)

    def test_prefix_extension_keeps_peer_difference_visible(self) -> None:
        base = "甲" * 180
        prefix_value = base + "乙" * 100
        extended = prefix_value + "尾"
        other = base + "丙" * 100
        rendered = q._render_preview_group(
            [prefix_value, extended, other], limit=120)
        self.assertTrue(
            all("第 181 字起不同" in preview for preview in rendered), rendered)

    def test_diff_window_preserves_suffix_when_tail_overlaps_window(self) -> None:
        for length in (121, 130, 139, 140, 240):
            with self.subTest(length=length):
                fill = "中" * (length - 82)
                values = ["甲" * 80 + "乙" + fill + "终",
                          "甲" * 80 + "丙" + fill + "尾"]
                rendered = q._render_preview_group(values, limit=120)
                self.assertTrue(rendered[0].endswith("终"), rendered[0])
                self.assertTrue(rendered[1].endswith("尾"), rendered[1])
                self.assertIn("第 81 字起不同", rendered[0])


if __name__ == "__main__":
    unittest.main()
