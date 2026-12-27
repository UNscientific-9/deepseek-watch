from __future__ import annotations

import re
from collections import Counter

_DETAIL = "| H# | 文件 | 旧行 | 新行 | 规模 | 形态 | 摘要 | 新增串 | 所在位置 |"
_COMPACT = "| H# | 文件 | 规模 | 形态 | 身份 |"
_RENAME = "| 旧路径 | 新路径 | 内容差异 | 编号 |"
_DETAIL_SEP = "|---:|---|---:|---:|---:|---|---|---:|---|"
_COMPACT_SEP = "|---:|---|---:|---|---|"
_RENAME_SEP = "|---|---|---|---|"
_NUMBER = re.compile(r"^H\d+$")
_CODE = re.compile(r"^@F\d+$")
_AMOUNT = re.compile(r"^(?:\+\d+/-\d+|—)$")
_LABEL = re.compile(r"^(?:H\d+(?:、H\d+)*|（无(?:实质|原始)差异）)$")
NORMALIZED_ONLY_NOTE = "仅文本归一化相同，不能据此定性"
_RANGE_MIN = 8


def _amount_total(lines: list[str], column: int) -> str:
    added = removed = 0
    matched = False
    for line in lines:
        match = re.fullmatch(r"\+(\d+)/-(\d+)", line[2:-2].split(" | ")[column])
        if match:
            matched = True
            added += int(match.group(1))
            removed += int(match.group(2))
    return f"+{added}/-{removed}" if matched else "—"


def _collapse_normalized_runs(
        lines: list[str], rows: list[tuple[int, str, str, str | None]],
        replacements: dict[int, str], detailed: bool,
) -> tuple[dict[int, str], set[int]]:
    shape_column = 5 if detailed else 3
    amount_column = 4 if detailed else 2
    row_lines = {
        line_index: replacements.get(line_index, lines[line_index])
        for line_index, _number, _name, _code in rows
    }
    collapsed: dict[int, str] = {}
    skipped: set[int] = set()
    cursor = 0
    while cursor < len(rows):
        first_index, first_number, _first_name, _first_code = rows[cursor]
        first_cells = row_lines[first_index][2:-2].split(" | ")
        if NORMALIZED_ONLY_NOTE not in first_cells[shape_column]:
            cursor += 1
            continue
        end = cursor + 1
        while end < len(rows):
            previous_index, previous_number, _previous_name, _previous_code = rows[end - 1]
            current_index, current_number, _current_name, _current_code = rows[end]
            current_cells = row_lines[current_index][2:-2].split(" | ")
            if (current_index != previous_index + 1
                    or current_cells[1] != first_cells[1]
                    or current_cells[shape_column] != first_cells[shape_column]
                    or NORMALIZED_ONLY_NOTE not in current_cells[shape_column]
                    or int(current_number[1:]) != int(previous_number[1:]) + 1):
                break
            end += 1
        count = end - cursor
        if count >= _RANGE_MIN:
            run_lines = [row_lines[rows[item][0]] for item in range(cursor, end)]
            amount = _amount_total(run_lines, amount_column)
            range_label = f"H{first_number[1:]}–H{rows[end - 1][1][1:]}"
            if detailed:
                cells = [
                    range_label, first_cells[1], "—", "—", amount, first_cells[shape_column],
                    f"连续 {count} 个编号。逐条用 q.py get H# 取原文",
                    "—", "各编号见对应原文",
                ]
            else:
                cells = [
                    range_label, first_cells[1], amount,
                    first_cells[shape_column], first_cells[4],
                ]
            collapsed[first_index] = "| " + " | ".join(cells) + " |"
            skipped.update(rows[item][0] for item in range(cursor + 1, end))
        cursor = end
    return collapsed, skipped


def compact_index(text: str) -> str:
    if not text or "\r" in text:
        return text
    lines = text.split("\n")
    headers = [i for i, line in enumerate(lines) if line in (_DETAIL, _COMPACT)]
    if len(headers) != 1:
        return text
    header = headers[0]
    detail = lines[header] == _DETAIL
    if (header + 1 >= len(lines)
            or lines[header + 1] != (_DETAIL_SEP if detail else _COMPACT_SEP)
            or not any(line.startswith("## 逐处索引") for line in lines[:header])):
        return text
    expected = 8 if detail else 4
    end = next((i for i in range(header + 2, len(lines)) if not lines[i].startswith("| H")),
               len(lines))
    if end < len(lines) and lines[end].startswith("|"):
        return text
    replacements, rename_map = {}, {}
    rename_header = [i for i, line in enumerate(lines) if line == _RENAME]
    has_rename_heading = any(line.startswith("## 改名：") for line in lines)
    if rename_header:
        start = rename_header[0]
        if (len(rename_header) != 1 or not has_rename_heading
                or start + 1 >= len(lines) or lines[start + 1] != _RENAME_SEP):
            return text
        index = start + 2
        while index < len(lines) and lines[index].startswith("| old/"):
            line = lines[index]
            if not line.endswith(" |") or line.count(" | ") != 3:
                return text
            old, new, amount, label = line[2:-2].split(" | ")
            new_name = new[len("new/"):] if new.startswith("new/") else ""
            if (not old.startswith("old/") or not old[len("old/"):] or not new_name
                    or not _AMOUNT.fullmatch(amount) or not _LABEL.fullmatch(label)
                    or new_name in rename_map):
                return text
            code = f"@F{len(rename_map) + 1}"
            rename_map[new_name] = code
            replacements[index] = f"| {code} | " + line[2:]
            index += 1
        if not rename_map or (index < len(lines) and lines[index].startswith("|")):
            return text
        replacements[start] = "| 代号 | 旧路径 | 新路径 | 内容差异 | 编号 |"
        replacements[start + 1] = "|---|---|---|---|---|"
    elif has_rename_heading:
        return text
    rows: list[tuple[int, str, str, str | None]] = []
    for index in range(header + 2, end):
        line = lines[index]
        if (not line.startswith("| ") or not line.endswith(" |")
                or line.count(" | ") != expected):
            return text
        cells = line[2:-2].split(" | ")
        if len(cells) != expected + 1 or not _NUMBER.fullmatch(cells[0]):
            return text
        number, name = cells[0], cells[1]
        rows.append((index, number, name, rename_map.get(name)))
    plain = [name for _, _, name, code in rows if code is None]
    counts = Counter(plain)
    extra = {name: f"@F{len(rename_map) + n}" for n, name in enumerate(dict.fromkeys(plain), 1)
             if counts[name] >= 2}
    if any(_CODE.fullmatch(name) for name in [*rename_map, *(name for _, _, name, _ in rows)]):
        return text
    for index, number, name, code in rows:
        code = code or extra.get(name)
        if code:
            prefix = f"| {number} | {name} | "
            if not lines[index].startswith(prefix):
                return text
            replacements[index] = f"| {number} | {code} | " + lines[index][len(prefix):]
    collapsed, skipped = _collapse_normalized_runs(lines, rows, replacements, detail)
    title = "逐处表文件代号（改名见上方改名表）：" if rename_map else "逐处表文件代号："
    legend = [title, *(f"- {code} = {name}" for name, code in extra.items()), ""] if extra else []
    output: list[str] = []
    for index, line in enumerate(lines):
        output.extend(legend if index == header else ())
        if index in skipped:
            continue
        output.append(collapsed.get(index, replacements.get(index, line)))
    result = "\n".join(output)
    original_bytes = len(text.encode("utf-8"))
    return text if original_bytes < 4096 or len(result.encode("utf-8")) > original_bytes - 256 else result
