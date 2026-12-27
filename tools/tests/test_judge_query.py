"""tools/judge_query.py（判读辅助工具 q.py）的单元测试。"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tools import judge_query as q
from tools.tests.support import cleanup, temp_dir


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def unified(old_text: str, new_text: str, name: str) -> list[str]:
    return list(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=f"old/{name}", tofile=f"new/{name}", lineterm="",
    ))


def capture(func, args=None, **options) -> tuple[int, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = func(args if args is not None else argparse.Namespace(**options))
    return code, buffer.getvalue()


class JudgeQueryTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("judge_query_")
        self.addCleanup(cleanup, self.root)
        self.addCleanup(setattr, q, "ROOT", q.ROOT)
        q.ROOT = self.root

    def write_pairs(self, *pairs: tuple[str, str, str]) -> None:
        """同一组文本生成两侧文件和 full.diff，避免三份手写样本漂移。"""
        diff = []
        for name, old, new in pairs:
            write(self.root / "old" / name, old)
            write(self.root / "new" / name, new)
            diff.extend(unified(old, new, name))
        write(self.root / "full.diff", "\n".join(diff) + "\n")

    def run_q(self, argv: list[str]) -> str:
        with mock.patch.object(sys, "argv", ["q.py", *argv]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(q.main(), 0)
        return output.getvalue()

    def run_q_process(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, str(Path(q.__file__).resolve()), *argv],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8", env=env,
        )

    def run_q_cli(self, argv: list[str]) -> str:
        result = self.run_q_process(argv)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def ctx_args(self, **overrides):
        values = {
            "file": "new/x.txt",
            "line": None,
            "span": 30,
            "span_flag": None,
            "lines": None,
            "both": False,
        }
        values.update(overrides)
        return argparse.Namespace(**values)


class NormTests(unittest.TestCase):
    def test_identifier_rename_is_still_noise(self) -> None:
        self.assertEqual(q._norm("let gA = gB(1);"), q._norm("let gI = gJ(1);"))
        self.assertNotEqual(q._norm("enabled: true"), q._norm("enabled: false"))

    def test_quoted_values_are_not_identifier_noise(self) -> None:
        for old, new in [('pay("alipay_wap");', 'pay("wechat_h5");'),
                         ('toast("确定");', 'toast("取消");'),
                         ('send("wechatH5Enabled");', 'send("wechatH5Disabled");')]:
            with self.subTest(old=old):
                self.assertNotEqual(q._norm(old), q._norm(new))


class DiffParseTests(JudgeQueryTestBase):
    def build_two_files(self) -> None:
        old_a_lines = [f"L{index:03d}" for index in range(1, 41)]
        new_a_lines = list(old_a_lines)
        new_a_lines[2] = "CHANGED 3"
        del new_a_lines[-1]                      # 文件末尾纯删除 hunk
        old_b_lines = [f"B{index:03d}" for index in range(1, 21)]
        new_b_lines = list(old_b_lines)
        new_b_lines[4] = "B CHANGED"
        self.write_pairs(
            ("pkg/a.txt", "\n".join(old_a_lines), "\n".join(new_a_lines)),
            ("pkg/b.txt", "\n".join(old_b_lines), "\n".join(new_b_lines)),
        )

    def test_stat_scan_hunks_total_match_at_headers(self) -> None:
        self.build_two_files()
        headers = (self.root / "full.diff").read_text(encoding="utf-8").count("\n@@")
        self.assertEqual(headers, 3)

        _code, stat_out = capture(q.cmd_stat)
        _code, scan_out = capture(q.cmd_scan, top=99, lines=3)
        _code, hunks_out = capture(q.cmd_hunks, top=99)

        self.assertIn("3 处差异", stat_out)
        self.assertIn("共 3 处差异", scan_out)
        self.assertIn("共 3 处差异", hunks_out)

    def test_pure_deletion_hunk_kept_and_attached_to_own_file(self) -> None:
        self.build_two_files()
        files = q._parse_diff()
        hunks_a = [h for item in files if item["file"] == "new/pkg/a.txt" for h in item["hunks"]]
        hunks_b = [h for item in files if item["file"] == "new/pkg/b.txt" for h in item["hunks"]]
        self.assertEqual(len(hunks_a), 2)
        self.assertEqual(len(hunks_b), 1)
        deletion = [h for h in hunks_a if not h["plus"]]
        self.assertEqual(len(deletion), 1)
        self.assertEqual(deletion[0]["file"], "new/pkg/a.txt")
        self.assertIn("（删除）", q._hunk_head(deletion[0]))
        for item in files:
            for hunk in item["hunks"]:
                self.assertTrue(hunk["plus"] or hunk["minus"], "文件头不应生成空差异块")

    def test_rename_comment_between_header_and_first_hunk(self) -> None:
        """judge_agent 在 +++ / @@ 之间插改名说明，不能被当成 hunk 内容或截断文件头。"""
        old = "old line\nshared\n"
        new = "new line\nshared\n"
        diff = unified(old, new, "pkg/old.js")
        # unified() 用同一文件名；这里模拟改名后的两侧路径，并在 @@ 前插说明。
        diff[0] = "--- old/pkg/old.js"
        diff[1] = "+++ new/pkg/new.js"
        diff.insert(2, "# 这是改名：old/pkg/old.js → new/pkg/new.js（文件名变了）")
        write(self.root / "full.diff", "\n".join(diff) + "\n")
        files = q._parse_diff()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["old_file"], "old/pkg/old.js")
        self.assertEqual(files[0]["file"], "new/pkg/new.js")
        self.assertEqual(len(files[0]["hunks"]), 1)

    def test_scan_keeps_copy_and_skips_local_js_renames(self) -> None:
        cases = [
            ("x.js", 'function run() {\n  return pay("alipay_wap");\n}',
             'function run() {\n  return pay("wechat_h5");\n}', "wechat_h5"),
            ("page.html", "<h1>Download for macOS</h1>", "<h1>Download for Linux</h1>", "Linux"),
            ("a.js", "call(gA, valueB);", "call(gI, valueC);", None),
        ]
        for name, old, new, expected in cases:
            with self.subTest(name=name):
                self.write_pairs((name, old, new))
                _, out = capture(q.cmd_scan, top=10, lines=5)
                self.assertIn(
                    "共 1 处差异：1 处归一化后仍有差异" if expected
                    else "共 1 处差异：0 处归一化后仍有差异",
                    out,
                )
                if expected:
                    self.assertIn(expected, out)


class ContextTests(JudgeQueryTestBase):
    def build_lines(self) -> None:
        old_lines = [f"L{index:03d}" for index in range(1, 101)]
        new_lines = list(old_lines)
        new_lines.insert(19, "EXTRA")           # 第 20 行前插一行，后续整体下移
        new_lines[50] = "CHANGED"               # 新第 51 行 = 旧第 50 行
        self.write_pairs(("x.txt", "\n".join(old_lines) + "\n", "\n".join(new_lines) + "\n"))

    def test_default_span_is_30(self) -> None:
        self.build_lines()
        code, out = capture(q.cmd_ctx, self.ctx_args(line=60))
        self.assertEqual(code, 0)
        data_lines = [line for line in out.splitlines() if "|" in line]
        self.assertEqual(len(data_lines), 61)   # 前后各 30 + 当前行

    def test_multiple_ranges(self) -> None:
        self.build_lines()
        code, out = capture(q.cmd_ctx, self.ctx_args(lines="10-12,90-92"))
        self.assertEqual(code, 0)
        self.assertIn("10-12", out)
        self.assertIn("90-92", out)

    def test_both_aligns_lines_in_either_direction(self) -> None:
        self.build_lines()
        for path, span in (("new/x.txt", "51-51"), ("old/x.txt", "50-50")):
            with self.subTest(path=path):
                code, out = capture(q.cmd_ctx, self.ctx_args(file=path, lines=span, both=True))
                self.assertEqual(code, 0)
                self.assertIn("51 N| CHANGED", out)
                self.assertIn("50 O| L050", out)


class WorkspacePairTests(JudgeQueryTestBase):
    def test_renamed_file_keeps_its_original_locations_in_each_command(self) -> None:
        old = "same button\nold button"
        new = "same button\nnew button"
        write(self.root / "old/a.js", old)
        write(self.root / "new/b.js", new)
        write(self.root / "metadata.json", json.dumps({
            "files": [{"old_name": "a.js", "new_name": "b.js"}]}))
        diff = unified(old, new, "b.js")
        diff[0] = "--- old/a.js"
        write(self.root / "full.diff", "\n".join(diff))
        _, out = capture(q.cmd_find, pattern="button", old=True, new=True, limit=10)
        self.assertIn("old/a.js → new/b.js", out)
        self.assertIn("= 新 1 / 旧 1", out)
        _, out = capture(q.cmd_diffgrep, keyword="button", count=False, page=1, top=10)
        self.assertIn("old/a.js:2 -", out)
        self.assertIn("new/b.js:2 +", out)
        for path in ("old/a.js", "new/b.js"):
            with mock.patch.object(q, "_read", wraps=q._read) as read:
                _, out = capture(q.cmd_ctx, self.ctx_args(file=path, lines="1,2", both=True))
            self.assertIn("N| new button", out)
            self.assertIn("O| old button", out)
            for rel in ("old/a.js", "new/b.js", "full.diff"):
                self.assertEqual(sum(c.args[0] == self.root / rel for c in read.call_args_list), 1)

    def test_renamed_ctx_preserves_each_line_of_replacements_and_gaps(self) -> None:
        write(self.root / "metadata.json", json.dumps({
            "files": [{"old_name": "a.js", "new_name": "b.js"}]}))
        scenarios = (
            ("2对2", ["same", "old a", "old b", "tail"],
             ["same", "new a", "new b", "tail"], "2-3", "2-3",
             ["2 N| new a", "2 O| old a", "3 N| new b", "3 O| old b"]),
            ("1对2", ["same", "old a", "tail"],
             ["same", "new a", "new b", "tail"], "2-3", "2-4",
             ["2 N| new a", "2 O| old a", "3 N| new b", "O| （无此行）",
              "4 N| tail", "3 O| tail"]),
            ("2对1", ["same", "old a", "old b", "tail"],
             ["same", "new a", "tail"], "2-4", "2-3",
             ["2 N| new a", "2 O| old a", "N| （无此行）", "3 O| old b",
              "3 N| tail", "4 O| tail"]),
            ("首尾纯插入", ["same"], ["new a", "same", "new b"], "1", "1-3",
             ["1 N| new a", "O| （无此行）", "2 N| same", "1 O| same",
              "3 N| new b", "O| （无此行）"]),
            ("首尾纯删除", ["old a", "same", "old b"], ["same"], "1-3", "1",
             ["N| （无此行）", "1 O| old a", "1 N| same", "2 O| same",
              "N| （无此行）", "3 O| old b"]),
        )
        for label, old, new, old_span, new_span, expected in scenarios:
            write(self.root / "old/a.js", "\n".join(old))
            write(self.root / "new/b.js", "\n".join(new))
            diff = difflib.unified_diff(old, new, "old/a.js", "new/b.js", n=0, lineterm="")
            write(self.root / "full.diff", "\n".join(diff))
            for path, span in (("old/a.js", old_span), ("new/b.js", new_span)):
                with self.subTest(scenario=label, side=path):
                    output = self.run_q(["ctx", path, "--lines", span, "--both"])
                    rows = [row[1:].strip() for row in output.splitlines() if "| " in row]
                    self.assertEqual(rows, expected)

    def test_unpaired_same_path_stays_unpaired_in_every_view(self) -> None:
        write(self.root / "old/x.txt", "button older")
        write(self.root / "new/x.txt", "button local")
        write(self.root / "unpaired.txt", "old/x.txt\nnew/x.txt\n")
        _, stat = capture(q.cmd_stat)
        self.assertIn("配对文件 0 个", stat)
        self.assertIn("另有 2 份原文未配对", stat)
        _, comparison = capture(q.cmd_find, pattern="button", old=True, new=True, limit=10)
        self.assertIn("? 新 1 | button local", comparison)
        self.assertIn("? 旧 1 | button older", comparison)
        _, ctx = capture(q.cmd_ctx, self.ctx_args(lines="1", both=True))
        self.assertIn("button local", ctx)
        self.assertNotIn("button older", ctx)


class FindTests(JudgeQueryTestBase):
    def build_find(self) -> None:
        write(self.root / "old/x.txt", "one\nneedle old\n")
        write(self.root / "new/x.txt", "needle new one\nneedle new two\nneedle new three\n")

    def test_old_and_new_both_searched_with_limit(self) -> None:
        self.build_find()
        code, out = capture(q.cmd_find, pattern="needle", ctx=0, limit=1, old=True)
        self.assertEqual(code, 0)
        self.assertIn("old/x.txt", out)
        self.assertIn("new/x.txt", out)
        self.assertIn("old/：1 处命中", out)
        # 计数必须是真实总数（3 处），不是「显示了几处」——否则模型会把上限当真相。
        self.assertIn("new/：3 处命中", out)
        self.assertIn("共 3 处，已显示前 1 处，用 --limit 或 --full 看全部", out)

    def test_old_zero_hits_is_explicit(self) -> None:
        self.build_find()
        write(self.root / "new/x.txt", "fresh only\n")
        code, out = capture(q.cmd_find, pattern="fresh", ctx=0, limit=5, old=True)
        self.assertEqual(code, 0)
        self.assertIn("old/：0 处命中", out)
        self.assertIn("属于新增", out)

    def test_new_flag_searches_only_new_side(self) -> None:
        self.build_find()
        code, out = capture(q.cmd_find, pattern="needle", ctx=0, limit=5, old=False, new=True)
        self.assertEqual(code, 0)
        self.assertIn("new/：3 处命中", out)
        self.assertNotIn("old/：", out)
        self.assertNotIn("old/x.txt", out)

    def test_old_and_new_together_compare_sides(self) -> None:
        # 两侧都有同一句（=），以及只在新版的一句（+）
        write(self.root / "old/x.txt", "one\nneedle shared\n")
        write(self.root / "new/x.txt", "needle shared\nneedle only new\n")
        code, out = capture(q.cmd_find, pattern="needle", ctx=0, limit=5, old=True, new=True)
        self.assertEqual(code, 0)
        self.assertIn("左右对照", out)
        self.assertIn("= 新 1 / 旧 2", out)
        self.assertIn("+ 新 2", out)

    def test_compare_rows_stay_under_their_own_file(self) -> None:
        """左右对照时标题和行必须逐文件输出：先打所有标题再打行会整体错位。"""
        write(self.root / "old/a.js", "needle a old\n")
        write(self.root / "new/a.js", "needle a new\n")
        write(self.root / "old/b.js", "needle b old\n")
        write(self.root / "new/b.js", "needle b new\n")
        code, out = capture(q.cmd_find, pattern="needle", ctx=0, limit=10, old=True, new=True)
        self.assertEqual(code, 0)
        first = out.index("a.js")
        second = out.index("b.js")
        self.assertLess(first, second)
        self.assertIn("needle a", out[first:second])
        self.assertIn("needle b", out[second:])
        self.assertNotIn("needle b", out[first:second])

    def test_regex_metacharacters_fall_back_to_literal(self) -> None:
        """q.py find '****' 实测抛 re.error: nothing to repeat，整条命令崩掉。"""
        write(self.root / "new/x.txt", "mask **** here\nother line\n")
        code, out = capture(q.cmd_find, pattern="****", ctx=0, limit=5, old=False, new=True)
        self.assertEqual(code, 0)
        self.assertIn("已按字面量搜索", out)
        self.assertIn("new/：1 处命中", out)


class UsagesTests(JudgeQueryTestBase):
    def test_multiple_calls_on_one_line_show_separate_sites_and_uncapped_counts(self) -> None:
        line = "send(first);" + "x" * 500 + ";send(second);"
        self.write_pairs(("actions.js", "send(first);\n", line + "\nsend(third);sendElse();\n"))
        out = self.run_q_cli(["usages", "send", "--old", "--limit", "1"])
        self.assertIn("命中 1 行，标识符共出现 1 次", out)
        self.assertIn("命中 2 行，标识符共出现 3 次", out)
        self.assertIn("send(second)", out)
        self.assertNotIn("send(third)", out)
        self.assertIn("引用还有 1 处未列出", out)

    def test_missing_metadata_file_does_not_hide_other_calls(self) -> None:
        self.write_pairs(("actions.js", "send(first);", "send(second);"))
        metadata = {"files": [{"old_name": name, "new_name": name}
                              for name in ("actions.js", "missing.js")]}
        write(self.root / "metadata.json", json.dumps(metadata))
        out = self.run_q_cli(["usages", "send", "--old"])
        self.assertIn("missing.js", out)
        self.assertIn("send(first)", out)
        self.assertIn("send(second)", out)

    def build_usages(self) -> None:
        write(self.root / "old/x.js", "function oldHelper() {\n  return 1;\n}\n")
        write(self.root / "new/x.js",
              "function wechatH5Enabled() {\n"
              "  return helper();\n"
              "}\n"
              "function helper() { return 1; }\n"
              "wechatH5Enabled();\n")

    def test_definitions_and_calls_on_both_sides(self) -> None:
        self.build_usages()
        code, out = capture(q.cmd_usages, idents="wechatH5Enabled,helper", old=True, limit=10)
        self.assertEqual(code, 0)
        self.assertIn("[old] 定义 0 处", out)
        self.assertIn("[new] 定义 1 处", out)
        self.assertIn("定义 new/x.js:1", out)
        self.assertIn("引用 new/x.js:2", out)

    def test_no_usage_is_not_a_new_feature(self) -> None:
        self.build_usages()
        out = self.run_q_cli(["usages", "neverSeen,wechatH5Enabled", "--old"])
        self.assertEqual(out.count("仅限现有旧侧材料"), 2)
        self.assertNotIn("该标识符在本轮新增", out)

    def test_long_line_preview_contains_the_actual_identifier(self) -> None:
        text = 'prefixTargetX;' + 'x' * 1200 + ';realTarget();'
        write(self.root / "new/code.js", text)
        out = self.run_q_cli(["usages", "realTarget"])
        row = next(line for line in out.splitlines() if "引用 new/code.js:1:" in line)
        self.assertIn("realTarget()", row)
        self.assertNotIn("prefixTargetX", row)
        self.assertIn("本行", row)

    def test_definition_preview_uses_the_key_column_not_an_earlier_call(self) -> None:
        line = 'target();void "' + "a" * 500 + '";const dict={"target":1};'
        write(self.root / "new/app.js", line)
        out = self.run_q_cli(["usages", "target"])
        row = next(x for x in out.splitlines() if "定义 new/app.js:1:" in x)
        self.assertIn('"target":1', row)
        self.assertNotIn("target()", row)
        self.assertIn("target()", out)
        self.assertIn("[new] 定义 1 处（其中字符串 key 1 处），调用/引用 0 处", out)

    def test_multiple_identifiers(self) -> None:
        self.build_usages()
        _code, out = capture(q.cmd_usages, idents="wechatH5Enabled,helper", old=False, limit=10)
        self.assertIn("=== wechatH5Enabled ===", out)
        self.assertIn("=== helper ===", out)

    def test_string_literal_key_counts_as_definition(self) -> None:
        """i18n key 以字符串出现：文本 "dshKeyXxx": {...} 才是定义，t("...") 是引用。"""
        write(self.root / "new/i18n.js",
              'var map = {"dshKeyRevokeModalDescription": "撤销提示"};\n'
              'show(t("dshKeyRevokeModalDescription"));\n')
        code, out = capture(q.cmd_usages, idents="dshKeyRevokeModalDescription", old=False, limit=10)
        self.assertEqual(code, 0)
        self.assertIn("[new] 定义 1 处（其中字符串 key 1 处）", out)
        self.assertIn("定义 new/i18n.js:1", out)
        self.assertIn("引用 new/i18n.js:2", out)

    def test_definition_and_call_groups_are_separate(self) -> None:
        write(self.root / "new/a.js",
              "function target() {\n  return 1;\n}\n"
              "target();\ntarget(2);\n")
        _code, out = capture(q.cmd_usages, idents="target", old=False, limit=10)
        self.assertIn("  定义点：", out)
        self.assertIn("  调用点：", out)
        self.assertIn("定义 new/a.js:1", out)
        self.assertIn("引用 new/a.js:4", out)
        self.assertIn("引用 new/a.js:5", out)


class QuoteTests(JudgeQueryTestBase):
    def setUp(self) -> None:
        super().setUp()
        write(self.root / "new/x.txt", "alpha\nbeta\ngamma\ndelta\n")
        write(self.root / "old/x.txt", "alpha\nbeta\ngamma\ndelta\n")

    def test_quote_range_plain(self) -> None:
        code, out = capture(q.cmd_quote, locator="new/x.txt:2-3", json=False)
        self.assertEqual(code, 0)
        self.assertIn("new/x.txt:2: beta", out)
        self.assertIn("new/x.txt:3: gamma", out)

    def test_quote_json_mode(self) -> None:
        code, out = capture(q.cmd_quote, locator="new/x.txt:2-3", json=True)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["file"], "new/x.txt")
        self.assertEqual((payload["start"], payload["end"]), (2, 3))
        self.assertEqual(payload["text"], "beta\ngamma")

    def test_quote_json_chars_are_verbatim_per_line_and_never_fake_text(self) -> None:
        write(self.root / "old/x.txt", "甲😀乙丙\na\n\nabcdefg\n")
        result = json.loads(self.run_q_cli(
            ["quote", "old/x.txt:1-4", "--chars", "2-3", "--json"]))
        self.assertEqual(result, {"file": "old/x.txt", "start": 1, "end": 4,
                                  "chars": {"start": 2, "end": 3, "line_lengths": [4, 1, 0, 7]},
                                  "text": "😀乙\n\n\nbc"})
        full = json.loads(self.run_q_cli(["quote", "old/x.txt:1", "--json"]))
        self.assertEqual(full, {"file": "old/x.txt", "start": 1, "end": 1, "text": "甲😀乙丙"})

    def test_quote_json_rejects_invalid_explicit_span(self) -> None:
        for spec in ("0-2", "5-2", "3", "-"):
            with self.subTest(spec=spec):
                result = self.run_q_process(
                    ["quote", "new/x.txt:1", "--chars", spec, "--json"])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--chars", result.stderr)

    def test_quote_expect_passes_and_reports_offset(self) -> None:
        code, out = capture(q.cmd_quote, locator="new/x.txt:3", json=False, page=1, expect="beta")
        self.assertEqual(code, 0)
        self.assertIn("quote 校验通过", out)
        self.assertIn("第 2 行", out)
        self.assertIn("-1", out)

    def test_quote_expect_reports_nearest_line(self) -> None:
        code, out = capture(q.cmd_quote, locator="new/x.txt:20", json=False, page=1, expect="beta")
        self.assertEqual(code, 1)
        self.assertIn("quote 校验失败", out)
        self.assertIn("最接近的位置在第 2 行", out)


class AnswerCase(JudgeQueryTestBase):
    def make_answer(self, evidence, *, conclusion="这是一次用于测试的判读结论。" * 8):
        return {
            "level": 2,
            "title": "新增 wechatH5Enabled 灰度开关",
            "summary_points": ["新增 wechatH5Enabled 开关，默认关闭。"],
            "conclusion": conclusion,
            "analysis": {"sections": [{"title": "开关", "text": "测试正文"}]},
            "impacts": ["所有用户无需操作。"],
            "evidence": evidence,
        }

    def run_check(self, answer) -> tuple[int, str]:
        write(self.root / "analysis.json", json.dumps(answer, ensure_ascii=False))
        return capture(q.cmd_check, path="analysis.json")


class ShowCheckTests(AnswerCase):
    def test_review_prints_complete_sections_without_rewriting_the_draft(self) -> None:
        draft = self.build_answer()
        long_tail = "长段末尾句也必须完整显示。"
        draft["analysis"]["sections"] = [
            {"title": "沿用与例外",
             "text": "旧版沿用规则。\n例外：仅限新申请。\n" + "正文" * 400 + "\n" + long_tail},
            {"text": "缺少标题的旧段仍完整显示。"},
        ]
        path = self.root / "analysis.json"
        write(path, json.dumps(draft, ensure_ascii=False))
        before = path.read_bytes()
        normal = self.run_q_cli(["check", "analysis.json"])
        review = self.run_q_cli(["check", "analysis.json", "--review"])
        self.assertNotIn("正文（待核文稿）", normal)
        self.assertTrue(review.startswith(normal))
        self.assertIn("1 标题 | 沿用与例外", review)
        self.assertIn(long_tail, review)
        self.assertIn("2 标题 | （无标题）", review)
        self.assertIn("缺少标题的旧段仍完整显示。", review)
        self.assertEqual(path.read_bytes(), before)

    def test_review_pairs_the_draft_without_rewriting_or_deciding(self) -> None:
        draft = self.build_answer()
        draft["summary_points"] = ["限时开放", "仅适用于新申请"]
        draft["impacts"] = ["所有人永久可用"]
        path = self.root / "analysis.json"
        write(path, json.dumps(draft, ensure_ascii=False))
        before = path.read_bytes()
        normal = self.run_q_cli(["check", "analysis.json"])
        review = self.run_q_cli(["check", "analysis.json", "--review"])
        self.assertNotIn("成稿对照", normal)
        self.assertNotIn("【复核提醒】", normal)
        self.assertTrue(review.startswith(normal))
        self.assertEqual(review.count("【复核提醒】"), 1)
        self.assertIn("只写已证实的步骤", review)
        self.assertIn("自选等级 | 2", review)
        self.assertIn("1 省流 | 限时开放\n  影响 | 所有人永久可用", review)
        self.assertIn("2 省流 | 仅适用于新申请\n  影响 | （缺）", review)
        self.assertIn(draft["conclusion"], review)
        self.assertIn("证据（1 条）", review)
        self.assertIn("新增开关", review)
        self.assertIn("引文 | wechatH5Enabled: true", review)
        self.assertIn("位置 | new/x.txt:2", review)
        self.assertIn("无变化核查 | 有变化", review)
        self.assertIn("依据 | new/x.txt:2", review)
        self.assertIn("重大主题 | hit=False kind=none", review)
        self.assertIn("1. 新模型：不涉及", review)
        self.assertEqual(path.read_bytes(), before)
        draft["evidence"][0]["quote"] = "不存在的原文"
        write(path, json.dumps(draft, ensure_ascii=False))
        rejected = self.run_q_process(["check", "--review"])
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("引文核对失败", rejected.stdout)
        self.assertNotIn("成稿对照", rejected.stdout)

    def test_review_paginates_instead_of_truncating(self) -> None:
        draft = self.build_answer()
        tail = "最后一页末尾也必须能翻到。"
        draft["analysis"]["sections"] = [
            {"title": "长段", "text": ("很长正文" * 6000) + "\n" + tail},
        ]
        write(self.root / "analysis.json", json.dumps(draft, ensure_ascii=False))
        first = self.run_q_cli(["check", "analysis.json", "--review"])
        self.assertIn("第 1/", first)
        self.assertIn("看下一页：python3 tools/q.py check analysis.json --review --page 2",
                      first)
        second = self.run_q_cli(["check", "analysis.json", "--review", "--page", "2"])
        self.assertIn(tail, second)

    def test_review_keeps_guidance_before_a_multipage_quote(self) -> None:
        draft = self.build_answer()
        quote = "BEGIN-" + "Z" * 50_000 + "-END"
        tail = "证据之后仍须完整显示。"
        write(self.root / "new/x.txt", "alpha beta\n" + quote + "\n")
        draft["evidence"][0]["quote"] = quote
        draft["major_topic"]["why"] = tail
        write(self.root / "analysis.json", json.dumps(draft, ensure_ascii=False))
        first = self.run_q_cli(["check", "analysis.json", "--review"])
        self.assertLess(first.index("【复核提醒】"),
                        first.index("成稿对照（以下是待核文稿"))
        self.assertNotIn("-END", first)
        second = self.run_q_cli(["check", "analysis.json", "--review", "--page", "2"])
        self.assertIn("第 2/2 页", second)
        self.assertIn("-END", second)
        self.assertIn(tail, second)
        self.assertEqual((first + second).count("Z"), 50_000)

    def test_find_rejects_pattern_with_any(self) -> None:
        write(self.root / "new/x.txt", "foo bar\n")
        rejected = self.run_q_process(["find", "foo", "--any", "bar"])
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("不能同时给位置词和 --any", rejected.stderr)

    def build_answer(self) -> dict:
        write(self.root / "new/x.txt", "alpha beta\nwechatH5Enabled: true\n")
        answer = self.make_answer([{
            "claim": "新增开关", "quote": "wechatH5Enabled: true", "locator": "new/x.txt:2",
        }])
        answer["analysis"]["sections"][0]["text"] *= 80
        answer["no_change_check"] = {"answer": "有变化", "basis": ["new/x.txt:2"]}
        answer["major_topic"] = {"hit": False, "kind": "none", "why": "1. 新模型：不涉及"}
        return answer

    def test_show_prints_title_summary_conclusion_evidence(self) -> None:
        write(self.root / "analysis.json", json.dumps(self.build_answer(), ensure_ascii=False))
        code, out = capture(q.cmd_show, path="analysis.json")
        self.assertEqual(code, 0)
        self.assertIn("新增 wechatH5Enabled 灰度开关", out)
        self.assertIn("省流（1 条）", out)
        self.assertIn("结论", out)
        self.assertIn("wechatH5Enabled: true", out)

    def test_check_good_answer_passes(self) -> None:
        code, out = self.run_check(self.build_answer())
        self.assertEqual(code, 0, out)
        # 2026-12-10 起 check 会把引文逐字核对的结果写在同一行里，不再只报「形状合格」。
        self.assertIn("1 条证据引文全部逐字命中 → 形状合格", out)

    def test_check_catches_missing_field_and_bad_level(self) -> None:
        answer = self.build_answer()
        answer.pop("impacts")
        answer["level"] = "2"
        code, out = self.run_check(answer)
        self.assertEqual(code, 1)
        self.assertIn("缺少字段 impacts", out)
        self.assertIn("level 必须是 0~3 的整数", out)

    def test_check_catches_empty_sections_and_points(self) -> None:
        answer = self.build_answer()
        answer["summary_points"] = []
        answer["analysis"] = {"sections": [{"title": "只有标题"}]}
        code, out = self.run_check(answer)
        self.assertEqual(code, 1)
        self.assertIn("summary_points 必须是非空列表", out)
        self.assertIn("缺 text", out)

    def test_check_does_not_score_quality(self) -> None:
        """2026-12-10：生产侧质量校验已删，工具不能比生产更严。"""
        answer = self.build_answer()
        answer["summary_points"] = ["可能变了一点"]
        answer["impacts"] = []
        answer["conclusion"] = "短"
        answer["evidence"] = []
        code, out = self.run_check(answer)
        self.assertEqual(code, 0, out)


class EvidenceQuoteTests(AnswerCase):
    """引文逐字核对：命中 / 行号偏差 / CRLF / 超长单行 / 文件不存在 / 结论超字数。

    2026-12-10 实测（5 个独立判读代理里频率最高的一条）：check 以前只报「形状合格」，
    「引文逐字核对」是导航.md 的单方面承诺；有代理自己写脚本才发现行号偏 1，
    还有代理的引文用 \n 而文件是 CRLF，只能靠手写脚本暴露。这些用例把主要形态钉住。
    """

    def test_long_quote_spacing_only_normalises_the_defined_whitespace(self) -> None:
        for n in (0, 1, 125, 126, 127, 128, 129, 8000):
            prefix = "x" * n
            for middle, wanted in ((" ", " "), ("  ", " "), (" \t\u3000", " "),
                                   ("\f\v ", " "), ("\u00a0", "\u00a0"),
                                   ("\u202f", "\u202f"), ("🧪", "🧪")):
                with self.subTest(n=n, middle=middle):
                    self.assertEqual(q._normalise_line("\u00a0" + prefix + "A" + middle + "B \t"),
                                     prefix + "A" + wanted + "B")

    def test_missing_and_misplaced_wrapped_quote_use_one_flat_scan_each(self) -> None:
        write(self.root / "new/a.txt", "\n".join(["padding"] * 15 + ["QA-left", "QA-right"]))
        for text in ("not present", "QA-left QA-right"):
            with self.subTest(text=text), mock.patch.object(q, "_flat_hits", wraps=q._flat_hits) as hits:
                result = q.check_quote(text, "new/a.txt:1", root=self.root)
                self.assertFalse(result["ok"])
                self.assertEqual(hits.call_count, 1)
                if text.startswith("QA"):
                    self.assertIn("第 16 行", result["detail"])

    def test_every_quote_hit_is_reported_explicitly(self) -> None:
        """全部命中时必须在同一行写明「N 条证据引文全部逐字命中」——不能再是空头承诺。"""
        write(self.root / "new/x.txt", "alpha beta\nwechatH5Enabled: true\n")
        evidence = [
            {"claim": "开关存在", "quote": "wechatH5Enabled: true", "locator": "new/x.txt:2"},
            {"claim": "文案在", "quote": "alpha beta", "locator": "new/x.txt:1"},
        ]
        code, out = self.run_check(self.make_answer(evidence))
        self.assertEqual(code, 0, out)
        self.assertIn("检查 analysis.json：1 条省流 / 1 段 / 2 条证据引文全部逐字命中"
                      " → 形状合格", out)
        self.assertEqual(out.count("→ 形状合格"), 1)

    def test_line_offset_within_tolerance_passes_and_says_real_line(self) -> None:
        """行号偏 1~2 行是实测最常见的手误：容差内算命中，但必须把真实行号说出来。"""
        write(self.root / "new/a.js", "".join(f"line{index}\n" for index in range(1, 21)))
        evidence = [{"claim": "值", "quote": "line10", "locator": "new/a.js:12"}]
        code, out = self.run_check(self.make_answer(evidence))
        self.assertEqual(code, 0, out)
        self.assertIn("全部逐字命中", out)
        self.assertIn("第 1 条 evidence：locator 行 12 实际在第 10 行（差 -2 行", out)

    def test_line_offset_beyond_tolerance_fails_with_nearest_line(self) -> None:
        """偏出容差就是失败，并要说清「最接近的位置在第 N 行」，不是只说找不到。"""
        write(self.root / "new/a.js", "".join(f"line{index}\n" for index in range(1, 61)))
        evidence = [{"claim": "值", "quote": "line10", "locator": "new/a.js:40"}]
        code, out = self.run_check(self.make_answer(evidence))
        self.assertEqual(code, 1)
        self.assertIn("引文核对失败：", out)
        self.assertIn("locator 行 40 附近（±5 行）找不到引文『line10』", out)
        self.assertIn("最接近的位置在第 10 行", out)
        self.assertEqual(out.strip().splitlines()[-1], "引文核对失败 1 条")

    def test_crlf_file_with_multiline_quote_passes(self) -> None:
        """引文用 \n、文件是 CRLF（实测有代理正是栽在这里）：先统一换行再逐字比。"""
        target = self.root / "new" / "crlf.js"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes("first line\r\nsecond line\r\nthird line\r\n".encode("utf-8"))
        evidence = [{"claim": "两行", "quote": "first line\nsecond line",
                     "locator": "new/crlf.js:1-2"}]
        code, out = self.run_check(self.make_answer(evidence))
        self.assertEqual(code, 0, out)
        self.assertIn("1 条证据引文全部逐字命中", out)

    def test_quote_inside_40000_char_single_line_passes(self) -> None:
        """压缩 JS 一行 3~4 万字符：引文落在行中段也要在整行里搜，不能只看行首。"""
        marker = "UNIQUE_MIDDLE_SEGMENT_9001"
        line = "a" * 20000 + marker + "b" * 20000
        write(self.root / "new/big.js", line + "\n")
        result = q.check_quote(marker, "new/big.js:1")
        self.assertTrue(result["ok"], result["detail"])
        self.assertEqual(result["line"], 1)
        self.assertEqual(result["offset"], 0)

    def test_missing_file_is_reported_and_never_silently_passes(self) -> None:
        """locator 指向的文件不在（例如 derived/ 被移走）：必须明说无法核对。"""
        evidence = [{"claim": "x", "quote": "whatever", "locator": "new/nope.js:5"}]
        code, out = self.run_check(self.make_answer(evidence))
        self.assertEqual(code, 1)
        self.assertIn("引文无法核对：文件不存在（new/nope.js）", out)
        self.assertEqual(out.strip().splitlines()[-1], "引文核对失败 1 条")

    def test_explicit_missing_old_does_not_read_the_only_new_file(self) -> None:
        write(self.root / "new/pkg/manual.js", "new downloaded text\n")
        self.assertTrue(q.check_quote("new downloaded text", "new/pkg/manual.js:1")["ok"])
        self.assertTrue(q.check_quote("new downloaded text", "manual.js:1")["ok"])
        got = q.check_quote("new downloaded text", "old/pkg/manual.js:1")
        self.assertFalse(got["ok"])
        self.assertIn("文件不存在", got["detail"])

    def test_explicit_missing_new_and_wrong_location_do_not_alias_existing_files(self) -> None:
        write(self.root / "old/pkg/manual.js", "old downloaded text\n")
        write(self.root / "derived/new/pkg/bundle_facts.json", "derived pipeline text\n")
        for quote, locator in (
            ("old downloaded text", "new/pkg/manual.js:1"),
            ("old downloaded text", "old/other/manual.js:1"),
            ("derived pipeline text", "new/pkg/bundle_facts.json:1"),
            ("derived pipeline text", "derived/old/pkg/bundle_facts.json:1"),
        ):
            with self.subTest(locator=locator):
                got = q.check_quote(quote, locator)
                self.assertFalse(got["ok"])
                self.assertIn("文件不存在", got["detail"])
        self.assertTrue(q.check_quote("derived pipeline text",
                                      "derived/new/pkg/bundle_facts.json:1")["ok"])

    def test_conclusion_over_char_limit_fails(self) -> None:
        """551 字符的结论曾经「形状合格」——上限（导航 200~500 字）必须是真校验。"""
        conclusion = "这是一次用于测试的判读结论。" * 45        # D34 口径 13×45 = 585 字
        code, out = self.run_check(self.make_answer([], conclusion=conclusion))
        self.assertEqual(code, 1)
        self.assertIn("conclusion 字数 585，超过上限 500 字", out)
        self.assertIn("原样 630 字符", out)

    def test_case_difference_is_not_forgiven(self) -> None:
        """只放宽空白：大小写不同就不是逐字原文（放宽成不区分大小写等于没核对）。"""
        write(self.root / "new/case.txt", "WechatH5Enabled: true\n")
        result = q.check_quote("wechath5enabled: true", "new/case.txt:1")
        self.assertFalse(result["ok"])
        self.assertIn("找不到引文", result["detail"])

    def test_derived_and_bare_filename_locators_resolve(self) -> None:
        """locator 会写成 derived/new/...、也可能只写裸文件名，两种都要能解析。"""
        write(self.root / "derived/new/pkg/facts.json", '{\n  "bytes": 42\n}\n')
        write(self.root / "new/pkg/plain.txt", "plain text here\n")
        evidence = [
            {"claim": "派生数据", "quote": '"bytes": 42', "locator": "derived/new/pkg/facts.json:2"},
            {"claim": "裸文件名", "quote": "plain text here", "locator": "plain.txt:1"},
        ]
        code, out = self.run_check(self.make_answer(evidence))
        self.assertEqual(code, 0, out)

    def test_quote_broken_across_lines_matches_after_whitespace_normalisation(self) -> None:
        """引文把一行拆成两行也算命中：空白位置不同、字序与文字仍逐字一致。"""
        write(self.root / "new/wrap.txt", "alpha beta gamma\n")
        result = q.check_quote("alpha\nbeta", "new/wrap.txt:1")
        self.assertTrue(result["ok"], result["detail"])

    def test_rewrapped_quote_beyond_200_hits_uses_its_real_line(self) -> None:
        write(self.root / "new" / "wrap.txt", "alpha\nbeta\n" * 300)
        result = q.check_quote("alpha beta", "new/wrap.txt:501")
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["line"], result["offset"]), (501, 0))
        self.assertFalse(q.check_quote("alpha betA", "new/wrap.txt:501")["ok"])
        result = q.check_quote("alpha beta", "new/wrap.txt:650")
        self.assertFalse(result["ok"])
        self.assertIn("最接近的位置在第 599 行", result["detail"])

    def test_rewrapped_matches_straddling_anchor_keep_the_earlier_tie(self) -> None:
        write(self.root / "new" / "wrap.txt", "alpha\nbeta\nalpha\nbeta")
        result = q.check_quote("alpha beta", "new/wrap.txt:2")
        self.assertEqual((result["line"], result["offset"]), (1, -1))

    def test_nearest_wrapped_quote_obeys_tolerance_and_locator_range(self) -> None:
        write(self.root / "new" / "wrap.txt", "alpha beta\n" + "other\n" * 19 + "alpha\nbeta\n")
        for locator, ok in (("15", False), ("16", True), ("12-16", True), ("12-15", False)):
            with self.subTest(locator=locator):
                result = q.check_quote("alpha beta", "new/wrap.txt:" + locator)
                self.assertEqual(result["ok"], ok, result)
                if ok:
                    self.assertEqual(result["line"], 21)
                else:
                    self.assertIn("最接近的位置在第 21 行", result["detail"])

    def test_check_evidence_quotes_returns_per_item_results(self) -> None:
        """核对函数单独可用：每条都给 index / ok / line / offset / detail。"""
        write(self.root / "new/ok.txt", "hit me\n")
        results = q.check_evidence_quotes([
            {"quote": "hit me", "locator": "new/ok.txt:1"},
            {"quote": "nope", "locator": "new/ok.txt:1"},
            "不是对象",
        ])
        self.assertEqual([item["index"] for item in results], [1, 2, 3])
        self.assertTrue(results[0]["ok"])
        self.assertEqual(results[0]["line"], 1)
        self.assertFalse(results[1]["ok"])
        self.assertIn("找不到引文", results[1]["detail"])
        self.assertFalse(results[2]["ok"])
        self.assertIn("evidence 不是对象", results[2]["detail"])


class CopyableTests(JudgeQueryTestBase):
    def test_copied_single_file_runs(self) -> None:
        old_a = "one\ntwo\nthree\n"
        new_a = "one\nTWO\nthree\n"
        self.write_pairs(("x.txt", old_a, new_a))
        destination = self.root / "tools" / "q.py"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (Path(__file__).resolve().parents[2] / "tools" / "judge_query.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        result = subprocess.run(
            [sys.executable, "tools/q.py", "stat"],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8", env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 处差异", result.stdout)


class RetrievalTests(JudgeQueryTestBase):
    """get / range / 分页：取回类命令默认不截断，装不下就分页。"""

    def setUp(self) -> None:
        super().setUp()
        old = "".join(f"line{i}\n" for i in range(1, 11))
        new = old.replace("line5\n", "LINE5\n")
        self.write_pairs(("x.txt", old, new))

    def get_args(self, hunks, **overrides):
        values = {"hunks": hunks, "ctx": 0, "page": 1}
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_get_returns_complete_hunk_with_markers(self) -> None:
        code, out = capture(q.cmd_get, self.get_args("H1"))
        self.assertEqual(code, 0)
        self.assertIn("### H1 · new/x.txt", out)
        self.assertIn("-line5", out)
        self.assertIn("+LINE5", out)
        self.assertIn("@@", out)
        # 旧版 dossier 整段渲染、没有 +/- 标记；这里必须带标记
        self.assertIn("（+1/-1，替换）", out)

    def test_get_accepts_batch_and_span(self) -> None:
        code, out = capture(q.cmd_get, self.get_args("H1,H1"))
        self.assertEqual(code, 0)
        self.assertEqual(out.count("### H1"), 2)
        code, out = capture(q.cmd_get, self.get_args("H1-H1"))
        self.assertEqual(code, 0)
        self.assertEqual(out.count("### H1"), 1)

    def test_get_out_of_range_reports_total(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            capture(q.cmd_get, self.get_args("H99"))
        self.assertIn("编号超出范围", str(caught.exception))

    def test_get_ctx_adds_extra_context(self) -> None:
        """--ctx 现在是旧/新左右交错，不再是「旧前置 / 新前置 / body / 后置」五段式。"""
        code, out = capture(q.cmd_get, self.get_args("H1", ctx=2))
        self.assertEqual(code, 0)
        self.assertIn("旧行", out)
        self.assertIn("新行", out)
        self.assertIn("line1", out)
        self.assertIn("- line5", out)
        self.assertIn("+ LINE5", out)

    def test_get_ctx_reuses_only_the_current_pair_and_query(self) -> None:
        old = "".join(f"A{i}\n" for i in range(1, 31))
        new = old.replace("A6\n", "first\n").replace("A24\n", "last\n")
        self.write_pairs(("a.txt", old, new), ("b.txt", old.replace("A", "B"), "B changed\n"))
        args = self.get_args("H1,H2,H3,H1", ctx=2)
        _, out = capture(q.cmd_get, args)
        self.assertEqual(out.count("  A1\n"), 2)
        self.assertIn("  A29\n", out)
        self.assertIn("+ B changed", out)
        write(self.root / "new/a.txt", new.replace("A1\n", "refreshed\n"))
        _, refreshed = capture(q.cmd_get, args)
        self.assertEqual(refreshed.count("refreshed"), 2)

    def test_range_reads_arbitrary_lines(self) -> None:
        """路径只在段首打一次，不再每行重复整条路径（实测体积翻倍、模型改用 sed）。"""
        code, out = capture(q.cmd_range, locator="new/x.txt:4-6", page=1)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("new/x.txt:4-6"))
        self.assertIn("     4| line4", out)
        self.assertIn("     6| line6", out)
        self.assertEqual(out.count("new/x.txt"), 1)

    def test_get_header_reports_real_change_line(self) -> None:
        """hunk 头是分块起点（含前置上下文），表头必须报真正改动的那一行。"""
        old = [f"L{index}" for index in range(1, 101)]
        new = old[:]
        new[66] = "CHANGED"
        old_text, new_text = "\n".join(old), "\n".join(new)
        self.write_pairs(("a.js", old_text + "\n", new_text + "\n"))
        code, out = capture(q.cmd_get, hunks="H1", ctx=0, page=1)
        self.assertEqual(code, 0)
        # 分块头是 @@ -59,17 +59,17 @@，真实改动在第 67 行
        self.assertIn("旧 67 / 新 67", out)
        self.assertNotIn("旧 59", out)

    def test_pure_delete_locator_uses_old_line(self) -> None:
        """整文件删除在新文件里没有行号，file:line 要报旧文件的行号。"""
        old_text = "\n".join(f"L{index}" for index in range(1, 21))
        write(self.root / "old/d.js", old_text + "\n")
        write(self.root / "full.diff", "\n".join(unified(old_text, "", "d.js")) + "\n")
        code, out = capture(q.cmd_hunks, top=10, page=1)
        self.assertEqual(code, 0)
        self.assertIn("d.js:1", out)
        self.assertNotIn("d.js:0", out)

    def test_ctx_prints_whole_long_line(self) -> None:
        long_line = "q" * 9000
        write(self.root / "new/z.txt", "head\n" + long_line + "\ntail\n")
        code, out = capture(q.cmd_ctx,
                            file="new/z.txt", line=2, span=0, span_flag=0, lines=None, both=False, page=1)
        self.assertEqual(code, 0)
        self.assertIn(long_line, out)

    def test_ctx_paginates_instead_of_truncating(self) -> None:
        lines = ["x" * 500 for _ in range(200)]
        write(self.root / "new/big.txt", "\n".join(lines) + "\n")
        base = {"file": "new/big.txt", "lines": "1-200", "span": 0,
                "span_flag": 0, "both": False}
        code, first = capture(q.cmd_ctx, **base, page=1)
        self.assertEqual(code, 0)
        self.assertIn("第 1/", first)
        code, second = capture(q.cmd_ctx, **base, page=2)
        self.assertEqual(code, 0)
        self.assertIn("第 2/", second)

    def test_paginate_loses_no_content(self) -> None:
        text = "\n".join(f"line {i}" for i in range(20000))
        pages = q._paginate(text)
        self.assertGreater(len(pages), 1)
        self.assertEqual("\n".join(pages), text)

    def test_paginate_splits_giant_single_line(self) -> None:
        line = "x" * 200_000
        pages = q._paginate(line)
        self.assertGreater(len(pages), 1)
        self.assertTrue(all("本行共 200000 字符" in page for page in pages))
        self.assertEqual(sum(page.count("x") for page in pages), 200_000)

    def test_quote_default_keeps_whole_long_line(self) -> None:
        long_line = "z" * 8000
        write(self.root / "new/y.txt", long_line + "\n")
        code, out = capture(q.cmd_quote, locator="new/y.txt:1", json=False, page=1)
        self.assertEqual(code, 0)
        self.assertIn(long_line, out)

    def test_quote_chars_clips_explicitly(self) -> None:
        long_line = "0123456789" * 800
        write(self.root / "new/y.txt", long_line + "\n")
        code, out = capture(q.cmd_quote, locator="new/y.txt:1", json=False, chars="100-120", page=1)
        self.assertEqual(code, 0)
        self.assertIn("按 --chars 只显示第 100-120", out)
        self.assertIn(long_line[99:120], out)


class StatTests(JudgeQueryTestBase):
    """stat 默认只给汇总 + Top N；明细要 --files（实测 90KB 输出拖累 4/5 代理）。"""

    def build_many(self, count: int = 30) -> None:
        for index in range(count):
            write(self.root / f"old/noise/{index:02d}.js", "same\n")
            write(self.root / f"new/noise/{index:02d}.js", "same\n")
        self.write_pairs(("changed.js", "one\ntwo\n", "one\nTWO\n"))

    def test_identical_file_details_require_files_flag(self) -> None:
        self.build_many()
        _code, out = capture(q.cmd_stat)
        self.assertIn("配对文件 31 个", out)
        self.assertIn("30 个内容一致", out)
        self.assertNotIn("new/noise/00.js", out)
        self.assertLess(len(out), 3000)

        _code, out = capture(q.cmd_stat, files=True)
        self.assertIn("new/noise/00.js", out)
        self.assertIn("new/changed.js", out)

    def test_top_limits_changed_rows(self) -> None:
        for index in range(6):
            write(self.root / f"old/c{index}.js", "a\n")
            write(self.root / f"new/c{index}.js", "b\n")
        write(self.root / "full.diff", "\n".join(unified("a", "b", "c0.js")) + "\n")
        _code, out = capture(q.cmd_stat, top=2)
        self.assertIn("有差异的文件", out)
        self.assertIn("--top 调大", out)


class DiffgrepTests(JudgeQueryTestBase):
    """只在 full.diff 的 +/- 行里搜，命中带 H#；--top 与 find 的 --limit 对齐。"""

    def build_diff(self, changed: int = 5) -> None:
        old_lines = [f"line{index}" for index in range(1, 11)]
        new_lines = list(old_lines)
        for index in range(changed):
            new_lines[index] = f"needle{index}"
        self.write_pairs(("x.txt", "\n".join(old_lines) + "\n", "\n".join(new_lines) + "\n"))

    def test_locations_counts_and_display_limit(self) -> None:
        self.build_diff()
        for count, top, expected in (
            (False, 20, ("H1", "+ needle0", "new/x.txt:1")),
            (False, 2, ("共 5 行命中，已显示前 2 行，用 --top 看全部",)),
            (True, 20, ("H1", "5 行命中")),
        ):
            with self.subTest(count=count, top=top):
                code, out = capture(q.cmd_diffgrep, keyword="needle", count=count, top=top, page=1)
                self.assertEqual(code, 0)
                for text in expected:
                    self.assertIn(text, out)

    def test_limited_display_still_counts_and_ranks_later_hunks(self) -> None:
        self.write_pairs(("a.js", "old", "flag A"), ("b.js", "old", "flag B1\nflag B2\nflag B3"))
        detail = self.run_q_cli(["diffgrep", "flag", "--top", "1"])
        self.assertIn("H1 new/a.js:1 +", detail)
        self.assertIn("共 4 行命中，已显示前 1 行", detail)
        ranked = self.run_q_cli(["diffgrep", "flag", "--count", "--top", "1"])
        self.assertIn("H2 new/b.js 3 行", ranked)
        self.assertIn("还有 1 个 H# 没列", ranked)

    def test_multi_keyword_keeps_single_outputs(self) -> None:
        self.write_pairs(("x.js", "const limit = 1;\nconst note='稳定';\n",
                          "const limit = 2;\nconst note='稳定';\nconst call = run();\n"))
        terms = ["LIMIT", "run(", "稳定", "limit"]
        for flags in ([], ["--count"], ["--top", "1"]):
            expected = [self.run_q_cli(["diffgrep", term, *flags]).rstrip("\n")
                        for term in terms]
            out = self.run_q_cli(["diffgrep", *terms, *flags])
            self.assertEqual(out, "\n\n".join(expected) + "\n")
        full = self.run_q_cli(["diffgrep", *terms])
        self.assertIn("H1 old/x.js:1 -", full)
        self.assertIn("H1 new/x.js:1 +", full)
        self.assertIn("稳定：0 行命中", full)


