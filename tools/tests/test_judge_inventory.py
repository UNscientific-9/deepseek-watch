"""tools/judge_query.py strings --sides 的真实临时目录集成测试。"""

from __future__ import annotations

import difflib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.tests.support import cleanup, temp_dir  # noqa: E402
from tools.tests.test_judge_missing_evidence import exclusive_lock  # noqa: E402


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def unified(old: str, new: str, name: str) -> list[str]:
    return list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"old/{name}", tofile=f"new/{name}", lineterm="",
    ))


class InventoryStringsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("judge_inventory_")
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

    def test_sides_global_set_diff_covers_unpaired_and_excludes_non_official_views(self) -> None:
        write(self.root / "old" / "a.js",
              'const oldOnly = "仅旧";\nconst moved = "移动串";\nconst same = "旧同名";\n')
        write(self.root / "new" / "a.js",
              'const newOnly = "仅新";\nconst moved = "移动串";\nconst same = "新同名";\n')
        write(self.root / "old" / "unpaired_old.js", 'const clue = "仅旧未配对";\n')
        write(self.root / "new" / "unpaired_new.js", 'const clue = "仅新未配对";\n')
        write(self.root / "unpaired.txt", "old/unpaired_old.js\nnew/unpaired_new.js\n")
        write(self.root / "old" / "task" / "manifest.json", '{"label":"任务旧"}\n')
        write(self.root / "new" / "task" / "manifest.json", '{"label":"任务新"}\n')
        write(self.root / "old" / "manifest.json", '{"label":"采集旧"}\n')
        write(self.root / "new" / "manifest.json", '{"label":"采集新"}\n')
        write(self.root / "derived" / "old" / "task" / "x.js", 'const x = "派生旧";\n')
        write(self.root / "derived" / "new" / "task" / "x.js", 'const x = "派生新";\n')

        out = self.assert_q_ok("strings", "--sides", "--top", "100")
        self.assertIn("仅旧侧检出（4 条；不能判为删除）", out)
        self.assertIn("仅新侧检出（4 条；不能判为新增）", out)
        for text in ("仅旧", "旧同名", "仅旧未配对", "任务旧",
                     "仅新", "新同名", "仅新未配对", "任务新"):
            self.assertIn(text, out)
        for text in ("移动串", "派生旧", "派生新", "采集旧", "采集新"):
            self.assertNotIn(text, out)
        self.assertIn("old/unpaired_old.js:1", out)
        self.assertIn("new/unpaired_new.js:1", out)
        self.assertIn("old/task/manifest.json:1", out)
        self.assertIn("new/task/manifest.json:1", out)
        self.assertIn("不能据此判为新增、删除或业务变化", out)
        quoted = self.assert_q_ok("quote", "old/unpaired_old.js:1")
        self.assertIn("仅旧未配对", quoted)

    def test_sides_reports_declared_gaps_and_keeps_readable_material(self) -> None:
        write(self.root / "old" / "a.js", 'const oldReadable = "旧侧仍可读";\n')
        write(self.root / "new" / "a.js", 'const newReadable = "新侧仍可读";\n')
        write(self.root / "new" / "partial.js", 'const partial = "仅新侧文件仍可读";\n')
        write(self.root / "metadata.json", json.dumps({
            "files": [
                {"origin": "official", "old_name": "gone.js", "new_name": "gone.js"},
                {"origin": "official", "old_name": "partial.js", "new_name": "partial.js"},
            ],
        }, ensure_ascii=False))

        out = self.assert_q_ok("strings", "--sides", "--top", "100")
        self.assertIn("已声明官网配对缺文件 2 对", out)
        self.assertIn("全缺（两侧均缺） 1 对", out)
        self.assertIn("old/gone.js ↔ new/gone.js", out)
        self.assertIn("部分缺（仅缺旧侧） 1 对", out)
        self.assertIn("old/partial.js ↔ new/partial.js", out)
        self.assertIn("缺失侧不能按 0 命中或确定比较解释；其余可读材料照常列出", out)
        self.assertIn("仅旧侧检出（1 条；不能判为删除）", out)
        self.assertIn("仅新侧检出（2 条；不能判为新增）", out)
        for text in ("旧侧仍可读", "新侧仍可读", "仅新侧文件仍可读",
                     "old/a.js:1", "new/a.js:1", "new/partial.js:1"):
            self.assertIn(text, out)
        self.assertIn("可读文件", out)
        self.assertNotIn("全部文件", out)

    def test_sides_bad_metadata_reports_scope_gap_and_keeps_readable_material(self) -> None:
        write(self.root / "old" / "a.js", 'const oldReadable = "旧侧仍可读";\n')
        write(self.root / "new" / "a.js", 'const newReadable = "新侧仍可读";\n')
        write(self.root / "metadata.json", "{broken")

        out = self.assert_q_ok("strings", "--sides", "--top", "100")
        self.assertIn("范围缺口：metadata.json 不可读或格式无效", out)
        self.assertIn("配对与缺证范围无法完整确认", out)
        for text in ("旧侧仍可读", "新侧仍可读", "old/a.js:1", "new/a.js:1"):
            self.assertIn(text, out)
        self.assertIn("可读文件", out)
        self.assertNotIn("全部文件", out)

    def test_sides_unreadable_unpaired_list_keeps_readable_material(self) -> None:
        write(self.root / "old" / "a.js", 'const oldReadable = "旧侧仍可读";\n')
        write(self.root / "new" / "a.js", 'const newReadable = "新侧仍可读";\n')
        write(self.root / "unpaired.txt", "old/a.js\n")

        with exclusive_lock(self.root / "unpaired.txt") as locked:
            if not locked:
                self.skipTest("当前权限环境无法制造不可读文件")
            out = self.assert_q_ok("strings", "--sides", "--top", "100")
        self.assertIn("范围缺口：unpaired.txt 不可读", out)
        for text in ("旧侧仍可读", "新侧仍可读", "old/a.js:1", "new/a.js:1"):
            self.assertIn(text, out)
        self.assertIn("可读文件", out)
        self.assertNotIn("全部文件", out)

    def test_sides_unreadable_source_file_continues_and_reports_scope(self) -> None:
        write(self.root / "old" / "a.js", 'const locked = "不可读旧串";\n')
        write(self.root / "old" / "b.js", 'const oldReadable = "旧侧可读";\n')
        write(self.root / "new" / "a.js", 'const newReadable = "新侧可读";\n')
        write(self.root / "metadata.json", json.dumps({
            "files": [
                {"origin": "official", "old_name": "a.js", "new_name": "a.js"},
            ],
        }, ensure_ascii=False))

        with exclusive_lock(self.root / "old" / "a.js") as locked:
            if not locked:
                self.skipTest("当前权限环境无法制造不可读文件")
            out = self.assert_q_ok("strings", "--sides", "--top", "100")
        self.assertIn("不可读文件 1 个", out)
        self.assertIn("old/a.js", out)
        self.assertIn("不可读范围不能按 0 命中或确定比较解释；其余可读材料照常列出", out)
        self.assertIn("仅旧侧检出（1 条；不能判为删除）", out)
        self.assertIn("仅新侧检出（1 条；不能判为新增）", out)
        for text in ("旧侧可读", "新侧可读", "old/b.js:1", "new/a.js:1"):
            self.assertIn(text, out)
        self.assertNotIn("不可读旧串", out)
        self.assertIn("可读文件", out)
        self.assertNotIn("全部文件", out)

    def test_sides_filters_zh_grep_and_invalid_regex_literal(self) -> None:
        write(self.root / "old" / "a.js",
              'const a = "下载旧";\nconst b = "其他旧";\nconst c = "target[1";\nconst d = "english clue";\n')
        write(self.root / "new" / "a.js",
              'const a = "下载新";\nconst b = "其他新";\nconst c = "target[2";\nconst d = "other clue";\n')

        out = self.assert_q_ok("strings", "--sides", "--grep", "下载", "--zh", "--top", "10")
        self.assertIn("仅旧侧检出（1 条", out)
        self.assertIn("仅新侧检出（1 条", out)
        self.assertIn("下载旧", out)
        self.assertIn("下载新", out)
        for text in ("其他旧", "其他新", "target[1", "target[2", "english clue", "other clue"):
            self.assertNotIn(text, out)

        literal = self.assert_q_ok("strings", "--sides", "--grep", "target[", "--top", "10")
        self.assertIn("正则无效，已按字面量搜索", literal)
        self.assertIn("target[1", literal)
        self.assertIn("target[2", literal)

    def test_top_remainder_and_existing_pagination_reach_all_items(self) -> None:
        values = ["条目" + chr(0x4E00 + index) + "甲" * 80 for index in range(220)]
        write(self.root / "old" / "many.js",
              "\n".join(f'const s{index:03d} = "{value}";'
                        for index, value in enumerate(values, 1)) + "\n")
        write(self.root / "new" / "anchor.js", 'const anchor = "锚";\n')

        capped = self.assert_q_ok("strings", "--sides", "--grep", "条目", "--zh", "--top", "2")
        self.assertIn("仅旧侧检出（220 条", capped)
        self.assertIn("还有 218 条未列", capped)
        self.assertIn("把 --top 调到 220 后用 --page 翻页取全量", capped)
        self.assertNotIn(values[2], capped)

        first = self.assert_q_ok(
            "strings", "--sides", "--grep", "条目", "--zh", "--top", "220", "--page", "1")
        self.assertIn("第 1/", first)
        self.assertIn("看下一页", first)
        next_hint = next(line for line in first.splitlines() if line.startswith("看下一页："))
        for flag in ("strings --sides", "--grep", "--zh", "--top 220", "--page 2"):
            self.assertIn(flag, next_hint)
        second = self.assert_q_ok(
            "strings", "--sides", "--grep", "条目", "--zh", "--top", "220", "--page", "2")
        self.assertIn("第 2/", second)
        combined = first + second
        self.assertIn(values[0], combined)
        self.assertIn(values[-1], combined)

    def test_missing_side_is_explicit_and_never_claims_added_or_deleted(self) -> None:
        write(self.root / "new" / "a.js", 'const onlyNew = "只有新侧";\n')

        out = self.assert_q_ok("strings", "--sides")
        self.assertIn("缺侧：old/ 不存在", out)
        self.assertIn("无法形成双侧集合差", out)
        self.assertIn("仅新侧检出（1 条；不能判为新增）", out)
        self.assertIn("new/a.js:1", out)
        self.assertIn("只有新侧", out)
        self.assertIn("不能据此判新增或删除", out)

        (self.root / "old").mkdir()
        empty = self.assert_q_ok("strings", "--sides")
        self.assertIn("缺侧：old/ 没有文件", empty)
        self.assertIn("无法形成双侧集合差", empty)

    def test_real_long_line_is_clipped_and_quote_recovers_full_value(self) -> None:
        value = "长串起点" + "甲" * 600 + "长串终点"
        write(self.root / "old" / "big.js", f'const marker = "{value}";' + "x" * 60_000 + "\n")
        write(self.root / "new" / "anchor.js", 'const anchor = "锚";\n')

        out = self.assert_q_ok("strings", "--sides", "--grep", "长串起点", "--top", "10")
        self.assertNotIn(value, out)
        self.assertIn("省略第", out)
        self.assertIn("old/big.js:1", out)
        self.assertIn("python3 tools/q.py quote old/big.js:1", out)
        self.assertIn("长串起点", out)
        self.assertIn("长串终点", out)
        self.assertLess(len(out), 10_000)

        quoted = self.assert_q_ok("quote", "old/big.js:1")
        self.assertIn(value, quoted)

    def test_incompatible_flags_are_rejected_and_default_strings_is_unchanged(self) -> None:
        old, new = 'const a = "旧默认";\n', 'const a = "新默认";\n'
        write(self.root / "old" / "a.js", old)
        write(self.root / "new" / "a.js", new)
        write(self.root / "full.diff", "\n".join(unified(old, new, "a.js")) + "\n")

        default = self.assert_q_ok("strings", "--file", "a.js")
        self.assertIn("新增字符串 / 文案", default)
        self.assertIn("新默认", default)
        self.assertNotIn("仅旧侧检出", default)

        for args, flag in (
            (("strings", "--sides", "--file", "a.js"), "--file"),
            (("strings", "--sides", "--by-file"), "--by-file"),
            (("strings", "--sides", "--all"), "--all"),
        ):
            with self.subTest(flag=flag):
                result = self.run_q(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--sides 不支持", result.stderr)
                self.assertIn(flag, result.stderr)

        negative = self.run_q("strings", "--sides", "--top", "-1")
        self.assertNotEqual(negative.returncode, 0)
        self.assertIn("--top 必须是非负整数", negative.stderr)


if __name__ == "__main__":
    unittest.main()
