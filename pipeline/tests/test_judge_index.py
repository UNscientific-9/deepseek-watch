from __future__ import annotations

import re
import unittest
from pathlib import Path

from pipeline import judge_agent, judge_index
from pipeline.tests import support


def _content(total: int, changes: dict[int, str] | None = None) -> bytes:
    lines = [f"const value{index} = {index};" for index in range(1, total + 1)]
    for number, text in (changes or {}).items():
        lines[number - 1] = text
    return ("\n".join(lines) + "\n").encode("utf-8")


def _pairs(count: int, rename_count: int, double_count: int):
    pairs = []
    for index in range(count):
        renamed = index < rename_count
        old_name = (
            f"files/platform.page/assets/js/{index:02x}959ae65cd3-{2679 + index}.f5ad16022e.js"
            if renamed else f"files/platform.page/section-{index}.json"
        )
        new_name = (
            f"files/platform.page/assets/js/{index:02x}d89f5daa-{1166 + index}.1b5de69e3a.js"
            if renamed else old_name
        )
        changes = {
            5: (
                f'const copy{index} = "新提示文案：功能入口与状态说明更新，'
                '保留全部原文上下文，并核对全部提示与状态，补充上下文与定位";'
            )
        }
        if index < double_count:
            changes[34] = (
                f'const later{index} = "后续分支：校验提示与错误文案同步调整，便于定位原文";'
            )
        pairs.append((old_name, new_name, _content(45), _content(45, changes)))
    return pairs


def _parse_spot(line: str, detailed: bool) -> tuple[str, str, tuple[str, ...]]:
    parts = line[2:-2].rsplit(" | ", 7 if detailed else 3)
    number, name = parts[0].split(" | ", 1)
    return number, name, tuple(parts[1:])


def _spot_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if re.match(r"^\| H\d+ \|", line)]


def _fixture(*, detailed: bool, renames: bool = True,
             repeats: int = 90) -> tuple[str, list[tuple[str, str, str, str]]]:
    rename_rows = [
        (
            'old/files/普通 目录/old|name`quote"[1]→甲.js',
            'new/files/普通 目录/new|name`quote"[1]→乙.js',
            "+1/-1",
            "H1、H2",
        ),
        (
            "old/files/普通/另一旧.js",
            "new/files/普通/另一新.js",
            "+1/-1",
            "H3",
        ),
    ] if renames else []
    lines = [
        "# 变化索引",
        "",
        "> 原文归属：以下 H# 全部是官网原文变化；提示与警告不得丢弃。",
        "",
        "> 警告：格式化引擎差异仅供参考。",
        "",
    ]
    if rename_rows:
        lines += [
            f"## 改名：{len(rename_rows)} 个文件换了名字（不是「删一个 + 加一个」）",
            "",
            "| 旧路径 | 新路径 | 内容差异 | 编号 |",
            "|---|---|---|---|",
            *(f"| {old} | {new} | {amount} | {label} |"
              for old, new, amount, label in rename_rows),
            "",
        ]
    lines += [
        "## 逐处索引（官网原文）",
        "",
        "> 提示：逐处表顺序即原文顺序。",
        "",
    ]
    if detailed:
        lines += [
            "| H# | 文件 | 旧行 | 新行 | 规模 | 形态 | 摘要 | 新增串 | 所在位置 |",
            "|---:|---|---:|---:|---:|---|---|---:|---|",
        ]
    else:
        lines += [
            "| H# | 文件 | 规模 | 形态 | 身份 |",
            "|---:|---|---:|---|---|",
        ]
    names = ["files/platform.page/manifest.json"] * repeats
    names += [new[len("new/"):] for _, new, _, _ in rename_rows]
    for number, name in enumerate(names, start=1):
        if detailed:
            lines.append(
                f"| H{number} | {name} | {number} | {number} | +1/-1 | 替换 "
                f"| 摘要\\|含竖线 {number} | 3 | 数据文件 · 锚点\\|甲 |")
        else:
            lines.append(f"| H{number} | {name} | +1/-1 | 替换 | 数据文件 |")
    lines += ["", "> 提示：以上顺序不得改变。", ""]
    return "\n".join(lines) + "\n", rename_rows


class JudgeIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = support.temp_dir("judge-index-")
        self.addCleanup(support.cleanup, self._tmp)

    def _build(self, pairs, name: str) -> tuple[Path, dict]:
        dest = self._tmp / name
        metadata = judge_agent.build_workspace(
            dest, task_id="t", source="s", level=0, reasons=["验证"], pairs=pairs)
        return dest, metadata

    def test_small_real_workspace_keeps_original_index(self) -> None:
        dest, metadata = self._build(_pairs(3, 1, 1), "small")
        self.assertEqual(metadata["stats"]["official"]["files"], 3)
        index = (dest / "index.md").read_text(encoding="utf-8")
        self.assertEqual(judge_index.compact_index(index), index)
        self.assertEqual((dest / "index.md").read_text(encoding="utf-8"), index)

    def test_large_real_workspace_compresses_90_files_175_changes(self) -> None:
        dest, metadata = self._build(_pairs(90, 88, 85), "large")
        official = metadata["stats"]["official"]
        self.assertEqual(
            (official["files"], official["changed_files"], official["changes"]),
            (90, 90, 175))
        index = (dest / "index.md").read_text(encoding="utf-8")
        original_renames = [
            line[2:-2].split(" | ") for line in index.splitlines()
            if line.startswith("| old/")
        ]
        self.assertEqual(len(original_renames), 88)
        self.assertGreater(len(index.encode("utf-8")), 60000)

        compacted = judge_index.compact_index(index)
        self.assertLess(len(compacted.encode("utf-8")), 60000)
        original_rows = [_parse_spot(line, True) for line in _spot_lines(index)]
        compacted_rows = [_parse_spot(line, True) for line in _spot_lines(compacted)]
        self.assertEqual([row[0] for row in compacted_rows],
                         [row[0] for row in original_rows])
        self.assertEqual([row[2] for row in compacted_rows],
                         [row[2] for row in original_rows])

        code_map = {}
        for number, (old, new, amount, label) in enumerate(original_renames, start=1):
            code = f"@F{number}"
            self.assertIn(f"| {code} | {old} | {new} | {amount} | {label} |", compacted)
            code_map[code] = new[len("new/"):]
        for line in compacted.splitlines():
            match = re.match(r"^- (@F\d+) = (.*)$", line)
            if match:
                code_map[match.group(1)] = match.group(2)
        for original, compact in zip(original_rows, compacted_rows):
            self.assertEqual(code_map.get(compact[1], compact[1]), original[1])

    def test_normalized_rows_are_complete_on_disk_and_compacted_by_range(self) -> None:
        count = 24
        old_lines = [f"const value{index} = {index};" for index in range(count * 30)]
        new_lines = old_lines.copy()
        for item in range(count):
            line = item * 30 + 10
            old_lines[line] = "call(gA);"
            new_lines[line] = "call(gI);"
        dest, metadata = self._build(
            [("bundle.js", "bundle.js",
              ("\n".join(old_lines) + "\n").encode(),
              ("\n".join(new_lines) + "\n").encode())],
            "normalized-ranges")
        official = metadata["stats"]["official"]
        self.assertEqual(
            (official["changed_files"], official["changes"], official["normalized_same"]),
            (1, count, count))
        index = (dest / "index.md").read_text(encoding="utf-8")
        rows = [line for line in index.splitlines() if re.match(r"^\| H\d+ \|", line)]
        self.assertEqual([line.split(" | ")[0] for line in rows],
                         [f"| H{number}" for number in range(1, count + 1)])
        self.assertTrue(all("仅文本归一化相同，不能据此定性" in line for line in rows))
        self.assertIn(f"共 {count} 处原始差异", index)
        self.assertNotIn("实质变化", index)
        diff = (dest / "full.diff").read_text(encoding="utf-8")
        self.assertEqual(diff.count("\n@@ ") + diff.startswith("@@ "), count)
        self.assertIn("-call(gA);", diff)
        self.assertIn("+call(gI);", diff)

        compacted = judge_index.compact_index(index)
        self.assertLess(len(compacted.encode("utf-8")), len(index.encode("utf-8")))
        self.assertIn(f"| H1–H{count} |", compacted)
        self.assertIn("仅文本归一化相同，不能据此定性", compacted)
        self.assertIn("逐条用 q.py get H# 取原文", compacted)
        self.assertNotIn("| H2 |", compacted)
        self.assertEqual(judge_index.compact_index(compacted), compacted)

    def test_both_headers_and_special_names_are_lossless(self) -> None:
        for detailed in (True, False):
            with self.subTest(detailed=detailed):
                original, renames = _fixture(detailed=detailed)
                compacted = judge_index.compact_index(original)
                self.assertNotEqual(compacted, original)
                original_rows = [_parse_spot(line, detailed)
                                 for line in _spot_lines(original)]
                compacted_rows = [_parse_spot(line, detailed)
                                  for line in _spot_lines(compacted)]
                self.assertEqual([row[0] for row in compacted_rows],
                                 [row[0] for row in original_rows])
                self.assertEqual([row[2] for row in compacted_rows],
                                 [row[2] for row in original_rows])
                code_map = {
                    f"@F{number}": new[len("new/"):]
                    for number, (_, new, _, _) in enumerate(renames, start=1)
                }
                for line in compacted.splitlines():
                    match = re.match(r"^- (@F\d+) = (.*)$", line)
                    if match:
                        code_map[match.group(1)] = match.group(2)
                for original_row, compact_row in zip(original_rows, compacted_rows):
                    self.assertEqual(code_map.get(compact_row[1], compact_row[1]),
                                     original_row[1])
                for number, (old, new, amount, label) in enumerate(renames, start=1):
                    self.assertIn(
                        f"| @F{number} | {old} | {new} | {amount} | {label} |",
                        compacted)
                self.assertIn("> 原文归属：以下 H# 全部是官网原文变化；提示与警告不得丢弃。",
                              compacted)
                self.assertIn("> 警告：格式化引擎差异仅供参考。", compacted)
                self.assertIn("> 提示：以上顺序不得改变。", compacted)

    def test_extra_cell_delimiters_fall_back(self) -> None:
        valid, _ = _fixture(detailed=True)
        renamed = valid.replace(
            "new/files/普通/另一新.js", "new/files/普通/同名.js")
        rows = renamed.splitlines()
        for index, line in enumerate(rows):
            if line.startswith("| H") and "| files/普通/另一新.js |" in line:
                rows[index] = line.replace(
                    "| files/普通/另一新.js |", "| files/普通/同名.js | 后缀.js |", 1)
                break
        prefix_collision = "\n".join(rows) + "\n"
        self.assertEqual(judge_index.compact_index(prefix_collision), prefix_collision)

        for detailed, bad_name in (
                (True, "files/普通/甲 | 1 | 2 | 乙.js"),
                (False, "files/普通/甲 | +1/-1 | 乙.js")):
            original, _ = _fixture(detailed=detailed, renames=False)
            rows = original.splitlines()
            for index, line in enumerate(rows):
                if line.startswith("| H1 |"):
                    rows[index] = line.replace(
                        "| files/platform.page/manifest.json |", f"| {bad_name} |", 1)
                    break
            ambiguous = "\n".join(rows) + "\n"
            self.assertEqual(judge_index.compact_index(ambiguous), ambiguous)

        rename_path = valid.replace(
            "new/files/普通/另一新.js", "new/files/普通/新 | 后缀.js")
        self.assertEqual(judge_index.compact_index(rename_path), rename_path)

    def test_no_rename_and_unclear_inputs_fall_back(self) -> None:
        original, _ = _fixture(detailed=True, renames=False)
        compacted = judge_index.compact_index(original)
        self.assertNotEqual(compacted, original)
        self.assertIn("逐处表文件代号：", compacted)
        self.assertIn("files/platform.page/manifest.json", compacted)

        valid, _ = _fixture(detailed=True)
        ambiguous = valid.replace(
            "new/files/普通/另一新.js", "new/files/普通/新 | new/歧义.js")
        self.assertEqual(judge_index.compact_index(ambiguous), ambiguous)
        self.assertEqual(judge_index.compact_index(valid.replace("\n", "\r\n")),
                         valid.replace("\n", "\r\n"))
        malformed = valid.replace("| H# | 文件 | 旧行 |", "| H# | 文件 | 旧列 |", 1)
        self.assertEqual(judge_index.compact_index(malformed), malformed)
        short = "# 变化索引\n\n| H# | 文件 | 规模 | 形态 | 身份 |\n"
        self.assertEqual(judge_index.compact_index(short), short)

    def test_rename_labels_accept_old_and_neutral_wording(self) -> None:
        original, _ = _fixture(detailed=True)
        old_label = original.replace("| +1/-1 | H1、H2 |", "| — | （无实质差异） |", 1)
        neutral = old_label.replace("（无实质差异）", "（无原始差异）")
        for text, label in ((old_label, "（无实质差异）"), (neutral, "（无原始差异）")):
            with self.subTest(label=label):
                compacted = judge_index.compact_index(text)
                self.assertNotEqual(compacted, text)
                self.assertIn(label, compacted)


if __name__ == "__main__":
    unittest.main()