class StringsFilterTests(JudgeQueryTestBase):
    """strings --zh / --all：找中文文案不再翻 11 页。"""

    def build_mixed(self, count: int = 8) -> None:
        old_lines = [f'var s{index:02d} = "old{index:02d}";' for index in range(count)]
        new_lines = []
        for index in range(count):
            if index % 2 == 0:
                new_lines.append(f'var s{index:02d} = "中文文案{index:02d}";')
            else:
                new_lines.append(f'var s{index:02d} = "new{index:02d}";')
        old_text, new_text = "\n".join(old_lines), "\n".join(new_lines)
        self.write_pairs(("a.js", old_text + "\n", new_text + "\n"))

    def test_filters_and_limits_on_the_same_material(self) -> None:
        self.build_mixed()
        for flags, present, absent in (
            ({"zh": True}, ("中文文案00",), ("new01",)),
            ({"top": 1, "all": True}, ("中文文案00", "new01"), ("--page",)),
            ({"top": 1}, ("还有",), ("new01",)),
            ({"by_file": True}, ("按文件汇总", "new/a.js", "/ -8"), ()),
        ):
            with self.subTest(flags=flags):
                _, out = capture(q.cmd_strings, **flags)
                for text in present:
                    self.assertIn(text, out)
                for text in absent:
                    self.assertNotIn(text, out)

    def test_binary_fact_line_is_not_reported_as_new_copy(self) -> None:
        """二进制事实行不是文案：不能把「[二进制 图片] ...」算进新增字符串。"""
        write(self.root / "full.diff",
              "--- old/p/logo.png\n"
              "+++ new/p/logo.png\n"
              "@@ -1 +1 @@\n"
              "-[二进制 图片] 内容替换（旧） p/logo.png · 40 字节 · sha256:aaaaaaaaaaaa\n"
              "+[二进制 图片] 内容替换（新） p/logo.png · 55 字节 · sha256:bbbbbbbbbbbb\n")
        _code, out = capture(q.cmd_strings, top=50, file=None, page=1, zh=False, all=True)
        self.assertNotIn("二进制", out)
        self.assertNotIn("图片", out)

    def test_collector_manifest_is_not_treated_as_official_text(self) -> None:
        """工作区根目录的 manifest.json 是采集清单：不能混进 strings / find 的结果。

        它里面只有版本时间、相对路径、sha256，一旦被当成官网原文，模型会看到一堆
        「官网新增的字符串」。任务目录里的 manifest.json 仍照常参与。
        """
        write(self.root / "new/manifest.json",
              '{"file_count": 2, "files": {"a.js": {"sha256": "deadbeef"}}}')
        write(self.root / "new/chat.page/manifest.json", '{"page": "官网自己的清单"}')
        listed = [path.relative_to(self.root).as_posix() for path in q._files("new")]
        self.assertEqual(listed, ["new/chat.page/manifest.json"])

    def test_swapped_text_is_a_change_in_each_file_but_not_globally(self) -> None:
        diff = unified('"下载桌面版"', '"查看详情"', "a.js")
        diff += unified('"查看详情"', '"下载桌面版"', "b.js")
        write(self.root / "full.diff", "\n".join(diff))
        for all_values in (False, True):
            with self.subTest(all_values=all_values):
                args = argparse.Namespace(by_file=True, all=all_values)
                _, result = capture(q.cmd_strings, args)
                self.assertIn("new/a.js  +1 / -1\n  + 查看详情\n  - 下载桌面版", result)
                self.assertIn("new/b.js  +1 / -1\n  + 下载桌面版\n  - 查看详情", result)
        _, result = capture(q.cmd_strings)
        self.assertNotIn("下载桌面版", result)
        self.assertNotIn("查看详情", result)

    def test_strings_grep_filters_before_top_and_invalid_regex_is_literal(self) -> None:
        diff = unified('"before"', '"other"\n"target[1"\n"target[2"', "a.js")
        write(self.root / "full.diff", "\n".join(diff))
        for grep in ("TARGET", "target["):
            result = self.run_q(["strings", "--grep", grep, "--top", "1"])
            self.assertIn("新增字符串 / 文案（2 条）", result)
            self.assertIn("target[1", result)
            self.assertNotIn("target[2", result)
            self.assertNotIn("other", result)
            if grep == "target[":
                self.assertIn("字面量", result)

    def test_guide_keeps_current_and_demotes_backup_commands(self) -> None:
        _, out = capture(q.cmd_guide)
        for text in ("q.py guide", "q.py digest", "file", "diffgrep", "check 查什么",
                     "check analysis.json --review", "find --any", "少用备用",
                     "q.py hunks", "q.py scan"):
            self.assertIn(text, out)
        for retired in ("grep-window", "q.py show", "q.py where", "q.py file"):
            self.assertNotIn(retired, out)

    def test_guide_matches_sandbox_raw_byte_limits(self) -> None:
        """R1-6：q.py 指南不能再教模型按 manifest 摘要核对原始字节。"""
        _, out = capture(q.cmd_guide)
        self.assertNotIn("核原始字节", out)
        self.assertIn("沙箱内无法核对原始字节", out)
        helped = self.run_q_process(["quote", "--help"])
        self.assertEqual(helped.returncode, 0, helped.stderr)
        self.assertNotIn("原始字节请查对应采集快照", helped.stdout)

    def test_help_does_not_list_retired_subcommands(self) -> None:
        proc = subprocess.run([sys.executable, str(Path(q.__file__)), "--help"],
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0)
        command_lines = [line.strip() for line in proc.stdout.splitlines()]
        for retired in ("where", "file", "show"):
            self.assertFalse(any(line.startswith(retired + " ") for line in command_lines))


