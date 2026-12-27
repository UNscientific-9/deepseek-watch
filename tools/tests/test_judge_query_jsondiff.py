from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

from tools.tests.test_judge_query import JudgeQueryTestBase


class JsonDiffCliTests(JudgeQueryTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.base = self.root
        self.root = self.base / "workspace"
        self.root.mkdir()

    def write(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_json(self, relative: str, value: object) -> Path:
        return self.write(
            relative,
            json.dumps(value, ensure_ascii=False, separators=(",", ":")),
        )

    def run_cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.run_q_process(list(arguments))

    def run_ok(self, *arguments: str) -> str:
        result = self.run_cli(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def make_symlink(self, source: Path, target: Path, *, is_directory: bool = False) -> None:
        try:
            os.symlink(source, target, target_is_directory=is_directory)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"当前环境无法创建符号链接：{exc}")

    def test_reports_changes_with_escaped_pointers_and_type_safety(self) -> None:
        self.write_json("old/a.json", {
            "same": False,
            "removed": {"x": 1},
            "changed": "old",
            "typed": 1,
            "flag": False,
            "a/b": {"m~n": "old"},
            "empty": None,
        })
        self.write_json("new/a.json", {
            "same": False,
            "added": [1, 2],
            "changed": "new",
            "typed": "1",
            "flag": 0,
            "a/b": {"m~n": "new"},
            "empty": None,
        })

        output = self.run_ok("jsondiff", "old/a.json", "new/a.json")

        self.assertIn("汇总：差异 6（新增 1 / 删除 1 / 值变化 2 / 类型变化 2）", output)
        self.assertIn("[新增] /added：[1,2]", output)
        self.assertIn('[删除] /removed：{"x":1}', output)
        self.assertIn('[值变化] /changed："old" → "new"', output)
        self.assertIn('[类型变化] /typed：1 (number) → "1" (string)', output)
        self.assertIn("[类型变化] /flag：false (boolean) → 0 (number)", output)
        self.assertIn('[值变化] /a~1b/m~0n："old" → "new"', output)
        self.assertNotIn("/same", output)
        self.assertIn("数组按下标比较", output)
        self.assertIn("仅作定位", output)
        self.assertIn("请回原文件核对", output)

    def test_arrays_compare_by_index(self) -> None:
        self.write_json("old/a.json", {
            "items": [{"x": 1}, 2, 3],
            "gone": [1, 2, 3],
        })
        self.write_json("new/a.json", {
            "items": [{"x": 2}, 2, 4, 5],
            "gone": [1, 2],
        })

        output = self.run_ok("jsondiff", "old/a.json", "new/a.json")

        self.assertIn("汇总：差异 4（新增 1 / 删除 1 / 值变化 2 / 类型变化 0）", output)
        self.assertIn("[值变化] /items/0/x：1 → 2", output)
        self.assertIn("[值变化] /items/2：3 → 4", output)
        self.assertIn("[新增] /items/3：5", output)
        self.assertIn("[删除] /gone/2：3", output)
        self.assertNotIn("/items：", output)
        self.assertLess(output.index("/items/0/x"), output.index("/items/2"))
        self.assertLess(output.index("/items/3"), output.index("/gone/2"))

    def test_duplicate_keys_are_rejected_with_escaped_pointer(self) -> None:
        duplicate = '{"a/b":{"m~n":1,"m~n":2}}'
        valid = '{"ok":1}'
        for old_text, new_text, side in (
                (duplicate, valid, "旧侧"),
                (valid, duplicate, "新侧")):
            with self.subTest(side=side):
                self.write("old/a.json", old_text)
                self.write("new/a.json", new_text)
                result = self.run_cli("jsondiff", "old/a.json", "new/a.json")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(side, result.stderr)
                self.assertIn("重复键", result.stderr)
                self.assertIn("/a~1b/m~0n", result.stderr)

    def test_rejects_paths_outside_workspace_without_reading(self) -> None:
        marker = "OUTSIDE_MARKER_NEVER_PRINT"
        outside = self.base / "outside.json"
        outside.write_text(
            json.dumps({"secret": marker, "x": 1}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.write_json("old/a.json", {"x": 1})
        self.write_json("new/a.json", {"x": 2})
        cases = (
            ("../outside.json", "new/a.json"),
            (str(outside), "new/a.json"),
            ("old/a.json", str(outside)),
        )
        for old_arg, new_arg in cases:
            with self.subTest(old_arg=old_arg, new_arg=new_arg):
                result = self.run_cli("jsondiff", old_arg, new_arg)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("工作区外", result.stderr)
                self.assertNotIn(marker, result.stdout + result.stderr)

    def test_paths_are_limited_to_matching_old_and_new_sides(self) -> None:
        self.write_json("old/a.json", {"x": 1})
        self.write_json("new/a.json", {"x": 2})
        self.write_json("other/a.json", {"x": 1})
        cases = (
            ("new/a.json", "new/a.json", "old/"),
            ("old/a.json", "old/a.json", "new/"),
            ("other/a.json", "new/a.json", "old/"),
            ("old/a.json", "other/a.json", "new/"),
            ("a.json", "new/a.json", "old/"),
            ("old/a.json", "a.json", "new/"),
        )
        for old_arg, new_arg, expected_side in cases:
            with self.subTest(old_arg=old_arg, new_arg=new_arg):
                result = self.run_cli("jsondiff", old_arg, new_arg)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    f"路径必须位于 {expected_side} 下",
                    result.stderr,
                )

        output = self.run_ok(
            "jsondiff",
            str(self.root / "old" / "a.json"),
            str(self.root / "new" / "a.json"),
        )
        self.assertIn("[值变化] /x：1 → 2", output)

    def test_collector_manifests_rejected_but_nested_task_manifest_allowed(self) -> None:
        marker = "MANIFEST_MARKER_NEVER_PRINT"
        self.write("manifest.json", f'{{"secret":"{marker}","broken":')
        self.write_json("old/manifest.json", {"secret": marker, "x": 1})
        self.write_json("new/manifest.json", {"secret": marker, "x": 1})
        self.write_json("old/a.json", {"x": 1})
        self.write_json("new/a.json", {"x": 2})
        cases = (
            ("manifest.json", "new/a.json"),
            ("./manifest.json", "new/a.json"),
            ("old/a.json", "manifest.json"),
            ("old/a.json", str(self.root / "manifest.json")),
            ("old/manifest.json", "new/a.json"),
            ("old/a.json", "new/manifest.json"),
        )
        for old_arg, new_arg in cases:
            with self.subTest(old_arg=old_arg, new_arg=new_arg):
                result = self.run_cli("jsondiff", old_arg, new_arg)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("根采集清单", result.stderr)
                self.assertNotIn(marker, result.stdout + result.stderr)
                if old_arg in ("manifest.json", "./manifest.json") or new_arg == str(
                        self.root / "manifest.json"):
                    self.assertNotIn("不是合法 JSON", result.stderr)

        self.write_json("old/任务/manifest.json", {"x": 1})
        self.write_json("new/任务/manifest.json", {"x": 2})
        output = self.run_ok(
            "jsondiff",
            "old/任务/manifest.json",
            "new/任务/manifest.json",
        )
        self.assertIn("[值变化] /x：1 → 2", output)

    def test_rejects_symlink_file_without_reading_target(self) -> None:
        marker = "SYMLINK_FILE_MARKER_NEVER_PRINT"
        target = self.base / "target.json"
        target.write_text(json.dumps({"secret": marker, "x": 1}), encoding="utf-8")
        link = self.root / "old" / "link.json"
        link.parent.mkdir(parents=True, exist_ok=True)
        self.make_symlink(target, link)
        self.write_json("new/a.json", {"x": 1})

        result = self.run_cli("jsondiff", "old/link.json", "new/a.json")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("符号链接", result.stderr)
        self.assertNotIn(marker, result.stdout + result.stderr)

    def test_rejects_symlink_parent_without_reading_target(self) -> None:
        marker = "SYMLINK_DIR_MARKER_NEVER_PRINT"
        target = self.base / "target-dir"
        target.mkdir()
        (target / "a.json").write_text(
            json.dumps({"secret": marker, "x": 1}),
            encoding="utf-8",
        )
        link = self.root / "old" / "linked"
        link.parent.mkdir(parents=True, exist_ok=True)
        self.make_symlink(target, link, is_directory=True)
        self.write_json("new/a.json", {"x": 1})

        result = self.run_cli("jsondiff", "old/linked/a.json", "new/a.json")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("符号链接", result.stderr)
        self.assertNotIn(marker, result.stdout + result.stderr)

    def test_identical_json_with_different_key_order_is_zero_diff(self) -> None:
        self.write("old/a.json", '{"a":1,"b":[true,{"x":"中"}]}')
        self.write("new/a.json", '{"b":[true,{"x":"中"}],"a":1}')

        output = self.run_ok("jsondiff", "old/a.json", "new/a.json")

        self.assertIn("汇总：差异 0（新增 0 / 删除 0 / 值变化 0 / 类型变化 0）", output)
        self.assertIn("未发现差异", output)

    def test_numeric_precision_is_preserved_without_float_conversion(self) -> None:
        huge_old = "9" * 5000
        huge_new = "9" * 4999 + "8"
        self.write(
            "old/a.json",
            '{"high":0.1000000000000000000000000000000000001,'
            f'"huge_int":{huge_old},'
            '"large_exponent":1e400,'
            '"same_value":1.0,'
            '"same_exponent":1e2,'
            '"zeros":-0.0}',
        )
        self.write(
            "new/a.json",
            '{"high":0.1,'
            f'"huge_int":{huge_new},'
            '"large_exponent":1e401,'
            '"same_value":1,'
            '"same_exponent":100,'
            '"zeros":0}',
        )

        output = self.run_ok("jsondiff", "old/a.json", "new/a.json")

        self.assertIn("汇总：差异 3（新增 0 / 删除 0 / 值变化 3 / 类型变化 0）", output)
        self.assertIn(
            "[值变化] /high：0.1000000000000000000000000000000000001 → 0.1",
            output,
        )
        self.assertIn(f"[值变化] /huge_int：{huge_old} → {huge_new}", output)
        self.assertIn("[值变化] /large_exponent：1e400 → 1e401", output)
        for unchanged in ("/same_value", "/same_exponent", "/zeros"):
            self.assertNotIn(unchanged, output)

    def test_max_lines_is_explicit_and_reports_total(self) -> None:
        old = {f"k{index}": index for index in range(6)}
        new = {f"k{index}": index + 10 for index in range(6)}
        self.write_json("old/a.json", old)
        self.write_json("new/a.json", new)

        output = self.run_ok(
            "jsondiff", "old/a.json", "new/a.json", "--max-lines", "3",
        )

        self.assertIn("已按 --max-lines 3", output)
        self.assertIn("原输出共 10 行", output)
        self.assertIn("[值变化] /k0：0 → 10", output)
        self.assertNotIn("/k1", output)

        invalid = self.run_cli(
            "jsondiff", "old/a.json", "new/a.json", "--max-lines", "0",
        )
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("--max-lines 必须是正整数", invalid.stderr)

    def test_page_splits_large_output_and_replays_command(self) -> None:
        old = {f"k{index:03d}": "a" * 120 for index in range(260)}
        new = {f"k{index:03d}": "b" * 120 for index in range(260)}
        self.write_json("old/a.json", old)
        self.write_json("new/a.json", new)

        first = self.run_ok(
            "jsondiff", "old/a.json", "new/a.json", "--page", "1",
        )
        second = self.run_ok(
            "jsondiff", "old/a.json", "new/a.json", "--page", "2",
        )

        self.assertIn("【第 1/", first)
        self.assertIn("看下一页：", first)
        self.assertIn("--page 2", first)
        self.assertIn("【第 2/", second)
        self.assertIn("看上一页：", second)
        self.assertNotEqual(first, second)


if __name__ == "__main__":
    unittest.main()