class DigestTests(JudgeQueryTestBase):
    """digest 是一次拿到规模、归一化后仍有差异和字符串差异的一屏入口。"""

    def build_lines(self, count: int = 10) -> None:
        old_lines = [f'var s{index:02d} = "old{index:02d}";' for index in range(count)]
        new_lines = [f'var s{index:02d} = "中文{index:02d}";' for index in range(count)]
        old_text, new_text = "\n".join(old_lines), "\n".join(new_lines)
        self.write_pairs(("a.js", old_text + "\n", new_text + "\n"))
        write(self.root / "derived.diff", "不应出现在 digest 里的派生变化\n")

    def test_digest_reads_and_parses_one_snapshot_per_call(self) -> None:
        self.build_lines()
        args = argparse.Namespace(full=False, page=1)
        with mock.patch.object(q, "_read", wraps=q._read) as read, \
                mock.patch.object(q, "_parse_diff", wraps=q._parse_diff) as parse:
            code, output = capture(q.cmd_digest, args)
            self.assertEqual(code, 0)
            self.assertEqual(sum(c.args[0].name == "full.diff" for c in read.call_args_list), 1)
            self.assertEqual(parse.call_count, 1)
        for text in (
            "本轮规模", "归一化后仍有差异", "未在上文列出",
            "hunks / get H#", "新增 / 删除字符串", "H1", "中文09",
        ):
            self.assertIn(text, output)
        self.assertNotIn("派生变化", output)
        _, full = capture(q.cmd_digest, full=True, page=1)
        self.assertIn("中文09", full)
        self.build_lines(count=1)
        _, output = capture(q.cmd_digest, args)
        self.assertNotIn("中文09", output)

    def test_digest_bundle_facts_shared_scan_semantics(self) -> None:
        def put(side: str, task: str, payload: object) -> None:
            path = self.root / "derived" / side / task / "bundle_facts.json"
            write(path, payload if isinstance(payload, str) else json.dumps({"bundle": payload}, ensure_ascii=False))

        files = (
            ("new", "task-a", {"i18n_keys": ["sharedKey"], "i18n_language_entries": {"sharedKey": ["来自未配对 task-a"]}}),
            ("old", "task-b", {"i18n_keys": ["oldKey"]}),
            ("new", "task-b", {"i18n_keys": ["sharedKey", "taskBAdded"],
                               "i18n_language_entries": {"sharedKey": ["来自配对 task-b"],
                                                         "taskBAdded": ["B 新增文案"]}}),
            ("old", "task-c", "{broken"),
            ("new", "task-c", {"i18n_language_entries": {"badOldKey": ["旧侧损坏仍保留"]}}),
            ("old", "task-e", {"i18n_keys": ["oldE"]}),
            ("new", "task-e", {"i18n_keys": ["taskEAdded"], "i18n_language_entries": {"taskEAdded": ["E 新增文案"]}}),
            ("old", "task-f", {"i18n_keys": ["oldF"]}),
            ("new", "task-f", "[]"),
            ("old", "task-g", {"i18n_keys": ["oldG"]}),
            ("new", "task-g", []),
            ("new", "task-h", "{}"),
        )
        for side, task, payload in files:
            put(side, task, payload)

        added, entries, derived = q._digest_bundle_facts()
        self.assertEqual(added, ["sharedKey", "taskBAdded", "taskEAdded"])
        self.assertEqual(entries["sharedKey"], ["来自未配对 task-a"])
        self.assertEqual(entries["taskBAdded"], ["B 新增文案"])
        self.assertEqual(entries["badOldKey"], ["旧侧损坏仍保留"])
        self.assertEqual(entries["taskEAdded"], ["E 新增文案"])
        self.assertLess(derived.index("- task-b 新增 i18n 键"),
                        derived.index("- task-e 新增 i18n 键"))
        for task in ("task-c", "task-f", "task-g"):
            self.assertNotIn(task, derived)
        for task, expected in (("task-h", {}), ("task-f", None), ("task-g", None)):
            self.assertEqual(q._load_bundle_facts(self.root / "derived/new" / task / "bundle_facts.json"), expected)

    def test_digest_lists_derived_key_clues_but_labels_them_not_evidence(self) -> None:
        self.build_lines()
        write(self.root / "derived/old/task/bundle_facts.json", json.dumps({
            "bundle": {"i18n_keys": ["oldKey"], "api_paths": []},
        }))
        write(self.root / "derived/new/task/bundle_facts.json", json.dumps({
            "bundle": {"i18n_keys": ["dshKeyRevokeModalDescription"], "api_paths": []},
        }))
        _code, out = capture(q.cmd_digest, full=False, page=1)
        self.assertIn("dshKeyRevokeModalDescription", out)
        self.assertIn("派生事实", out)
        self.assertIn("不是官网原文", out)

    def test_digest_shows_new_i18n_key_with_translation(self) -> None:
        """新增 i18n 键要带译文：只给键名时模型还得自己猜 / 搜。"""
        self.build_lines()
        write(self.root / "derived/old/task/bundle_facts.json", json.dumps({
            "bundle": {"i18n_keys": ["oldKey"], "api_paths": [],
                       "i18n_language_entries": {}},
        }, ensure_ascii=False))
        write(self.root / "derived/new/task/bundle_facts.json", json.dumps({
            "bundle": {
                "i18n_keys": ["dshKeyRevokeModalDescription"],
                "api_paths": [],
                "i18n_language_entries": {
                    "dshKeyRevokeModalDescription": [
                        "This key will be invalidated immediately.",
                        "删除后，该 Key 将立即失效。",
                    ],
                },
            },
        }, ensure_ascii=False))
        _code, out = capture(q.cmd_digest, full=False, page=1)
        self.assertIn("dshKeyRevokeModalDescription", out)
        self.assertIn("This key will be invalidated immediately", out)
        self.assertIn("删除后，该 Key 将立即失效", out)

    def test_digest_surfaces_signal_keys_before_structure_list(self) -> None:
        """整文件新增的 JS 里，关键键名不能因为前面全是 use strict 就看不到。"""
        self.build_lines()
        body = "\n".join(
            ['"use strict";'] * 30
            + ['appleSignIn: "Sign in with Apple ID",',
               'bindWechat: "Bind WeChat",',
               'bannedPageSlogan: "Account suspended",']
        )
        write(self.root / "new/big.js", body + "\n")
        diff = "\n".join(unified("", body, "big.js")) + "\n"
        with (self.root / "full.diff").open("a", encoding="utf-8") as handle:
            handle.write(diff)
        _code, out = capture(q.cmd_digest, full=False, page=1)
        self.assertIn("新增高信号键名", out)
        self.assertIn("appleSignIn", out)
        self.assertIn("bindWechat", out)
        self.assertLess(out.index("appleSignIn"), out.index("## 归一化后仍有差异"))

    def test_digest_previews_chinese_value_for_signal_keys(self) -> None:
        """候选键要带中文文案：只有键名时模型不知道该看哪一条。"""
        self.build_lines()
        body = "\n".join(
            ['"use strict";'] * 30
            + ['deleteAccountMutedUserNotAllowed: "暂时无法注销账号，请在禁言解除后重试",']
        )
        write(self.root / "new/big.js", body + "\n")
        diff = "\n".join(unified("", body, "big.js")) + "\n"
        with (self.root / "full.diff").open("a", encoding="utf-8") as handle:
            handle.write(diff)
        _code, out = capture(q.cmd_digest, full=False, page=1)
        self.assertIn("deleteAccountMutedUserNotAllowed", out)
        self.assertIn("暂时无法注销账号，请在禁言解除后重试", out)
        self.assertIn("同前缀词族", out)

    def test_digest_anchors_added_i18n_key_family_first(self) -> None:
        """新增 i18n 键的同词族文案要放到最前面：只报「新增 1 个键」会漏掉同族五类提示。"""
        self.build_lines()
        old_entries = {"deleteAccountMutedUserNotAllowed": ["暂时无法注销账号，请在禁言解除后重试"]}
        new_entries = {
            "deleteAccountMutedUserNotAllowed": ["暂时无法注销账号，请在禁言解除后重试"],
            "deleteAccountApiBannedNotAllowed": ["暂时无法注销账号，请在 API 禁用解除后重试"],
        }
        write(self.root / "derived/old/task/bundle_facts.json", json.dumps({
            "bundle": {"i18n_keys": list(old_entries), "api_paths": [],
                       "i18n_language_entries": old_entries},
        }, ensure_ascii=False))
        write(self.root / "derived/new/task/bundle_facts.json", json.dumps({
            "bundle": {"i18n_keys": list(new_entries), "api_paths": [],
                       "i18n_language_entries": new_entries},
        }, ensure_ascii=False))
        body = "\n".join(
            ['"use strict";'] * 30
            + ['deleteAccountMutedUserNotAllowed: "暂时无法注销账号，请在禁言解除后重试",',
               'deleteAccountApiBannedNotAllowed: "暂时无法注销账号，请在 API 禁用解除后重试",',
               'appleSignInPopupBlockedToast: "登录弹窗已被浏览器拦截，请允许弹窗后重试",']
        )
        write(self.root / "new/big.js", body + "\n")
        with (self.root / "full.diff").open("a", encoding="utf-8") as handle:
            handle.write("\n".join(unified("", body, "big.js")) + "\n")
        _code, out = capture(q.cmd_digest, full=False, page=1)
        self.assertIn("新增 i18n 键的同词族线索", out)
        self.assertIn("deleteAccount 词族（新增键 deleteAccountApiBannedNotAllowed；new 侧同族 2 个键）", out)
        self.assertIn("请在禁言解除后重试", out)
        self.assertIn("请在 API 禁用解除后重试", out)
        self.assertLess(out.index("新增 i18n 键的同词族线索"), out.index("- appleSignInPopupBlockedToast："))
        self.assertLess(out.index("- deleteAccountApiBannedNotAllowed："), out.index("- appleSignInPopupBlockedToast："))


class LocateAnyTests(JudgeQueryTestBase):
    """find --any：一次定位多个原文片段，替代 grep -n 拼长正则（实测单次 20 万字符）。"""

    def setUp(self) -> None:
        super().setUp()
        write(self.root / "new/a.js",
              "function sB(e){return e}\nconst x = notices:sB(d);\n" + "z" * 4000 + "tail_marker" + "y" * 4000 + "\n")

    def test_multi_search_reports_each_hit_missing_fragment_and_long_column(self) -> None:
        code, out = capture(q.cmd_find, around=50, any=[
            "function sB(", "notices:sB(", "根本没有这个词", "tail_marker"])
        self.assertEqual(code, 0)
        for phrase in ("new/a.js:1", "new/a.js:2", "命中第 1 列", "共 1 处", "（0 处）",
                       "tail_marker", "命中第 4001 列", "本行 8011 字符"):
            self.assertIn(phrase, out)
        self.assertLess(len(out), 1200)


class HunkPagingTests(JudgeQueryTestBase):
    """get 分页按整数个完整 hunk 切：页边界不落在变化块中间（实测 --page 一次没用过）。"""

    def build_big(self) -> None:
        # 每行 2500 字符，改 3 处 → 3 个约 17.5KB 的完整 hunk，合计超过 45KB 单页上限。
        old_lines = [f"{index:04d}" + "x" * 2500 for index in range(1, 41)]
        new_lines = list(old_lines)
        for index in (9, 21, 33):
            new_lines[index] = f"{index:04d}" + "y" * 2500
        old_text, new_text = "\n".join(old_lines), "\n".join(new_lines)
        self.write_pairs(("big.js", old_text + "\n", new_text + "\n"))

    def test_pages_are_whole_hunks_with_footer(self) -> None:
        self.build_big()
        code, first = capture(q.cmd_get, hunks="1-3", ctx=0, page=1)
        self.assertEqual(code, 0)
        self.assertIn("第 1/2 页", first)
        self.assertIn("本页含 H1–H2，下一页从 H3 开始", first)
        code, second = capture(q.cmd_get, hunks="1-3", ctx=0, page=2)
        self.assertEqual(code, 0)
        self.assertIn("第 2/2 页", second)
        self.assertIn("本页含 H3（最后一页）", second)
        # 每页都得是完整块：开头有 ### 标题，且有 @@ 头
        self.assertIn("### H1", first)
        self.assertIn("@@", second)

    def test_page_out_of_range_reports_total(self) -> None:
        self.build_big()
        with self.assertRaises(SystemExit) as caught:
            capture(q.cmd_get, hunks="1-3", ctx=0, page=9)
        self.assertIn("--page 超出范围", str(caught.exception))

    def test_changes_only_drops_context_lines(self) -> None:
        old = "".join(f"line{i}\n" for i in range(1, 11))
        new = old.replace("line5\n", "LINE5\n")
        self.write_pairs(("x.txt", old, new))
        _code, full = capture(q.cmd_get, hunks="H1", ctx=0, page=1)
        _code, only = capture(q.cmd_get, hunks="H1", ctx=0, page=1, changes_only=True)
        self.assertIn("line2", full)
        self.assertNotIn("line2", only)
        self.assertIn("-line5", only)
        self.assertIn("+LINE5", only)
        self.assertIn("@@", only)


class GetSpanTests(JudgeQueryTestBase):
    """整块取不完时按行号 / 字符取一段。

    实测有一块是整文件替换：+1/-1 行、正文 1217 万字符（270 页），整块取等于取不到，
    模型只能自己 dump 到 /tmp 再 sed 切——多花 5~6 次调用。
    """

    def build_wide(self) -> None:
        old = "\n".join(f"line {index}" for index in range(1, 21))
        new = "\n".join(f"LINE {index}" for index in range(1, 21))
        self.write_pairs(("x.txt", old + "\n", new + "\n"))

    def test_lines_keeps_only_that_span(self) -> None:
        self.build_wide()
        code, out = capture(q.cmd_get, hunks="H1", ctx=0, page=1, lines="5-6")
        self.assertEqual(code, 0)
        self.assertIn("只取第 5-6 行", out)
        self.assertIn("line 5", out)
        self.assertIn("LINE 6", out)
        self.assertNotIn("line 7", out)
        self.assertNotIn("LINE 7", out)

    def test_chars_clips_each_body_line(self) -> None:
        old, new = "a" * 200, "b" * 200
        write(self.root / "old/y.txt", old + "\n")
        write(self.root / "new/y.txt", new + "\n")
        write(self.root / "full.diff", "\n".join(unified(old, new, "y.txt")) + "\n")
        code, out = capture(q.cmd_get, hunks="H1", ctx=0, page=1, chars="1-10")
        self.assertEqual(code, 0)
        self.assertIn("按 --chars 只显示第 1-10", out)
        self.assertNotIn("a" * 11, out)
        self.assertNotIn("b" * 11, out)

    def test_volume_header_comes_before_content(self) -> None:
        self.build_wide()
        code, out = capture(q.cmd_get, hunks="H1", ctx=0, page=1)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("【体积】"), out[:80])
        self.assertIn("1 块共", out)

    def test_huge_block_points_at_lines_and_chars(self) -> None:
        old = "".join(f"{index:04d}" + "x" * 2400 + "\n" for index in range(1, 41))
        new = "".join(f"{index:04d}" + "y" * 2400 + "\n" for index in range(1, 41))
        write(self.root / "old/big.txt", old)
        write(self.root / "new/big.txt", new)
        write(self.root / "full.diff", "\n".join(unified(old, new, "big.txt")) + "\n")
        code, out = capture(q.cmd_get, hunks="H1", ctx=0, page=1)
        self.assertEqual(code, 0)
        self.assertIn("【这块很大】", out)
        self.assertIn("--lines", out)

    def test_derived_number_says_where_to_look(self) -> None:
        self.build_wide()
        with self.assertRaises(SystemExit) as caught:
            capture(q.cmd_get, hunks="D3", ctx=0, page=1)
        self.assertIn("派生数据", str(caught.exception))
        self.assertIn("derived.diff", str(caught.exception))


class LinesWhereTests(JudgeQueryTestBase):
    """lines（多个不连续行号）与 where（这行在哪个函数里）。"""

    def setUp(self) -> None:
        super().setUp()
        write(self.root / "new/x.js",
              "".join(f"line{index}\n" for index in range(1, 11)))
        write(self.root / "new/a.js",
              "function foo() {\n"
              "  var x = 1;\n"
              "}\n"
              "\n"
              "function bar() {\n"
              "  foo();\n"
              "}\n")

    def test_lines_takes_scattered_numbers(self) -> None:
        code, out = capture(q.cmd_lines, locator="new/x.js:1,5,9", page=1)
        self.assertEqual(code, 0)
        self.assertIn("     1| line1", out)
        self.assertIn("     5| line5", out)
        self.assertIn("     9| line9", out)
        self.assertNotIn("     2|", out)

    def test_lines_flags_out_of_range(self) -> None:
        code, out = capture(q.cmd_lines, locator="new/x.js:99", page=1)
        self.assertEqual(code, 0)
        self.assertIn("超出范围", out)

    def test_where_reports_enclosing_function(self) -> None:
        code, out = capture(q.cmd_where, locator="new/a.js:6")
        self.assertEqual(code, 0)
        self.assertIn("在 function bar() 内", out)
        self.assertIn("定义在第 5 行", out)

    def test_where_on_definition_line(self) -> None:
        _code, out = capture(q.cmd_where, locator="new/a.js:1")
        self.assertIn("本身就是定义", out)

    def test_where_outside_any_function(self) -> None:
        write(self.root / "new/plain.js", "var a = 1;\nvar b = 2;\n")
        _code, out = capture(q.cmd_where, locator="new/plain.js:2")
        self.assertIn("没有找到函数 / 类定义", out)


class FileOverviewTests(JudgeQueryTestBase):
    """file：按文件名片段收拢该文件全部变化（实测最缺的那个）。"""

    def setUp(self) -> None:
        super().setUp()
        old_a = "\n".join(f"A{index}" for index in range(1, 21))
        new_a = old_a.replace("A5", "A5-CHANGED")
        old_b = "\n".join(f"B{index}" for index in range(1, 21))
        new_b = old_b.replace("B7", "B7-CHANGED")
        self.write_pairs(("a.js", old_a, new_a), ("b.js", old_b, new_b))

    def test_overview_lists_only_that_file(self) -> None:
        code, out = capture(q.cmd_file, needle="a.js", full=False, page=1)
        self.assertEqual(code, 0)
        self.assertIn("共 1 处变化", out)
        self.assertIn("首行摘要", out)
        self.assertIn("H1", out)

    def test_full_expands_changes(self) -> None:
        code, out = capture(q.cmd_file, needle="a.js", full=True, page=1)
        self.assertEqual(code, 0)
        self.assertIn("+A5-CHANGED", out)
        self.assertIn("-A5", out)

    def test_unknown_file_lists_candidates(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            capture(q.cmd_file, needle="nope", full=False, page=1)
        self.assertIn("a.js", str(caught.exception))


class FindWindowTests(JudgeQueryTestBase):
    """find 的窗口必须以命中列为中心，命中词不能被截掉。"""

    def setUp(self) -> None:
        super().setUp()
        self.long_line = "a" * 6000 + "wechatH5Enabled" + "b" * 6000
        write(self.root / "new/x.js", "header\n" + self.long_line + "\ntail\n")
        write(self.root / "old/x.js", "header\nplain\ntail\n")

    def find_args(self, **overrides):
        values = {"pattern": "wechatH5Enabled", "ctx": 1, "limit": 5,
                  "old": False, "full": False, "page": 1}
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_find_reports_column_and_shows_hit(self) -> None:
        code, out = capture(q.cmd_find, self.find_args())
        self.assertEqual(code, 0)
        self.assertIn("命中在第 6001 列", out)
        self.assertIn("wechatH5Enabled", out)

    def test_find_full_prints_entire_line(self) -> None:
        code, out = capture(q.cmd_find, self.find_args(ctx=0, limit=1, full=True))
        self.assertEqual(code, 0)
        self.assertIn(self.long_line, out)


class StringsFileTests(JudgeQueryTestBase):
    """整文件增删时用 --file 只看某个文件里原本有哪些文案。"""

    def setUp(self) -> None:
        super().setUp()
        self.write_pairs(("a.js", 'var x = "old-a";\n', 'var x = "new-a";\n'),
                         ("b.js", 'var y = "old-b";\n', 'var y = "new-b";\n'))

    def test_file_filter_only_returns_that_file(self) -> None:
        code, out = capture(q.cmd_strings, top=50, file="a.js", page=1)
        self.assertEqual(code, 0)
        self.assertIn("new-a", out)
        self.assertNotIn("new-b", out)

    def test_unknown_file_exits(self) -> None:
        with self.assertRaises(SystemExit):
            capture(q.cmd_strings, top=50, file="nope.js", page=1)

    def test_dedup_keeps_stable_order(self) -> None:
        first = capture(q.cmd_strings, top=50, file=None, page=1)[1]
        second = capture(q.cmd_strings, top=50, file=None, page=1)[1]
        self.assertEqual(first, second)


class StatUnpairedDiffTests(JudgeQueryTestBase):
    """整文件新增 / 删除 / 改名只出现在 full.diff 里，不能被滤成「没有内容差异」。"""

    def build_unpaired(self) -> None:
        write(self.root / "old/keep.txt", "same\n")
        write(self.root / "new/keep.txt", "same\n")
        write(self.root / "old/gone.txt", "g1\ng2\n")
        write(self.root / "new/added.txt", "a1\na2\n")
        write(self.root / "old/oldname.js", "ctx\nold line\n")
        write(self.root / "new/newname.js", "ctx\nnew line\n")
        write(self.root / "full.diff", "\n".join([
            "--- /dev/null", "+++ new/added.txt", "@@ -0,0 +1,2 @@", "+a1", "+a2",
            "--- old/gone.txt", "+++ /dev/null", "@@ -1,2 +0,0 @@", "-g1", "-g2",
            "--- old/oldname.js", "+++ new/newname.js",
            "# 这是改名：old/oldname.js → new/newname.js（文件名变了）",
            "@@ -1,2 +1,2 @@", " ctx", "-old line", "+new line",
        ]) + "\n")

    def test_unpaired_files_are_listed_as_differences(self) -> None:
        self.build_unpaired()
        _code, out = capture(q.cmd_stat)
        self.assertNotIn("没有内容差异", out)
        self.assertIn("配对文件 1 个：0 个有差异、1 个内容一致", out)
        self.assertIn("整文件新增 2 个", out)
        # 改名在按路径比对里是一增一删，两个方向都要出现。
        self.assertIn("整文件删除 2 个", out)
        self.assertIn("new/added.txt", out)
        self.assertIn("new/newname.js", out)
        self.assertIn("old/gone.txt", out)

        self.assertIn("? ->", out)
        self.assertNotIn("/dev/null", out)

    def test_only_whole_file_delete_still_reports_difference(self) -> None:
        write(self.root / "old/only.txt", "x\ny\n")
        (self.root / "new").mkdir()
        write(self.root / "full.diff", "\n".join([
            "--- old/only.txt", "+++ /dev/null", "@@ -1,2 +0,0 @@", "-x", "-y"]) + "\n")
        _code, out = capture(q.cmd_stat)
        self.assertNotIn("没有内容差异", out)
        self.assertIn("整文件删除 1 个", out)
        self.assertIn("old/only.txt", out)

    def test_identical_workspace_still_says_no_difference(self) -> None:
        write(self.root / "old/a.txt", "same\n")
        write(self.root / "new/a.txt", "same\n")
        _code, out = capture(q.cmd_stat)
        self.assertIn("没有内容差异", out)


class OffsetHunkSpanTests(JudgeQueryTestBase):
    """替换型 hunk 的旧 / 新行号有偏移时，--lines 不能只留一侧。"""

    def build_offset(self) -> None:
        old_lines = [f"O{index}" for index in range(1, 61)]
        old_lines[46], old_lines[47], old_lines[48] = "ctx47", "OLD48", "ctx49"
        new_lines = [f"N{index}" for index in range(1, 71)]
        new_lines[66], new_lines[67], new_lines[68] = "ctx47", "NEW68", "ctx49"
        write(self.root / "old/x.txt", "\n".join(old_lines) + "\n")
        write(self.root / "new/x.txt", "\n".join(new_lines) + "\n")
        write(self.root / "full.diff", "\n".join([
            "--- old/x.txt", "+++ new/x.txt", "@@ -47,3 +67,3 @@",
            " ctx47", "-OLD48", "+NEW68", " ctx49"]) + "\n")

    def get(self, lines: str, **overrides):
        values = {"hunks": "H1", "ctx": 0, "page": 1, "lines": lines}
        values.update(overrides)
        return capture(q.cmd_get, **values)

    def test_new_side_range_keeps_deleted_line(self) -> None:
        self.build_offset()
        code, out = self.get("67-69")
        self.assertEqual(code, 0)
        self.assertIn("-OLD48", out)
        self.assertIn("+NEW68", out)
        self.assertIn("ctx47", out)
        self.assertIn("ctx49", out)

    def test_old_side_range_keeps_context(self) -> None:
        self.build_offset()
        code, out = self.get("47-49")
        self.assertEqual(code, 0)
        self.assertIn("-OLD48", out)
        self.assertIn("ctx47", out)
        self.assertIn("ctx49", out)

    def test_changes_only_keeps_both_sides(self) -> None:
        self.build_offset()
        _code, out = self.get("67-69", changes_only=True)
        self.assertIn("-OLD48", out)
        self.assertIn("+NEW68", out)

    def test_span_note_says_either_side_counts(self) -> None:
        self.build_offset()
        _code, out = self.get("67-69")
        self.assertIn("新旧行号命中任一侧即保留", out)


class ReplayHintTests(unittest.TestCase):
    """翻页提示必须是「把这条命令原样再跑一遍」：决定输出内容的参数一个都不能丢。"""

    CASES = (
        ["stat", "--top", "300", "--files"],
        ["scan", "--top", "5", "--lines", "2"],
        ["hunks", "--top", "7"],
        ["strings", "--by-file", "--zh"],
        ["strings", "--top", "3", "--file", "app.js"],
        ["find", "--any", "needle", "两个 字", "--around", "10", "--limit", "50"],
        ["find", "needle", "--old", "--new", "--limit", "3"],
        ["find", "needle", "--old", "--ctx", "6"],
        ["find", "it's", "--limit", "2"],
        ["diffgrep", "needle", "--count", "--top", "1"],
        ["diffgrep", "needle", "--top", "2"],
        ["ctx", "new/app.js", "50", "40", "--both"],
        ["range", "new/app.js:1-200", "--chars", "1-40"],
        ["usages", "wechatH5Enabled", "--old", "--limit", "2"],
        ["quote", "new/app.js:1-2", "--chars", "1-20"],
        ["lines", "new/app.js:1,5"],
        ["file", "app.js", "--full"],
        ["get", "H1", "--lines", "1-2", "--chars", "1-20"],
    )

    def test_replay_keeps_every_argument(self) -> None:
        for argv in self.CASES:
            with self.subTest(argv=argv):
                hint = q._hint(argparse.Namespace(replay=q._replay(argv)))
                self.assertEqual(shlex.split(hint)[2:], argv)

    def test_page_is_dropped_so_emit_can_rewrite_it(self) -> None:
        cases = (
            (["stat", "--page", "3"], ["stat"]),
            (["stat", "--files", "--page=3"], ["stat", "--files"]),
            (["find", "--page=3", "--", "--page=literal"], ["find", "--", "--page=literal"]),
            (["find", "--page", "3", "--", "--page"], ["find", "--", "--page"]),
        )
        for argv, expected in cases:
            with self.subTest(argv=argv):
                hint = q._hint(argparse.Namespace(replay=q._replay(argv)))
                self.assertEqual(shlex.split(hint)[2:], expected)


class PaginationHintTests(JudgeQueryTestBase):
    """按「看下一页」重跑要拿到同一份分页的第 2 页，参数一个不能丢。

    分页阈值临时调小：否则每个命令都要造 45KB 输出才能翻页。
    """

    def setUp(self) -> None:
        super().setUp()
        limit = q.OUTPUT_LIMIT
        q.OUTPUT_LIMIT = 600
        self.addCleanup(setattr, q, "OUTPUT_LIMIT", limit)

    def next_page(self, out: str) -> tuple[list[str], int]:
        match = re.search(r"看下一页：(.+?) --page (\d+)", out)
        self.assertIsNotNone(match, out[-500:])
        return shlex.split(match.group(1))[2:], int(match.group(2))

    def assert_cli_hint_replays(self, argv: list[str]) -> None:
        replay, page = self.next_page(self.run_q_cli(argv))
        self.assertEqual(replay, argv)
        self.assertEqual(page, 2)
        self.assertIn("第 2/", self.run_q_cli([*replay, "--page", str(page)]))

    def assert_hint_replays(self, argv: list[str]) -> None:
        replay, page = self.next_page(self.run_q(argv))
        self.assertEqual(replay, argv)
        self.assertEqual(page, 2)
        self.assertIn("第 2/", self.run_q(replay + ["--page", str(page)]))

    def test_stat_keeps_top_and_files(self) -> None:
        for index in range(20):
            write(self.root / f"old/noise/{index:02d}.txt", "same\n")
            write(self.root / f"new/noise/{index:02d}.txt", "same\n")
        self.write_pairs(("app.js", "one\ntwo\n", "one\nTWO\n"))
        self.assert_hint_replays(["stat", "--top", "300", "--files"])

    def test_diffgrep_keeps_all_terms_and_flags(self) -> None:
        rows = "\n".join(f"needle keep row {n:03d} " + "中" * 400 for n in range(50))
        self.write_pairs(("long.txt", "old", rows))
        self.assert_cli_hint_replays(["diffgrep", "needle", "keep row", "--top", "25"])

    def test_range_keeps_chars(self) -> None:
        lines = [f"{index:03d}" + "z" * 60 for index in range(1, 101)]
        write(self.root / "new/big.txt", "\n".join(lines) + "\n")
        self.assert_hint_replays(["range", "new/big.txt:1-100", "--chars", "1-30"])

    def test_find_keeps_limit(self) -> None:
        lines = [f"hit needle row {index:03d}" for index in range(1, 41)]
        write(self.root / "new/hits.txt", "\n".join(lines) + "\n")
        self.assert_hint_replays(["find", "needle", "--limit", "50"])

    def test_rollover_keeps_css_custom_property_literal(self) -> None:
        rows = "\n".join(f".item-{i} {{ --theme-accent: teal; }} " + "😀" * 600
                         for i in range(50))
        self.write_pairs(("styles.css", "body {}", rows))
        for argv in (["diffgrep", "--top", "30"], ["find", "--limit", "30"]):
            with self.subTest(argv=argv):
                tail = ["--", "--theme-accent"]
                expected = [*argv, "--page", "2", *tail]
                first = self.run_q_cli([*argv, *tail])
                hint = next(line.removeprefix("看下一页：") for line in first.splitlines()
                            if line.startswith("看下一页："))
                self.assertEqual(shlex.split(hint)[2:], expected)
                second = self.run_q_cli(shlex.split(hint)[2:])
                self.assertIn("第 2/", second)
                prev = next(line.removeprefix("看上一页：") for line in second.splitlines()
                            if line.startswith("看上一页："))
                self.assertEqual(self.run_q_cli(shlex.split(prev)[2:]), first)

    def test_ctx_keeps_span(self) -> None:
        lines = [f"{index:03d} " + "c" * 60 for index in range(1, 201)]
        write(self.root / "new/long.txt", "\n".join(lines) + "\n")
        self.assert_hint_replays(["ctx", "new/long.txt", "100", "40"])

    def test_strings_by_file_keeps_flags(self) -> None:
        parts: list[str] = []
        for index in range(8):
            old = "\n".join(f'"k{row}": "旧文案 {index}{row}"' for row in range(5))
            new = "\n".join(f'"k{row}": "新文案 {index}{row}"' for row in range(5))
            write(self.root / f"old/f{index}.json", "{\n" + old + "\n}\n")
            write(self.root / f"new/f{index}.json", "{\n" + new + "\n}\n")
            parts += unified(old, new, f"f{index}.json")
        write(self.root / "full.diff", "\n".join(parts) + "\n")
        self.assert_hint_replays(["strings", "--by-file", "--zh"])

    def test_usages_keeps_limit(self) -> None:
        lines = [f"wechatH5Enabled = {index};" for index in range(1, 41)]
        write(self.root / "new/flags.js", "\n".join(lines) + "\n")
        self.assert_hint_replays(["usages", "wechatH5Enabled", "--limit", "50"])
        self.assert_hint_replays(["usages", "wechatH5Enabled"])


class CliCompatibilityTests(JudgeQueryTestBase):
    """三轮回放里可复现的参数兼容与定向报错。"""

    def test_diffgrep_limit_is_equivalent_to_top(self) -> None:
        old_lines = [f"line {index}" for index in range(1, 11)]
        new_lines = list(old_lines)
        for index in range(5):
            new_lines[index] = f"needle {index}"
        self.write_pairs((
            "x.txt",
            "\n".join(old_lines) + "\n",
            "\n".join(new_lines) + "\n",
        ))

        top = self.run_q_process(["diffgrep", "needle", "--top", "2"])
        limit = self.run_q_process(["diffgrep", "needle", "--limit", "2"])
        self.assertEqual(top.returncode, 0, top.stderr)
        self.assertEqual(limit.returncode, 0, limit.stderr)
        self.assertEqual(limit.stdout, top.stdout)
        self.assertIn("共 5 行命中，已显示前 2 行", limit.stdout)

        help_result = self.run_q_process(["diffgrep", "--help"])
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--top", help_result.stdout)
        self.assertIn("--limit", help_result.stdout)

    def test_usages_accepts_space_separated_words_and_explicit_new(self) -> None:
        self.write_pairs((
            "x.js",
            "function oldOnly() {}\nfunction shared() {}\n",
            "function newOnly() {}\nfunction shared() {}\nfunction third() {}\n",
        ))

        default = self.run_q_process(["usages", "oldOnly", "newOnly"])
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertNotIn("[old]", default.stdout)
        self.assertIn("=== newOnly ===", default.stdout)
        self.assertNotIn("old/x.js", default.stdout)

        explicit_new = self.run_q_process(
            ["usages", "oldOnly,newOnly", "third", "--new"])
        self.assertEqual(explicit_new.returncode, 0, explicit_new.stderr)
        self.assertNotIn("[old]", explicit_new.stdout)
        self.assertIn("=== third ===", explicit_new.stdout)
        self.assertNotIn("old/x.js", explicit_new.stdout)

        old = self.run_q_process(["usages", "oldOnly", "newOnly", "--old"])
        self.assertEqual(old.returncode, 0, old.stderr)
        self.assertIn("[old]", old.stdout)
        self.assertIn("[new]", old.stdout)
        self.assertIn("old/x.js", old.stdout)
        self.assertIn("new/x.js", old.stdout)

        both = self.run_q_process(
            ["usages", "oldOnly", "--old", "--new"])
        self.assertEqual(both.returncode, 0, both.stderr)
        self.assertIn("[old]", both.stdout)
        self.assertIn("[new]", both.stdout)

    def test_trace_rejects_old_without_silently_changing_scope(self) -> None:
        self.write_pairs(("x.js", "needle old\n", "needle new\n"))

        rejected = self.run_q_process(
            ["trace", "needle", "--old", "--limit", "5"])
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("trace 默认同时搜索 old/ 和 new/", rejected.stderr)
        self.assertIn("--old", rejected.stderr)
        self.assertIn("不支持", rejected.stderr)
        self.assertIn("单侧", rejected.stderr)
        self.assertIn("去掉 --old", rejected.stderr)

        normal = self.run_q_process(["trace", "needle", "--limit", "5"])
        self.assertEqual(normal.returncode, 0, normal.stderr)
        self.assertIn("[old/]", normal.stdout)
        self.assertIn("[new/]", normal.stdout)

        help_result = self.run_q_process(["trace", "--help"])
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertNotIn("--old", help_result.stdout)
        self.assertNotIn("--new", help_result.stdout)

    def test_find_rejects_multiple_bare_words_with_actionable_help(self) -> None:
        self.write_pairs(("x.txt", "needle other\n", "needle other\n"))

        rejected = self.run_q_process(
            ["find", "needle", "other", "--old", "--new", "--ctx", "1"])
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("find 一次只接受一个位置搜索词", rejected.stderr)
        self.assertIn("find --any", rejected.stderr)
        self.assertIn("trace", rejected.stderr)
        self.assertIn("--old/--new/--ctx", rejected.stderr)

        single = self.run_q_process(
            ["find", "needle", "--old", "--new", "--ctx", "1"])
        self.assertEqual(single.returncode, 0, single.stderr)
        self.assertIn("旧/新 左右对照", single.stdout)

        multi = self.run_q_process(
            ["find", "--any", "needle", "other", "--old", "--new"])
        self.assertEqual(multi.returncode, 0, multi.stderr)
        self.assertIn("按字面量定位 2 个片段", multi.stdout)

    def test_diffgrep_count_requires_keyword_with_specific_error(self) -> None:
        self.write_pairs(("x.txt", "old\n", "needle\n"))

        missing = self.run_q_process(["diffgrep", "--count"])
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout, "")
        self.assertIn("diffgrep 至少给一个关键词", missing.stderr)
        self.assertIn("q.py diffgrep 关键词 --count", missing.stderr)

        valid = self.run_q_process(["diffgrep", "needle", "--count"])
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertIn("行命中", valid.stdout)

    def test_chars_and_lines_keep_semantics_with_clear_format_errors(self) -> None:
        self.write_pairs(("x.txt", "alpha\nbeta\n", "alpha\nBETA\n"))

        bad_quote = self.run_q_process(
            ["quote", "new/x.txt:1", "--chars", "2"])
        self.assertNotEqual(bad_quote.returncode, 0)
        self.assertIn("--chars", bad_quote.stderr)
        self.assertIn("80-80", bad_quote.stderr)

        bad_lines = self.run_q_process(
            ["get", "H1", "--lines", "1-2,2-3"])
        self.assertNotEqual(bad_lines.returncode, 0)
        self.assertIn("--lines", bad_lines.stderr)
        self.assertIn("连续区间", bad_lines.stderr)
        self.assertIn("range", bad_lines.stderr)

        bad_get_chars = self.run_q_process(
            ["get", "H1", "--lines", "1-2", "--chars", "2"])
        self.assertNotEqual(bad_get_chars.returncode, 0)
        self.assertIn("--chars", bad_get_chars.stderr)
        self.assertIn("80-80", bad_get_chars.stderr)

        valid = self.run_q_process(
            ["get", "H1", "--lines", "1-2", "--chars", "1-4"])
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertIn("### H1", valid.stdout)

    def test_guide_keeps_pagination_and_usages_boundary_guidance(self) -> None:
        guide = self.run_q_process(["guide"])
        self.assertEqual(guide.returncode, 0, guide.stderr)
        self.assertIn("单次只给一个词", guide.stdout)
        self.assertIn("无需 --old/--new", guide.stdout)
        self.assertIn("[--page 1]", guide.stdout)
        self.assertIn("--top N|--limit N", guide.stdout)
        self.assertIn("标识符可逗号或空格分隔", guide.stdout)
        self.assertIn("同一行两者都有时归定义，旧侧零命中不能证明新增", guide.stdout)


if __name__ == "__main__":
    unittest.main()
