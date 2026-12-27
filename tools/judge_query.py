#!/usr/bin/env python3
"""判读辅助工具：从几十万字符的材料里快速取到自己要的那一点。

在工作目录（含 old/、new/、full.diff、index.md）根下运行，Windows 用 python。

**路径怎么给**：下面示例里的 `new/a.js` 是占位写法。真实路径 = `old/` 或 `new/` +
`index.md`「文件」列的内容（例如 `new/chat.page/assets/js/abc-main.js`）。工作区里
**没有 `files/` 这一层**，别按 `old/files/...` 去找。

**二进制**：图片 / 字体 / 图标等工作区里是一行 `[二进制 类型] ... 字节 · sha256`
事实，不展开字节；`get H#` 能取到，`strings` 不会把它当文案。

**两条硬规矩**（2026-12-10 用户口径）：

1. **不截断，只分页。** 一次装不下就告诉你「第 1/3 页、下一页怎么取」，内容一个字
   都不丢。取回类命令（get / range / quote）默认给全文。
2. **搜索类命令给窗口并标注。** find 的窗口永远以命中列为中心，并写清「本行 N 字符、
   命中在第几列」；要看全行用 quote 或 find --full。

取回（模型自己决定看什么、看多少）：

    python tools/q.py digest                # 一屏总览：关键线索先行 + 规模 + 归一化后仍有差异 + 按文件字符串差异
    python tools/q.py get H12                  # 取回第 12 处变化的完整 diff（带 +/-）
    python tools/q.py get H1,H5,H12            # 一次取多处；分页永远按整块切
    python tools/q.py get H12 --page 2         # 一页 = 整数个完整 hunk，页脚写本页含哪些 H#
    python tools/q.py get H12 --ctx 40         # 旧/新左右交错对照，改动前后各 40 行
    python tools/q.py get H12 --changes-only   # 只要 +/- 行，不要上下文（--bare 同义）
    python tools/q.py get H1 --lines 16860-16945  # 只取块内这一段行号（大块唯一可行的取法）
    python tools/q.py get H1 --chars 1-4000       # 只取每行这一段字符（整行几十 MB 的数据文件用）
    python tools/q.py range new/a.js:9800-9950 # 任意行段原文（路径只打一次，体积小一半）
    python tools/q.py range new/a.js:100-140,200-230  # 一次取多段
    python tools/q.py lines new/a.js:1234,5678,9012   # 一次核多个不连续行号
    python tools/q.py quote new/a.js:123-130   # 逐字取工作区视图（默认不裁）

检索：

    python tools/q.py diffgrep 分页            # 只在 full.diff 的 +/- 行里搜，命中带 H#
    python tools/q.py diffgrep 分页 限额 登录   # 一次查几个特征；逐词列命中，不含未改行
    python tools/q.py diffgrep 分页 --count    # 只给命中数：哪个 H# 命中最多
    python tools/q.py diffgrep 分页 --top 40   # 最多列几行（默认 20；超限会说共几行）
    python tools/q.py find wechat --ctx 6      # 在 new/ 里搜；命中列 + 窗口
    python tools/q.py find wechat --old        # 同时搜 old/，判断新增还是改动
    python tools/q.py find wechat --new        # 只搜 new/（与 --old 同给时左右对照）
    python tools/q.py find --any 'function sB(' 'notices:sB(' --around 300
                                               # 一次定位多个原文片段（替代 grep -n 长串）
    python tools/q.py trace 词1 词2 --ctx 4 --limit 5
                                               # 同组字面量搜 old/new：逐词逐侧计数 + 合并上下文
    python tools/q.py trace 词 --occurrence 2  # 长行同词多处命中时看第 2 处窗口；行计数不变
    python tools/q.py strings --grep 下载       # 大包每次只查一个主题，筛选后再截 top
    python tools/q.py strings --zh             # 只看含中文的串（找中文文案用）
    python tools/q.py strings --top 80         # 新增 / 删除的字符串与中文文案
    python tools/q.py strings --file 6561      # 只看某个文件（整文件增删时最有用）
    python tools/q.py strings --all            # 一次给全，不分页
    python tools/q.py usages wechatH5Enabled   # 定义点 / 调用点分两组；字符串 key 也算定义
    python tools/q.py ctx new/a.js 1234        # 少用备用；看某行前后各 30 行，优先 quote/range

核对 / 自检：

    python tools/q.py stat                     # 规模概览：汇总 + 变化最大的几个文件（明细加 --files）
    python tools/q.py check analysis.json      # 查字段 / 类型 / 结论字数，并逐条核对引文是否逐字命中
    python tools/q.py check analysis.json --review  # 通过后对照查看等级、省流/影响、正文、证据与主题核查

搜索类命令的命中数永远是**真实总数**：超过 --limit / --top 时会明确写「共 N 处，
已显示前 M 处」，不会让模型把上限当成真相。

全部只读，不会改任何文件；只用 Python 标准库，单文件可复制到判读工作目录的
tools/q.py 独立运行。
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import re
import sys
from array import array
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from itertools import accumulate, chain, groupby
from pathlib import Path
from shlex import quote as _quote_arg, split as _split_args

ROOT = Path.cwd()
IDENT = re.compile(r"[A-Za-z_$][\w$]*")
CJK = re.compile(r"[\u4e00-\u9fff][\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]*")
QUOTED = re.compile(r"""(["'\x60])(?:(?!\1)[^\\]|\\.)*\1""")
NORM_LITERALS = frozenset({"true", "false", "null", "undefined", "NaN", "Infinity"})


# ---------------------------------------------------------------- 基础工具


def _rel(path: Path) -> str:
    """相对工作目录的展示路径，统一用 /。"""
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# 工作区根目录那份 manifest.json 是采集清单（采集器自己写的版本清单），不是官网
# 原文：它的差异只进 manifest.diff，导航明确要求「不要当官网证据引用」。检索类命令
# 一律跳过它，否则它的路径 / sha256 会混进 strings / find 的结果里，看起来像「官网
# 新增了一堆字符串」。任务目录里（<任务>/manifest.json）那份仍按官网原文处理。
_COLLECTOR_MANIFEST = "manifest.json"


def _files(side: str) -> list[Path]:
    """一侧（new/ 或 old/）的全部文件；文件可能只在新增侧存在，所以不能只取配对。"""
    root = ROOT / side
    if not root.is_dir():
        return []
    return sorted(path for path in root.rglob("*")
                  if path.is_file()
                  and path.relative_to(root).as_posix() != _COLLECTOR_MANIFEST)


def _pair_inventory(old: set[str], new: set[str]) -> tuple[dict[str, str], set[str], list[dict], str | None]:
    listing = ROOT / "unpaired.txt"
    try:
        unmatched = set(_read(listing).splitlines()) if listing.is_file() else set()
    except OSError as exc:
        return {}, set(), [], f"unpaired.txt 不可读：{_error_detail(exc)}"
    entries, error = _metadata_rows()
    if error:
        return {}, unmatched, [], error
    if entries is None:
        candidates = ((name, name) for name in old & new)
    else:
        candidates = ((row.get("new_name"), row.get("old_name")) for row in entries)
    pairs = {n: o for n, o in candidates if n in new and o in old
             and "new/" + n not in unmatched and "old/" + o not in unmatched}
    return pairs, unmatched, _declared_gaps(entries or [], unmatched, old, new), None


def _workspace_pairs() -> tuple[dict[str, str], set[str], set[str], set[str]]:
    old = {path.relative_to(ROOT / "old").as_posix() for path in _files("old")}
    new = {path.relative_to(ROOT / "new").as_posix() for path in _files("new")}
    pairs, unmatched, _, error = _pair_inventory(old, new)
    if error:
        sys.exit(error)
    return pairs, old - set(pairs.values()), new - pairs.keys(), unmatched


def _error_detail(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return str(exc) or type(exc).__name__


def _metadata_rows() -> tuple[list[dict] | None, str | None]:
    metadata = ROOT / "metadata.json"
    if not metadata.exists():
        return None, None
    try:
        data = json.loads(_read(metadata))
    except (OSError, ValueError) as exc:
        return None, f"metadata.json 不可读或格式无效：{_error_detail(exc)}"
    if not isinstance(data, dict):
        return None, "metadata.json 格式无效"
    entries = data.get("files")
    if entries is None:
        return None, None
    if not isinstance(entries, list) or any(
        not isinstance(row, dict) or any(
            row.get(key) is not None and not isinstance(row[key], str)
            for key in ("old_name", "new_name")
        ) for row in entries
    ):
        return None, "metadata.json 的 files 字段格式无效"
    return entries, None


def _declared_gaps(entries: list[dict], unmatched: set[str],
                   old_files: set[str], new_files: set[str]) -> list[dict]:
    gaps: list[dict] = []
    singles = {path for path in unmatched if path.startswith(("old/", "new/"))}
    files = {"old": old_files, "new": new_files}
    for row in entries:
        origin = row.get("origin")
        if origin not in (None, "official") or row.get("binary"):
            continue
        old_name = row.get("old_name")
        new_name = row.get("new_name")
        name = new_name or old_name
        if not name:
            continue
        if origin is None:
            if Path(name).as_posix() == _COLLECTOR_MANIFEST or Path(name).name == "bundle_facts.json":
                continue
        if not old_name or not new_name:
            side = "new" if new_name else "old"
            singles.add(f"{side}/{name}")
            continue
        has_old = old_name in old_files
        has_new = new_name in new_files
        if has_old and has_new:
            continue
        state = "both" if not has_old and not has_new else ("old" if not has_old else "new")
        gaps.append({
            "old_name": old_name,
            "new_name": new_name,
            "state": state,
            "has_old": has_old,
            "has_new": has_new,
        })
    for path in sorted(singles):
        side, _, name = path.partition("/")
        if name and name != _COLLECTOR_MANIFEST and name not in files[side]:
            gaps.append({"state": side, "path": path})
    return gaps


_GAP_STATES = {
    "both": "全缺（两侧均缺）",
    "old": "部分缺（仅缺旧侧）",
    "new": "部分缺（仅缺新侧）",
}


def _declared_gap_lines(gaps: list[dict]) -> list[str]:
    if not gaps:
        return []
    singles = [gap["path"] for gap in gaps if "path" in gap]
    pairs = [gap for gap in gaps if "path" not in gap]
    lines: list[str] = []
    parts: list[str] = []
    for state in _GAP_STATES:
        items = [gap for gap in pairs if gap["state"] == state]
        if not items:
            continue
        names = "、".join(
            f"old/{gap['old_name']} ↔ new/{gap['new_name']}" for gap in items)
        parts.append(f"{_GAP_STATES[state]} {len(items)} 对（{names}）")
    if parts:
        lines.append(f"已声明官网配对缺文件 {len(pairs)} 对：" + "；".join(parts)
                     + "。缺失侧不能按 0 命中或确定比较解释；其余可读材料照常列出。")
    if singles:
        lines.append(f"清单已列出但文件缺失的单侧或未配对原文 {len(singles)} 份（{'、'.join(singles)}）。"
                     "这些文件不计入可读范围，不能据此判断有无变化。")
    return lines


def _unreadable_line(items: list[tuple[str, str]]) -> str:
    unique: dict[str, str] = {}
    for path, error in items:
        unique.setdefault(path, error)
    detail = "、".join(f"{path}（{error}）" for path, error in unique.items())
    return (
        f"不可读文件 {len(unique)} 个：{detail}。"
        "不可读范围不能按 0 命中或确定比较解释；其余可读材料照常列出。"
    )


def _coverage_lines(gaps: list[dict], metadata_error: str | None,
                    unreadable: list[tuple[str, str]]) -> list[str]:
    scope_lines: list[str] = []
    if metadata_error:
        scope_lines.append(f"范围缺口：{metadata_error}；配对与缺证范围无法完整确认。")
    scope_lines.extend(_declared_gap_lines(gaps))
    if unreadable:
        scope_lines.append(_unreadable_line(unreadable))
    return scope_lines


def _missing_directories(sides: tuple[str, ...]) -> list[str]:
    return [f"范围缺口：{side}/ 目录缺失，不能用未命中判断变化。"
            for side in sides if not (ROOT / side).is_dir()]


def _scan_scope_lines(scanned_sides: tuple[str, ...],
                      paths: dict[str, list[Path]],
                      unreadable: list[tuple[str, str]]) -> list[str]:
    names = {side: {path.relative_to(ROOT / side).as_posix() for path in paths[side]}
             for side in ("old", "new")}
    pairs, unmatched, gaps, metadata_error = _pair_inventory(names["old"], names["new"])
    relevant_gaps = [
        gap for gap in gaps
        if gap["state"] == "both" or gap["state"] in scanned_sides
    ]
    scope_lines = _missing_directories(scanned_sides)
    scope_lines.extend(_coverage_lines(relevant_gaps, metadata_error, unreadable))
    relevant_unmatched = []
    for path in sorted(unmatched):
        side, _, name = path.partition("/")
        if side in scanned_sides and name in names[side]:
            relevant_unmatched.append(path)
    if relevant_unmatched:
        names = "、".join(relevant_unmatched)
        pair_state = "当前未确认任何配对；" if not pairs else ""
        scope_lines.append(
            f"范围提示：unpaired.txt 中本次扫描侧有 {len(relevant_unmatched)} 个未配对文件（{names}）；"
            f"{pair_state}这些文件未可靠配对，不能据此判定相同或单侧增删，其余材料照常列出。"
        )
    return scope_lines


# ---------------------------------------------------------------- 输出分页
#
# 2026-12-10 用户口径：判读质量差的一大根源是「截断」——模型看不到自己想看的东西。
# 所以这里的规矩是：**不截断，只分页**。内容一个字都不丢，一次装不下就明确告诉
# 模型「第 1/3 页、下一页怎么取」。judge_agent 的工具输出实测在 49.9KB 触顶，留余量到 45KB。

OUTPUT_LIMIT = 45_000


def _split_long(line: str, limit: int) -> list[str]:
    """单行超长时按字符切（压缩 JS 单行可达 10 万字符），并标注这是第几段。"""
    if len(line.encode("utf-8")) <= limit:
        return [line]
    step = max(200, (limit - 300) // 4)
    total = len(line)
    chunks: list[str] = []
    for start in range(0, total, step):
        end = min(start + step, total)
        chunks.append(f"…[本行共 {total} 字符，这里显示第 {start + 1}-{end}]…{line[start:end]}")
    return chunks


def _paginate(text: str, limit: int = OUTPUT_LIMIT) -> list[str]:
    pages: list[str] = []
    buf: list[str] = []
    size = 0
    for line in text.splitlines():
        for chunk in _split_long(line, limit):
            weight = len(chunk.encode("utf-8")) + 1
            if buf and size + weight > limit:
                pages.append("\n".join(buf))
                buf, size = [], 0
            buf.append(chunk)
            size += weight
    if buf:
        pages.append("\n".join(buf))
    return pages or [""]


def _page_hint(hint: str, page: int) -> str:
    if " -- " in hint or hint.endswith(" --"):
        argv = _split_args(hint)
        if "--" in argv:
            # 分隔符之后是字面参数（比如 CSS 的 --theme-accent），不是选项。
            end_options = argv.index("--")
            argv[end_options:end_options] = ["--page", str(page)]
            return " ".join(map(_quote_arg, argv))
    return f"{hint} --page {page}"


def _apply_max_lines(text: str, limit: int | None) -> str:
    """显式 --max-lines 的「先看前 N 行」出口。默认不动，绝不静默截断。"""
    if limit is None:
        return text
    if limit < 1:
        sys.exit("--max-lines 必须是正整数")
    lines = text.splitlines()
    if len(lines) <= limit:
        return text
    return ("\n".join(lines[:limit])
            + f"\n\n—— 已按 --max-lines {limit} 只显示前 {limit} 行（原输出共 {len(lines)} 行）——\n"
              "（要看全部：去掉 --max-lines）")


def _emit(text: str, *, page: int = 1, hint: str = "", max_lines: int | None = None) -> int:
    """按页打印。只有一页时与直接 print 完全一样，不额外加任何字。"""
    full_chars = len(text)
    full_lines = len(text.splitlines())
    text = _apply_max_lines(text, max_lines)
    pages = _paginate(text, OUTPUT_LIMIT)
    if page < 1 or page > len(pages):
        sys.exit(f"--page 超出范围：共 {len(pages)} 页（1~{len(pages)}）")
    if len(pages) > 1:
        # 2026-12-26：162 次 q.py 调用接 | head，页脚后的「看下一页」被管道切掉。
        # 翻页提示前置到正文前，模型从第一屏就知道还有几页、下一页怎么取。
        meta = f"第 {page}/{len(pages)} 页 · 全文 {full_chars} 字符 / {full_lines} 行"
        print(f"【{meta}】")
        if page < len(pages):
            print(f"看下一页：{_page_hint(hint, page + 1)}")
        print()
    print(pages[page - 1])
    if len(pages) > 1:
        print()
        print(f"—— {meta} ——")
        if page < len(pages):
            print(f"看下一页：{_page_hint(hint, page + 1)}")
        if page > 1:
            print(f"看上一页：{_page_hint(hint, page - 1)}")
    return 0


def _replay(argv: list[str]) -> str:
    """把本次命令行还原成「原样重放」的尾部：决定输出内容的参数一个都不能丢。

    旧版每个命令各手拼一份 hint，stat 丢 --top / --files、range 丢 --chars、find 丢
    --limit，照提示翻页会拿到另一段内容，甚至撞「--page 超出范围」。这里统一从原始
    argv 还原，只摘掉 --page（页码由 _emit 重新拼）。
    """
    parts: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        index += 1
        if token == "--":
            parts.extend(map(_quote_arg, argv[index - 1:]))
            break
        if token == "--page":
            index += 1
            continue
        if token.startswith("--page="):
            continue
        parts.append(_quote_arg(token))
    return " ".join(parts)


def _hint(args) -> str:
    """翻页提示里的命令前缀（不含 --page）：把这条命令原样再跑一遍。"""
    return f"python3 tools/q.py {getattr(args, 'replay', '')}".strip()


# ---------------------------------------------------------------- full.diff 解析
#
# stat / scan / hunks 三个命令共用同一份解析结果，保证「差异总数」永远一致。
# 旧版 scan 在 +++ 文件头就 flush 出一个空块，导致总数比 @@ 多 3；旧版 hunks
# 只在遇到 + 行时记 head，纯删除 hunk 整块丢失，且 flush 时用的已经是下一个
# 文件名。这里按 @@ 逐块收口，文件名随块保存。


def _display_name(new_file: str, old_file: str) -> str:
    """hunk 的展示文件名：整文件删除时 +++ 是 /dev/null，要回退到旧文件名。"""
    new_file = (new_file or "").strip()
    old_file = (old_file or "").strip()
    if new_file and new_file != "/dev/null":
        return new_file
    return old_file or new_file or "?"


def _read_diff() -> str:
    diff = ROOT / "full.diff"
    if not diff.is_file():
        sys.exit("没有 full.diff")
    return _read(diff)


def _diff_snapshot() -> tuple[int, list[dict]]:
    """本次命令内共享统计与差异；不跨工作区或跨次缓存原文。"""
    raw = _read_diff()
    size, lines = len(raw), raw.splitlines()
    del raw
    return size, _parse_diff(lines)


def _parse_diff(lines: list[str] | None = None) -> list[dict]:
    if lines is None:
        lines = _read_diff().splitlines()
    files: list[dict] = []
    current_file = ""
    current_old = ""
    hunk = None

    def close_hunk() -> None:
        nonlocal hunk
        if hunk is not None:
            hunk["weight"] = len(hunk["plus"]) + len(hunk["minus"])
            files[-1]["hunks"].append(hunk)
            hunk = None

    index = 0
    while index < len(lines):
        line = lines[index]
        # 文件头必须是「--- 旧 / +++ 新 /（可选改名注释）/ @@」，不能只凭 "+++ " 判断：
        # hunk 里的新增行内容如果以 "++ " 开头，整行也会变成 "+++ "，会把当前块截断。
        # judge_agent 会在 +++ 与 @@ 之间插一行「# 这是改名：…」，所以 @@ 前允许多行注释。
        header = (line.startswith("--- ") and index + 1 < len(lines)
                  and lines[index + 1].startswith("+++ "))
        if header:
            # Only an old/new header pair can introduce a file. Ordinary body
            # lines never need lookahead through following comments or blanks.
            probe = index + 2
            while probe < len(lines) and (not lines[probe].strip()
                                          or lines[probe].startswith("#")):
                probe += 1
            header = probe < len(lines) and lines[probe].startswith("@@")
        if header:
            close_hunk()
            current_old = line[4:].strip()
            current_file = lines[index + 1][4:].strip()
            files.append({"file": current_file, "old_file": current_old, "hunks": []})
            index += 2
            continue
        if line.startswith("+++ ") and hunk is None:
            close_hunk()
            current_file = line[4:].strip()
            files.append({"file": current_file, "old_file": current_old, "hunks": []})
            index += 1
            continue
        if line.startswith("@@"):
            close_hunk()
            if not files:
                files.append({"file": current_file or "?", "old_file": current_old, "hunks": []})
            plus = re.search(r"\+(\d+)(?:,(\d+))?", line)
            minus = re.search(r"-(\d+)(?:,(\d+))?", line)
            hunk = {
                "file": current_file,
                "old_file": current_old,
                "display": _display_name(current_file, current_old),
                "header": line,
                # start / old_start 是 hunk 头里的**分块起点**（含前置上下文），
                # 行映射和 --ctx 覆盖范围要用它，别拿去展示。
                "start": int(plus.group(1)) if plus else 0,
                "old_start": int(minus.group(1)) if minus else 0,
                # first_start / first_old_start 是**第一处真正的改动行**。
                # 2026-12-10 实测：page.html 的 hunk 头是 59、真实改动在第 67 行，
                # 展示用分块起点会让模型以为改的是 59（judge_agent 早已修过，这里漏了）。
                "first_start": None,
                "first_old_start": None,
                "_new_no": int(plus.group(1)) if plus else 0,
                "_old_no": int(minus.group(1)) if minus else 0,
                # 头里的行数（省略时按 1）。get --ctx 要靠它算「这块覆盖到第几行」。
                "new_count": int(plus.group(2) or 1) if plus else 0,
                "old_count": int(minus.group(2) or 1) if minus else 0,
                "plus": [],
                "minus": [],
                "body": [],
            }
        elif hunk is not None:
            hunk["body"].append(line)
            if line.startswith("\\"):
                # "\ No newline at end of file"：不占行，不推进行号。
                index += 1
                continue
            tag = line[:1]
            if tag == "+":
                if hunk["first_start"] is None:
                    hunk["first_start"] = hunk["_new_no"]
                    hunk["first_old_start"] = hunk["_old_no"]
                hunk["plus"].append(line[1:])
                hunk["_new_no"] += 1
            elif tag == "-":
                if hunk["first_start"] is None:
                    hunk["first_start"] = hunk["_new_no"]
                    hunk["first_old_start"] = hunk["_old_no"]
                hunk["minus"].append(line[1:])
                hunk["_old_no"] += 1
            elif tag == " ":
                hunk["_new_no"] += 1
                hunk["_old_no"] += 1
        index += 1
    close_hunk()
    for item in files:
        for hunk in item["hunks"]:
            hunk.pop("_new_no", None)
            hunk.pop("_old_no", None)
    return files


def _change_line(hunk: dict, *, old: bool = False) -> int:
    """展示用的行号：第一处真正的改动行；解析不出来才退回分块起点。"""
    key = "first_old_start" if old else "first_start"
    value = hunk.get(key)
    if value is None:
        return hunk["old_start"] if old else hunk["start"]
    return value


def _locator_line(hunk: dict) -> int:
    """file:line 里的行号：纯删除块用旧文件行号（新文件里已经没有这一行了）。"""
    if not hunk["plus"]:
        return _change_line(hunk, old=True)
    return _change_line(hunk)


def _hunk_head(hunk: dict) -> str:
    """hunk 的首行内容：优先新增行，纯删除块回退到删除行。"""
    for line in hunk["plus"]:
        if line.strip():
            return line.strip()[:80]
    for line in hunk["minus"]:
        if line.strip():
            return "（删除）" + line.strip()[:76]
    return ""


# 只对简单调用做保守的标识符归一。属性、对象键、表达式、分支和字符串都逐字保留。
_SIMPLE_CALL = re.compile(
    r"(?:(?:const|let|var)\s+[A-Za-z_$][\w$]?\s*=\s*)?"
    r"([A-Za-z_$][\w$]*)\s*\([\w$,\s]*\)\s*;?")


def _norm(line: str) -> str:
    text = line.strip()
    call = _SIMPLE_CALL.fullmatch(text)
    if not call or call[1] in {"if", "for", "while", "switch", "catch", "return", "throw"}:
        return text

    def local(match) -> str:
        value = match[0]
        if value in NORM_LITERALS or value in {"let", "const", "var"}:
            return value
        if len(value) <= 2:
            return "ID"
        if match.start() != call.start(1) and value[-1].isupper() and value[:-1].islower():
            return value[:-1] + "#"
        return value

    return IDENT.sub(local, text)


# ---------------------------------------------------------------- stat


def _line_gap(row) -> int:
    """行差：整文件增删没有配对文件，行数未知，排序时按 0 处理。"""
    old_count, new_count = row[1], row[2]
    if old_count is None or new_count is None:
        return 0
    return abs(new_count - old_count)


def _count_cell(value: int | None) -> str:
    return "?" if value is None else str(value)


def _gap_cell(old_count: int | None, new_count: int | None) -> str:
    if old_count is None or new_count is None:
        return "?"
    return f"{new_count - old_count:+d}"


def cmd_stat(args) -> int:
    snapshot = _diff_snapshot() if (ROOT / "full.diff").is_file() else None
    text = _stat_text(snapshot, top=getattr(args, "top", 20), show_files=getattr(args, "files", False))
    return _emit(text, page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


def _stat_text(snapshot: tuple[int, list[dict]] | None, *, top: int = 20,
               show_files: bool = False, digest: bool = False) -> str:
    """规模概览：默认只给汇总 + 变化最大的几个文件，明细要 --files。

    2026-12-10 实测：旧版逐条打印每个配对文件（现场有 339 个），一次吐 90KB，
    其中 250~339 行都是「内容一致」，4/5 的代理被它拖累。默认只给汇总和 Top N，
    模型需要逐条核时再加 --files。
    """
    # 哪个文件有几处变化：先按 full.diff 的 @@ 统计，再和文件对比结果拼在一起。
    per_file_hunks: dict[str, int] = {}
    diff_chars = diff_count = diff_file_count = 0
    if snapshot is not None:
        diff_chars, parsed = snapshot
        diff_file_count = len(parsed)
        diff_count = sum(len(item["hunks"]) for item in parsed)
        for item in parsed:
            # 整文件删除的 +++ 是 /dev/null，展示名要回退到旧文件名，否则这里冒出 /dev/null。
            name = _display_name(item["file"], item["old_file"])
            per_file_hunks[name] = per_file_hunks.get(name, 0) + len(item["hunks"])
    # 每行的第 4 个值是「两侧内容逐行相同」：只看行数会把「整行替换、行数不变」
    # 误判成内容一致（实测 manifest.json 就是这类），必须真比一次内容。
    rows: list[tuple[str, int | None, int | None, bool]] = []
    old_root, new_root = ROOT / "old", ROOT / "new"
    if not new_root.is_dir():
        sys.exit("当前目录下没有 new/，请在判读工作目录里运行")
    pairs, old_only, new_only, unmatched = _workspace_pairs()
    for name in sorted(pairs):
        old, new = old_root / pairs[name], new_root / name
        old_lines, new_lines = _read(old).splitlines(), _read(new).splitlines()
        rows.append((_rel(new), len(old_lines), len(new_lines), old_lines == new_lines))
    by_name = {row[0]: row for row in rows}
    # 另外 full.diff 里出现的配对文件一律算有差异（防止 old/ 缺失配对导致漏算）。
    paired_changed = {row[0] for row in rows if not row[3]} | (set(per_file_hunks) & set(by_name))
    # 整文件新增 / 删除 / 改名在 old/ 与 new/ 里没有同名文件，只出现在 full.diff。旧版把
    # 这些名字从「有差异」里滤掉，于是同一屏上刚列完「整文件新增 N 个」，末行又写「没有
    # 内容差异」。行数未知就写 ?，但不能当它没发生。
    unpaired = sorted(set(per_file_hunks) - set(by_name))
    changed = [by_name[name] for name in paired_changed]
    changed.extend((name, None, None, False) for name in unpaired)
    same = [row for row in rows if row[0] not in paired_changed]
    changed.sort(key=lambda row: (-per_file_hunks.get(row[0], 0), -_line_gap(row), row[0]))
    added = sorted(name for name in new_only if "new/" + name not in unmatched)
    removed = sorted(name for name in old_only if "old/" + name not in unmatched)
    lines = [f"配对文件 {len(rows)} 个：{len(paired_changed)} 个有差异、{len(same)} 个内容一致"]
    renamed = sum(name != other for name, other in pairs.items())
    if renamed:
        lines.append(f"其中改名配对 {renamed} 个，详见 index.md")
    if unmatched:
        lines.append(f"另有 {len(unmatched)} 份原文未配对，见 unpaired.txt，不能据此判为新增或删除。")
    if added:
        lines.append(f"整文件新增 {len(added)} 个（{', '.join('new/' + name for name in added[:5])}"
                     f"{' 等' if len(added) > 5 else ''}）")
    if removed:
        lines.append(f"整文件删除 {len(removed)} 个（{', '.join('old/' + name for name in removed[:5])}"
                     f"{' 等' if len(removed) > 5 else ''}）")
    if snapshot is not None:
        lines.append(f"full.diff: {diff_chars} 字符，{diff_count} 处差异（{diff_file_count} 个文件）")
    if not changed:
        lines.append("")
        if unmatched:
            lines.append("已配对部分未检出差异，未配对部分仍须核实。")
        else:
            lines.append("以上整文件新增 / 删除就是本轮全部变化，没有逐行差异可列。"
                         if added or removed else "工作区视图没有内容差异；这里只有加工视图，不能据此声称原始字节相同。")
        if not digest:
            lines.append("要一屏总览：python3 tools/q.py digest")
        return "\n".join(lines)
    lines.append("")
    lines.append(f"有差异的文件（按变化处数排序，下面列 {min(top, len(changed))} 个 / 共 {len(changed)} 个）：")
    lines.append(f"{'H#数':>4}  {'旧行':>8} -> {'新行':>8}  {'行差':>6}  文件")
    for name, old_count, new_count, _same_content in changed[:top]:
        lines.append(f"{per_file_hunks.get(name, 0):>4}  {_count_cell(old_count):>8} -> "
                     f"{_count_cell(new_count):>8}  {_gap_cell(old_count, new_count):>6}  {name}")
    if unpaired:
        lines.append("（旧行 / 新行是 ? 的是整文件新增 / 删除 / 改名：old/ 与 new/ 里没有同名文件可配）")
    if len(changed) > top:
        lines.append(f"…… 还有 {len(changed) - top} 个有差异的文件没列（--top 调大）")
    if same:
        lines.append("")
        if show_files:
            lines.append(f"内容一致的 {len(same)} 个文件（--files）：")
            lines.extend(f"  {name}: {old_count} 行" for name, old_count, _new_count, _same in same)
        else:
            lines.append(f"内容一致的 {len(same)} 个文件没列（要看全部明细：stat --files）")
    if show_files and changed:
        lines.append("")
        lines.append("有差异的文件里取某一处：python3 tools/q.py get H#；"
                     "按文件看文案：strings --file <文件名片段>")
    if not digest:
        lines.extend(["", "要一屏总览：python3 tools/q.py digest"])
    return "\n".join(lines)


# ---------------------------------------------------------------- scan


# 只有代码类材料才把「标识符统一成 ID」用于归一化：混淆压缩的包每次构建都会整体
# 改标识符。文字类（html / md / txt / json）必须逐字比——英文文案 Old Price → New Price
# 归一后完全一致，会被误判成「只是改名」。
def _normalized_changes(name: str, lines: list[str]) -> list[str]:
    """格式化器会在参数之间换行，只合并短 JS 片段；大块和文本材料保持逐行比对。"""
    body = [line for line in lines if line.strip()]
    if name.lower().endswith((".js", ".mjs", ".cjs")) and sum(map(len, body)) <= 4096:
        return [_norm("\n".join(body))]
    return body


def _scan_text(hunks: list[dict], *, top: int, lines: int) -> str:
    """按 hunk 归一化比对：列出归一化后仍有差异的项，未列项仍可用 hunks / get 核实。"""
    total = different = 0
    out: list[str] = []
    for number, hunk in enumerate(hunks, 1):
        total += 1
        name = hunk.get("display") or hunk.get("file") or ""
        if _normalized_changes(name, hunk["plus"]) == _normalized_changes(name, hunk["minus"]):
            continue
        different += 1
        if different > top:
            continue
        locator = f"{name or '?'}:{_locator_line(hunk)}"
        out.append(f"\n[H{number} {locator}] +{len(hunk['plus'])}/-{len(hunk['minus'])}")
        for line in hunk["minus"][:lines]:
            out.append(f"  - {_window(line.strip(), None, locator=locator)}")
        for line in hunk["plus"][:lines]:
            out.append(f"  + {_window(line.strip(), None, locator=locator)}")
    out.append(f"\n共 {total} 处差异：{different} 处归一化后仍有差异；"
               f"其余 {total - different} 处归一化后相同、未在上文列出，"
               "可用 hunks / get H# 核实（是否重要仍以两侧原文为准）")
    return "\n".join(out)


def cmd_scan(args) -> int:
    # 走 _emit 而不是直接 print：--top 200 实测一次吐 18 万字符，模型拿到就只能 | head。
    text = _scan_text(_all_hunks(), top=args.top, lines=args.lines)
    return _emit(text, page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- hunks


def _hunk_chars(hunk: dict) -> int:
    """这一块正文一共多少字符（含 +/- 标记）——「取它要花多少」比行数更能说明问题。

    实测有一块是整文件替换：+1/-1 行，但正文 1217 万字符（单行 6MB），按行数排序
    它排最后，模型一头撞上去才发现取不完。
    """
    return sum(len(raw) + 1 for raw in hunk["body"]) + len(hunk["header"])


def cmd_hunks(args) -> int:
    """差异索引：H# + 文件 + 真实行号 + 体积。

    H# 与 index.md、get 用同一套编号，看到大的直接 get H# 取完整内容。
    按**字符数**排序而不是按改动行数：单行大块（整文件替换、数据文件）只有字符数
    能反映它取不完。
    """
    hunks = _all_hunks()
    rows = []
    for number, hunk in enumerate(hunks, 1):
        rows.append((_hunk_chars(hunk), number, hunk))
    rows.sort(key=lambda row: -row[0])
    lines = [f"{'H#':>6} {'字符':>9} {'改动':>6}  {'位置':<44} 形态 / 首行内容"]
    for chars, number, hunk in rows[: args.top]:
        shown = hunk.get("display") or hunk.get("file") or "?"
        where = f"{shown}:{_locator_line(hunk)}"
        head = _hunk_head(hunk)
        where_text = where if len(where) <= 44 else "…" + where[-43:]
        head_text = head if len(head) <= 70 else head[:70] + "…"
        lines.append(f"{'H' + str(number):>6} {chars:>9,} "
                     f"{len(hunk['plus']) + len(hunk['minus']):>6}  {where_text:<44} "
                     f"{_shape_of(hunk)} / {head_text}")
    lines.append(f"\n共 {len(hunks)} 处差异，上面是前 {min(args.top, len(hunks))} 处；"
                 f"用 get H# 取完整内容（字符数超过 45000 的块要配 --lines / --chars）")
    return _emit("\n".join(lines), page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- strings


def _line_locator(path: str, line_no: int) -> str:
    path = (path or "").strip()
    if not path or path == "/dev/null":
        return ""
    return f"{path}:{line_no}"


def _string_full_hint(locator: str, hunk_no: int) -> str:
    if locator:
        path = locator.rsplit(":", 1)[0]
        if (ROOT / path).is_file():
            return f"python3 tools/q.py quote {_quote_arg(locator)}"
    if hunk_no:
        return f"python3 tools/q.py get H{hunk_no} --changes-only"
    return ""


def cmd_strings(args) -> int:
    sides = bool(getattr(args, "sides", False))
    if sides:
        incompatible = [
            flag for flag, active in (
                ("--file", getattr(args, "file", None) is not None),
                ("--by-file", bool(getattr(args, "by_file", False))),
                ("--all", bool(getattr(args, "all", False))),
            ) if active
        ]
        if incompatible:
            sys.exit(
                f"--sides 不支持 {'、'.join(incompatible)}；"
                "可配合 --grep、--top、--zh、--page，取全量时把 --top 调到总数后用 --page 翻页"
            )
        if getattr(args, "top", 60) < 0:
            sys.exit("--top 必须是非负整数")
    show_all = bool(getattr(args, "all", False))
    hunks = [] if sides else _all_hunks()
    text = _strings_text(hunks, by_file=getattr(args, "by_file", False),
                         needle=getattr(args, "file", None), zh_only=getattr(args, "zh", False),
                         grep=getattr(args, "grep", None), top=getattr(args, "top", 60),
                         show_all=show_all, sides=sides)
    if show_all:
        print(_apply_max_lines(text, getattr(args, "max_lines", None)))
        return 0
    return _emit(text, page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


def _string_values(body: str, zh_only: bool):
    for match in QUOTED.finditer(body):
        value = match[0][1:-1].strip()
        if len(value) >= 2 and (not zh_only or CJK.search(value)):
            yield value
    for match in CJK.finditer(body):
        value = match[0].strip()
        if len(value) >= 2:
            yield value


def _strings_text(hunks: list[dict], *, by_file: bool, needle: str | None = None,
                  zh_only: bool = False, grep: str | None = None,
                  top: int = 60, show_all: bool = False, sides: bool = False) -> str:
    """每侧每串只记首次出现位置；分文件时只在本文件抵消，避免 A/B 文案互换被吞。"""
    if sides:
        return _strings_sides_text(zh_only=zh_only, grep=grep, top=top)
    pattern, literal = _compile_search(grep) if grep else (None, False)
    groups = {} if by_file else {"": ({}, {})}
    matched_file = False
    for number, hunk, line_no, tag, body in _change_rows(hunks):
        if needle and needle not in hunk["file"] and needle not in (hunk.get("old_file") or ""):
            continue
        matched_file = True
        if body.startswith("[二进制 "):
            continue
        name = (hunk.get("display") or hunk["file"]) if by_file else ""
        added, removed = groups.setdefault(name, ({}, {}))
        target = added if tag == "+" else removed
        path = hunk["file"] if tag == "+" else hunk.get("old_file") or hunk["file"]
        location = (_line_locator(path, line_no), number) if by_file and not show_all else None
        for value in _string_values(body, zh_only):
            target.setdefault(value, location)
    if needle and not matched_file:
        sys.exit(f"没有文件名包含 {needle} 的变化")

    def only(side, other):
        return [item for item in side if item not in other and (not pattern or pattern.search(item))]

    lines = ["正则无效，已按字面量搜索。"] if literal else []
    if by_file:
        lines.append("按文件汇总（新增 / 删除字符串）")
    for name, (added, removed) in sorted(groups.items()):
        adds, rems = only(added, removed), only(removed, added)
        if not by_file:
            for sign, label, values in (("+", "新增", adds), ("-", "删除", rems)):
                if sign == "-":
                    lines.append("")
                flag = " · 只看含中文的" if zh_only and sign == "+" else ""
                lines.append(f"{label}字符串 / 文案{flag}（{len(values)} 条）")
                shown = values if show_all else values[:top]
                lines.extend(f"  {sign} {item}" for item in shown)
                if len(values) > len(shown):
                    lines.append(f"  ……还有 {len(values) - len(shown)} 条没列；--top 调大或 --all 全给")
            continue
        if not adds and not rems:
            continue
        lines.append(f"{name}  +{len(adds)} / -{len(rems)}")
        if show_all:
            lines.extend("  + " + item for item in adds)
            lines.extend("  - " + item for item in rems)
            continue
        cap = min(top, 8)
        shown_adds, shown_rems = adds[:cap], rems[:cap]
        items = [(item, _string_full_hint(*side[item]))
                 for side, values in ((added, shown_adds), (removed, shown_rems)) for item in values]
        rendered = _render_preview_items(items, limit=180)
        lines.extend("  + " + item for item in rendered[:len(shown_adds)])
        lines.extend("  - " + item for item in rendered[len(shown_adds):])
        if len(adds) > cap or len(rems) > cap:
            lines.append(
                f"  ……该文件还有新增 {len(adds) - len(shown_adds)} / 删除 {len(rems) - len(shown_rems)} 条"
                f"（用 python3 tools/q.py strings --file {_quote_arg(name)} --all 看全部）"
            )
    return "\n".join(lines)


def _strings_sides_text(*, zh_only: bool, grep: str | None, top: int) -> str:
    pattern, literal = _compile_search(grep) if grep else (None, False)
    seen = {"old": {}, "new": {}}
    side_files = {side: _files(side) for side in ("old", "new")}
    unreadable: list[tuple[str, str]] = []
    for side in ("old", "new"):
        for path in side_files[side]:
            rel = path.relative_to(ROOT).as_posix()
            try:
                text = _read(path)
            except OSError as exc:
                unreadable.append((rel, _error_detail(exc)))
                continue
            for line_no, body in enumerate(text.splitlines(), 1):
                for value in _string_values(body, zh_only):
                    if pattern and not pattern.search(value):
                        continue
                    seen[side].setdefault(value, f"{rel}:{line_no}")
    old_only = [value for value in seen["old"] if value not in seen["new"]]
    new_only = [value for value in seen["new"] if value not in seen["old"]]
    missing = [
        f"{side}/ {'没有文件' if (ROOT / side).is_dir() else '不存在'}"
        for side in ("old", "new") if not side_files[side]
    ]
    old_files = {path.relative_to(ROOT / "old").as_posix() for path in side_files["old"]}
    new_files = {path.relative_to(ROOT / "new").as_posix() for path in side_files["new"]}
    _, _, gaps, metadata_error = _pair_inventory(old_files, new_files)
    scope_lines = _coverage_lines(gaps, metadata_error, unreadable)
    lines = ["正则无效，已按字面量搜索。"] if literal else []
    if scope_lines or missing:
        lines.append(
            "范围：old/、new/ 可读文件（含 unpaired.txt 未配对文件；"
            "已排除 derived/ 与采集根 manifest.json；未完整覆盖的原因见下）。"
        )
    else:
        lines.append(
            "范围：old/、new/ 全部文件（含 unpaired.txt 未配对文件；"
            "已排除 derived/ 与采集根 manifest.json）。"
        )
    lines.append(
        "只表示某侧检出而另一侧未检出，仅作定位线索，不能据此判为新增、删除或业务变化；"
        "每项首列为首次路径:行号，可直接 quote，字面串可直接 trace。"
    )
    if missing:
        lines.append(
            f"缺侧：{'、'.join(missing)}，无法形成双侧集合差；"
            "下列只列现有侧检出，不能据此判新增或删除。"
        )
    lines.extend(scope_lines)
    cap = max(len(old_only), len(new_only))
    for side, label, values in (
        ("old", "仅旧侧检出", old_only),
        ("new", "仅新侧检出", new_only),
    ):
        verdict = "不能判为删除" if side == "old" else "不能判为新增"
        lines.append(f"{label}（{len(values)} 条；{verdict}）")
        shown = values[:top]
        items = [(value, _string_full_hint(seen[side][value], 0)) for value in shown]
        rendered = _render_preview_items(items, limit=180)
        lines.extend(f"  - {seen[side][value]}  {preview}"
                     for value, preview in zip(shown, rendered))
        if len(values) > len(shown):
            lines.append(
                f"  ……还有 {len(values) - len(shown)} 条未列；"
                f"把 --top 调到 {cap} 后用 --page 翻页取全量"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------- digest


_SAMPLE_VALUE = re.compile(r"\"[^\"\n]{2,300}\"|'[^'\n]{2,300}'|`[^`\n]{2,300}`")
_KEY_QUOTED = re.compile(r"""["']([A-Za-z_$][\w$]{3,})["']\s*:""")
_KEY_BARE = re.compile(r"""(?<![\w$])([A-Za-z_$][\w$]{3,})\s*:""")
_KEY_HINT = re.compile(
    r"(Description|Title|Message|Warning|Tooltip|Slogan|Prompt|Toast|Label|"
    r"Placeholder|Consequence|Button|Confirm|Cancel|Bind|SignIn|Login|Logout|"
    r"Delete|Remove|Refund|Archive|Banned|Quota|Price|Plan|Model|Key|Account)",
    re.I,
)
_KEY_NOISE = frozenset(
    "className children style type value name key id props ref target data options "
    "default length toString constructor prototype require exports module window "
    "document process location history parent source result status code error reason "
    "event element node path url hash query params state context config settings "
    "items list index count total size text content label title message warning "
    "description tooltip placeholder button confirm cancel update create delete remove "
    "get set init start stop load save open close show hide enable disable change input "
    "output first last next prev min max left right top bottom width height background "
    "color border margin padding display position transform transition animation src href "
    "rel role aria alt".split()
)


def _visible_value_score(value: str) -> int:
    """给一条字符串打「像用户可见文案」的分，越低越像代码噪音。

    digest 只能给线索，不能把整包几万条字符串倒出来；这里优先中文、英文句子，
    排除函数体 / 路径 / 哈希。真正的原文仍要 quote / find 核对。
    """
    value = (value or "").strip()
    if len(value) < 12 or len(value) > 600:
        return -1
    if any(mark in value for mark in ("\n", "\r", "\t", "function", "return ",
                                      "=>", "window.", "document.", "webpack",
                                      "chunk", "__", "http://", "https://")):
        return -1
    if re.fullmatch(r"[0-9a-fA-F]{16,}", value):
        return -1
    if value.startswith(("./", "/", "data:", "blob:")):
        return -1
    if not CJK.search(value) and len(value.split()) < 3:
        return -1
    if not CJK.search(value) and not re.search(r"[A-Za-z]", value):
        return -1
    score = 3 if CJK.search(value) else (2 if all(ord(ch) < 128 for ch in value) else 1)
    if re.search(
        r"(Apple|WeChat|微信|账号|注销|退款|余额|封禁|API|Key|Model|Price|Quota|"
        r"Delete|Archive|Login|Sign|Bind|Warning|Error|Failed|Success|Project)",
        value,
        re.I,
    ):
        score += 2
    if len(value) >= 20:
        score += 1
    return score


def _omission_marker(total: int, detail: str, hint: str = "") -> str:
    parts = [f"共 {total} 字", detail]
    if hint:
        parts.append(f"全文：{hint}")
    return "…[" + "；".join(parts) + "]…"


def _clip_digest(value: str, limit: int = 180, *, hint: str = "") -> str:
    value = value.strip()
    if len(value) <= limit:
        return value
    head = max(1, limit * 2 // 3)
    tail = max(0, limit - head)
    stop = len(value) - tail
    marker = _omission_marker(len(value), f"省略第 {head + 1}-{stop} 字", hint)
    return value[:head] + marker + (value[-tail:] if tail else "")


def _common_prefix_len(first: str, second: str) -> int:
    limit = min(len(first), len(second))
    index = 0
    while index < limit and first[index] == second[index]:
        index += 1
    return index


def _hidden_difference(first: str, second: str, limit: int) -> int | None:
    if first == second:
        return None
    diff = _common_prefix_len(first, second)
    if diff >= min(len(first), len(second)):
        return None
    head = max(1, limit * 2 // 3)
    return diff if diff >= head else None


def _diff_window_preview(value: str, diff: int, limit: int, hint: str = "") -> str:
    head = max(1, limit // 3)
    window = max(1, limit // 2)
    tail = max(0, limit - head - window)
    start = max(head, min(diff - window // 3, len(value) - window))
    stop = min(len(value), start + window)
    omitted = f"省略第 {head + 1}-{start} 字；" if start > head else ""
    pieces = [
        value[:head],
        _omission_marker(
            len(value),
            omitted + f"同组预览第 {diff + 1} 字起不同（仅定位，非变化结论）",
            hint,
        ),
        value[start:stop],
    ]
    if stop < len(value):
        tail_start = len(value) - tail
        if tail_start > stop:
            pieces.append(f"…[省略第 {stop + 1}-{tail_start} 字]…")
            pieces.append(value[tail_start:])
        else:
            pieces.append(value[stop:])
    return "".join(pieces)


def _render_preview_group(values: list[str], *, limit: int,
                          hints: list[str] | None = None) -> list[str]:
    cleaned = [value.strip() for value in values]
    hints = hints or [""] * len(cleaned)
    head = max(1, limit * 2 // 3)
    buckets: dict[str, list[str]] = {}
    for value in cleaned:
        if len(value) > limit:
            buckets.setdefault(value[:head], []).append(value)
    diffs: dict[str, int | None] = {}
    for bucket in buckets.values():
        ordered = sorted(set(bucket))
        if len(ordered) < 2:
            diffs[ordered[0]] = None
            continue
        for index, value in enumerate(ordered):
            peers = {ordered[0], ordered[-1]}
            if index:
                peers.add(ordered[index - 1])
            if index + 1 < len(ordered):
                peers.add(ordered[index + 1])
            found = [
                diff
                for peer in peers
                if peer != value
                for diff in [_hidden_difference(value, peer, limit)]
                if diff is not None
            ]
            diffs[value] = min(found) if found else None
    rendered: list[str] = []
    for index, value in enumerate(cleaned):
        diff = diffs.get(value)
        if diff is not None:
            rendered.append(_diff_window_preview(value, diff, limit, hints[index]))
        else:
            rendered.append(_clip_digest(value, limit, hint=hints[index]))
    return rendered


def _render_preview_items(items: list[tuple[str, str]], *, limit: int) -> list[str]:
    return _render_preview_group(
        [value for value, _hint in items],
        limit=limit,
        hints=[hint for _value, hint in items],
    )


def _is_signal_key(key: str) -> bool:
    if not (4 <= len(key) <= 80):
        return False
    if key in _KEY_NOISE or key.startswith("__") or key.endswith("__"):
        return False
    if key.isupper() or not re.search(r"[a-z]", key) or not re.search(r"[A-Z]", key):
        return False
    if re.match(r"^on[A-Z]", key):
        return False
    return True


def _key_signal_score(key: str) -> int:
    score = 4 if _KEY_HINT.search(key) else 0
    low = key.lower()
    for token in ("apple", "wechat", "weixin", "banned", "deleteaccount", "refund",
                  "revoke", "dsh", "quota", "price", "model", "plan", "billing",
                  "balance", "payment", "account", "key", "login", "signin", "bind"):
        if token in low:
            score += 2
            break
    score += min(4, len(re.findall(r"[A-Z]", key)))
    if key[0].islower():
        score += 1
    return score


def _load_bundle_facts(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    bundle = data.get("bundle", {})
    return bundle if isinstance(bundle, dict) else None


def _merge_i18n_entries(out: dict[str, list[str]], bundle: dict) -> None:
    entries = bundle.get("i18n_language_entries") or {}
    if not isinstance(entries, dict):
        return
    for key, values in entries.items():
        if isinstance(values, list) and values:
            out.setdefault(str(key), [str(item) for item in values if str(item).strip()])


def _derived_fact_lines(task: str, old_bundle: dict,
                        new_bundle: dict) -> tuple[list[str], list[str]]:
    old_keys = {str(item) for item in (old_bundle.get("i18n_keys") or [])}
    new_keys = {str(item) for item in (new_bundle.get("i18n_keys") or [])}
    added_keys = sorted(new_keys - old_keys)
    removed_keys = sorted(old_keys - new_keys)
    lines: list[str] = []
    if added_keys:
        lines.append(f"- {task} 新增 i18n 键（{len(added_keys)}）：")
        entries = new_bundle.get("i18n_language_entries") or {}
        if not isinstance(entries, dict):
            entries = {}
        items: list[tuple[str, str]] = []
        spans: list[tuple[str, int, int]] = []
        for key in added_keys[:20]:
            values = [str(item) for item in (entries.get(key) or []) if str(item).strip()]
            values.sort(key=lambda value: (-_visible_value_score(value), len(value)))
            hint = f"python3 tools/q.py find {_quote_arg(key)} --full"
            start = len(items)
            items.extend((value, hint) for value in values[:2])
            spans.append((key, start, len(items)))
        rendered = _render_preview_items(items, limit=160)
        for key, start, stop in spans:
            shown = " / ".join(rendered[start:stop])
            lines.append(f"  - {key}" + (f" = {shown}" if shown else ""))
        if len(added_keys) > 20:
            lines.append(f"  ……还有 {len(added_keys) - 20} 个新增键没列")
    if removed_keys:
        lines.append(f"- {task} 删除 i18n 键（{len(removed_keys)}）："
                     + "、".join(removed_keys[:20])
                     + (" 等" if len(removed_keys) > 20 else ""))
    old_strings = {str(item) for item in (old_bundle.get("string_literals") or [])}
    new_strings = {str(item) for item in (new_bundle.get("string_literals") or [])}
    added_strings = [item for item in (new_strings - old_strings)
                     if _visible_value_score(item) >= 0]
    if added_strings:
        added_strings = sorted(dict.fromkeys(added_strings),
                               key=lambda item: (-_visible_value_score(item), -len(item), item))
        lines.append(f"- {task} 新增用户可见字符串（{len(added_strings)} 条，列前 10）：")
        hint = f"python3 tools/q.py strings --file {_quote_arg(task)} --all"
        shown_strings = _render_preview_items(
            [(item, hint) for item in added_strings[:10]], limit=200)
        lines.extend(f"  - {preview}" for preview in shown_strings)
    old_paths = {str(item) for item in (old_bundle.get("api_paths") or [])}
    new_paths = {str(item) for item in (new_bundle.get("api_paths") or [])}
    for action, values in (("新增", sorted(new_paths - old_paths)),
                           ("删除", sorted(old_paths - new_paths))):
        if not values:
            continue
        shown = "、".join(values[:80])
        tail = " 等" if len(values) > 80 else ""
        lines.append(f"- {task} {action} API 路径（{len(values)}）：{shown}{tail}")
    return lines, added_keys


def _digest_bundle_facts() -> tuple[list[str], dict[str, list[str]], str]:
    """单次遍历 new 侧 bundle_facts，收集派生线索、新增 i18n 词族入口与预览；只作定位线索。"""
    old_root = ROOT / "derived" / "old"
    new_root = ROOT / "derived" / "new"
    added_i18n_keys: list[str] = []
    entries: dict[str, list[str]] = {}
    derived_lines: list[str] = []
    if not new_root.is_dir():
        return added_i18n_keys, entries, ""
    for new_path in sorted(new_root.glob("*/bundle_facts.json")):
        if not new_path.is_file():
            continue
        task = new_path.parent.name
        new_bundle = _load_bundle_facts(new_path)
        if new_bundle is not None:
            _merge_i18n_entries(entries, new_bundle)
        old_path = old_root / task / "bundle_facts.json"
        old_bundle = _load_bundle_facts(old_path) if old_path.is_file() else None
        if old_bundle is None or new_bundle is None:
            continue
        task_lines, task_added_keys = _derived_fact_lines(task, old_bundle, new_bundle)
        derived_lines.extend(task_lines)
        added_i18n_keys.extend(task_added_keys)
    return added_i18n_keys, entries, "\n".join(derived_lines)


def _i18n_preview_values(values: list[str]) -> list[str]:
    zh = [value for value in values if CJK.search(value) and not re.search(r"[\u3040-\u30ff]", value)]
    if not zh:
        return []
    scored = [(value, _visible_value_score(value)) for value in zh]
    scored.sort(key=lambda item: (-item[1], len(item[0])))
    return [value.strip() for value, score in scored if score >= 0][:2]


def _key_family(key: str) -> str:
    match = re.match(r"[a-z]+(?:[A-Z][a-z0-9]*)?", key)
    return match.group(0) if match else key


def _sample_preview_values(samples: set[str]) -> list[str]:
    zh = [value for value in samples if CJK.search(value) and not re.search(r"[\u3040-\u30ff]", value)]
    if not zh:
        return []
    zh.sort(key=lambda value: (-_visible_value_score(value), len(value)))
    return [value.strip() for value in zh[:2]]


def _key_preview_values(entries: dict, rows: dict, key: str) -> list[str]:
    values = _i18n_preview_values(entries.get(key) or [])
    if values:
        return values
    return _sample_preview_values((rows.get(key) or {}).get("samples") or set())


def _key_full_hint(key: str, item: dict | None) -> str:
    first = str((item or {}).get("first") or "")
    match = re.match(r"H(\d+)\s+(.+?):(\d+)$", first)
    if match:
        hunk_no, path, line_no = match.group(1), match.group(2), match.group(3)
        locator = f"{path}:{line_no}"
        if (ROOT / path).is_file():
            return f"python3 tools/q.py quote {_quote_arg(locator)}"
        return f"python3 tools/q.py get H{hunk_no} --changes-only"
    return f"python3 tools/q.py find {_quote_arg(key)} --full"


def _key_previews(keys: list[str], entries: dict, rows: dict, *,
                  limit: int = 120) -> dict[str, str]:
    items: list[tuple[str, str]] = []
    spans: list[tuple[str, int, int]] = []
    for key in keys:
        values = _key_preview_values(entries, rows, key)
        hint = _key_full_hint(key, rows.get(key))
        start = len(items)
        items.extend((value, hint) for value in values)
        spans.append((key, start, len(items)))
    rendered = _render_preview_items(items, limit=limit)
    return {key: " / ".join(rendered[start:stop]) for key, start, stop in spans}


def _digest_key_candidates_text(hunks: list[dict], *, full: bool,
                                added_i18n_keys: list[str],
                                entries: dict[str, list[str]]) -> str:
    """从 full.diff 的新增行抽高信号键名，给模型一个「先搜哪里」的入口。

    整文件新增的 JS / 多语言包里，真正有意义的键名可能埋在第 8,000 条字符串之后；
    先按 camelCase + 用户面关键词排序，避免只看到 use strict / chunk 头。
    """
    rows: dict[str, dict] = {}
    removed: dict[str, set[int]] = {}
    for number, hunk, line_no, tag, text in _change_rows(hunks):
        seen: set[str] = set()
        for pattern in (_KEY_QUOTED, _KEY_BARE):
            for match in pattern.finditer(text):
                key = match.group(1)
                if not _is_signal_key(key) or key in seen:
                    continue
                seen.add(key)
                if tag == "-":
                    removed.setdefault(key, set()).add(number)
                    continue
                item = rows.setdefault(key, {"count": 0, "files": set(), "first": "", "samples": set(), "hunks": set()})
                item["hunks"].add(number)
                item["count"] += 1
                item["files"].add(hunk.get("display") or hunk["file"])
                if not item["first"]:
                    item["first"] = f"H{number} {hunk.get('display') or hunk['file']}:{line_no}"
                quoted = _SAMPLE_VALUE.search(text, match.end())
                if quoted:
                    item["samples"].add(quoted.group(0)[1:-1].strip())
    if not rows:
        return ""
    anchor_families = {_key_family(key) for key in added_i18n_keys}
    ranked = [item for item in rows.items() if _key_signal_score(item[0]) >= 5]
    ranked.sort(
        key=lambda item: (0 if _key_family(item[0]) in anchor_families else 1,
                          -_key_signal_score(item[0]), -len(item[1]["files"]),
                          -item[1]["count"], item[0]),
    )
    lines = ["## 新增高信号键名（从 full.diff 新增行抽取，仅作定位线索，不是官网原文）"]
    lines.append("> 这些键名只说明「新增行里出现了它」。用 q.py trace 键1 键2 核对两侧原文，不能只看派生 i18n_keys。")
    families: dict[str, list[str]] = {}
    for key, _item in ranked:
        families.setdefault(_key_family(key), []).append(key)
    top_families = sorted(families.items(), key=lambda item: (-len(item[1]), item[0]))[:8]
    lines.append("> 同前缀词族（按候选键数，仅作定位线索）：" + "；".join(f"{name} {len(keys)} 个" for name, keys in top_families) + "。")
    anchor_lines: list[str] = []
    anchor_names: list[str] = []
    for key in added_i18n_keys:
        name = _key_family(key)
        if name not in anchor_names:
            anchor_names.append(name)
    if anchor_names:
        anchor_lines.append("## 最优先看：新增 i18n 键的同词族线索（定位线索，不是结论）")
        anchor_lines.append(
            "> i18n_keys 的差集只说明哪个键是「新增键」，不代表同族其它键不重要。"
            "逐项核对同族新旧原文，还要检查已有键的值在哪些语言发生变化。未变的同族文案只作背景。"
        )
        for name in anchor_names:
            members = [key for key in entries if _key_family(key) == name]
            rendered = _key_previews(members, entries, rows, limit=120)
            previews: list[str] = []
            for key in members:
                preview = rendered.get(key, "")
                if preview and preview not in previews:
                    previews.append(preview)
            anchor_lines.append(
                f"- {name} 词族（新增键 {', '.join(key for key in added_i18n_keys if _key_family(key) == name)}；"
                f"new 侧同族 {len(members)} 个键）的文案（仅线索）：" + " ｜ ".join(previews)
            )
            fail_like = [preview for preview in previews
                         if any(word in preview for word in ("无法注销", "注销失败", "欠费",
                                                               "无法直接退款", "后付费"))]
            if fail_like:
                anchor_lines.append(
                    "  - 其中「注销失败/限制」类并列文案（自动粗筛，必须逐条回原文核）："
                    + " ｜ ".join(fail_like[:12])
                )
    for name, keys in top_families[:2]:
        if name in anchor_names:
            continue
        rendered = _key_previews(keys, entries, rows, limit=120)
        examples: list[str] = []
        for key in keys:
            preview = rendered.get(key, "")
            if preview and preview not in examples:
                examples.append(preview)
        if examples:
            lines.append(f"- {name} 词族文案（仅线索）：" + " ｜ ".join(examples[:12]))
    shown = ranked if full else ranked[:30]
    candidate_previews = _key_previews(
        [key for key, _item in shown], entries, rows, limit=120)
    for key, item in shown:
        preview = candidate_previews.get(key, "")
        suffix = f"；文案：{preview}" if preview else ""
        both = sorted(item["hunks"] & removed.get(key, set()))
        if both:
            refs = ",".join(f"H{n}" for n in both[:6])
            more = f" 等，检索用 python3 tools/q.py diffgrep '{key}' --count" if len(both) > 6 else ""
            suffix = f"；同一差异块的旧行和新行都有此键 {len(both)} 处（{refs}{more}），核对值是否改变" + suffix
        lines.append(
            f"- {key}：{item['count']} 处 / {len(item['files'])} 个文件，示例 {item['first']}{suffix}"
        )
    if not ranked:
        return ""
    if len(shown) < len(ranked):
        lines.append(
            f"……共 {len(ranked)} 个高信号候选键名，只列前 {len(shown)} 个；"
            f"其余 {len(ranked) - len(shown)} 个用 python3 tools/q.py digest --full 查看"
        )
    return "\n".join(anchor_lines + lines)


def cmd_digest(args) -> int:
    """一屏总览：关键线索（派生 i18n 键值 / 新增高信号键名）先行，再给规模、归一化后仍有差异、字符串差异。

    这不是另一份材料，也不替代 full.diff：只是把 stat / scan / strings 三个
    常用入口一次输出，避免模型为了拿到同一批事实反复调用。默认小材料（full.diff
    <= 50KB）自动展开每处全部改动行；大材料按每处前 4 行，具体块用 get H# 取全文。
    """
    force_full = bool(getattr(args, "full", False))
    scan_full = force_full
    try:
        scan_full = scan_full or (ROOT / "full.diff").stat().st_size <= 50_000
    except OSError:
        pass
    lines = 100_000 if scan_full else 4
    snapshot = _diff_snapshot()
    hunks = _all_hunks(snapshot[1])
    stat_text = _stat_text(snapshot, digest=True)
    scan_text = _scan_text(hunks, top=100_000, lines=lines)
    strings_text = _strings_text(hunks, by_file=True)
    added_i18n_keys, entries, derived_text = _digest_bundle_facts()
    key_text = _digest_key_candidates_text(
        hunks, full=force_full, added_i18n_keys=added_i18n_keys, entries=entries)
    sections = []
    if key_text:
        sections.append(key_text)
    sections.append("## 本轮规模\n\n" + stat_text)
    if derived_text:
        sections.append("## 派生事实（仅作定位线索，不是官网原文）\n\n"
                        "> bundle_facts 的旧侧可能缺主包 / 语言包；判断「旧版有没有」"
                        "以两侧原文为准，可用 q.py trace 一次查多个键。"
                        "旧侧缺文件时，0 命中也不代表旧版没有。旧侧证据不足时标为待核实，不推测缺失原因。\n\n"
                        + derived_text)
    sections.extend([
        "## 归一化后仍有差异（每处先看前 %s 行）\n\n" % ("全部" if scan_full else "4") + scan_text,
        "## 新增 / 删除字符串（按文件）\n\n" + strings_text,
    ])
    text = "\n\n".join(sections)
    note = ("> 本摘要的原文部分只基于 full.diff（官网原文）；「最优先看：新增 i18n 键的同词族线索」「派生事实」只是定位线索，"
            "不是官网原文，不能当证据引用。"
            "整文件新增 / 删除的字符串只是该文件内容预览，不等于相对旧版的新增文案。"
            "大材料请先看「最优先看：新增 i18n 键的同词族线索」和「派生事实 / 新增高信号键名」；如果第一页只看到文件清单，"
            "继续用 --page 2 向后翻页。"
            "高信号候选超过 30 个时，完整候选用 python3 tools/q.py digest --full 查看。"
            "「归一化后仍有差异」只描述归一化结果；未列出的项仍可用 q.py hunks / get H# 核实，"
            "不能据此视为没有变化或没有业务价值。"
            "长文案已标省略范围与全文取法；差异窗口仅用于同组预览定位，不代表 full.diff 多处有变化，"
            "也不能当业务结论，须用 trace / get 等核对原文。"
            "未配对材料不在 full.diff 内，可用 q.py strings --sides 跨两侧找线索。"
            "要看某一块全文：q.py get H#。\n\n")
    hint = "python3 tools/q.py digest --full" if force_full else "python3 tools/q.py digest"
    return _emit(note + text, page=getattr(args, "page", 1), hint=hint,
                 max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- find


def _window(line: str, center: int | None, width: int = 180, *, locator: str = "") -> str:
    """以命中列为中心取一段窗口；整行放得下就原样返回。

    旧版对每行硬截 [:200]，命中在第 10 万列时命中词根本看不见（2026-12-10 实测
    quote 单行输出 100,739 字符、find 命中列 100,648 却只打前 200 字符）。
    这里的窗口**永远以命中列为中心**，并且显式告诉模型这行有多长、怎么拿全。
    """
    if len(line) <= width * 2:
        return line
    if center is None:
        start = 0
    else:
        start = max(0, center - width)
        if start + width * 2 > len(line):
            start = max(0, len(line) - width * 2)
    end = min(len(line), start + width * 2)
    tail = f"，要看全行用 quote {locator}" if locator else ""
    return f"…[本行 {len(line)} 字符，显示第 {start + 1}-{end}{tail}]…{line[start:end]}…"


_LINE_BREAK = re.compile(r"[\n\v\f\x1c-\x1e\x85\u2028\u2029]")


def _window_bounds(text: str, offsets: array, start: int, stop: int, args) -> tuple[int, int, str]:
    if args.ctx is None:
        left = max(0, start - args.before)
        right = min(len(text), stop + args.after)
    else:
        first = bisect_right(offsets, start) - 1
        past = bisect_right(offsets, stop - 1) + args.ctx
        left = offsets[max(0, first - args.ctx)]
        boundary = offsets[past] - 1 if past < len(offsets) else len(text) - int(offsets[-1] == len(text))
        right = max(stop, boundary)
    if not args.max_chars or right - left <= args.max_chars:
        return left, right, ""
    lead = max(0, (args.max_chars - (stop - start)) // 2)
    left = max(left, min(start - lead, right - args.max_chars))
    right = left + args.max_chars
    note = f"（按 --max-chars 限 {args.max_chars} 字符"
    return left, right, note + ("，命中本身未显示完整）" if stop > right else "）")


def _window_locator(rel: str, offsets: array, left: int, right: int) -> str:
    first = bisect_right(offsets, left)
    end = bisect_right(offsets, right - 1)
    return f"{rel}:{first}" if first == end else f"{rel}:{first}-{end}"


def _window_proofs(rel: str, text: str, offsets: array,
                   windows: list[tuple[int, int, str]], cap: int | None) -> list[str]:
    merged = []
    for left, right, tag in sorted(windows):
        if merged and left < merged[-1][1] and (not cap or right - merged[-1][0] <= cap):
            merged[-1][1] = max(merged[-1][1], right)
            merged[-1][2].append(tag)
        else:
            merged.append([left, right, [tag]])
    out = []
    for left, right, tags in merged:
        out.append("  " + "、".join(tags))
        # 留出路径与转义的空间，避免分页器拆开单条 JSON 引文。
        step = max(1, (OUTPUT_LIMIT - 128 - 6 * len(rel)) // 6)
        if right - left > step:
            out.append("  长窗口分段，逐段核对，不要将片段拼成一条引文。")
        for pos in range(left, right, step):
            end = min(pos + step, right)
            locator = _window_locator(rel, offsets, pos, end)
            quote = text[pos:end]
            if not quote.strip():
                out.append(f"  {locator} 仅空白，不能作引文。")
                continue
            line = json.dumps({"locator": locator, "quote": quote}, ensure_ascii=False)
            out.append(line.translate({0x85: r"\u0085", 0x2028: r"\u2028", 0x2029: r"\u2029"}))
    return out


def _window_side(paths: list[Path], patterns: list[re.Pattern], args,
                 unreadable: list[tuple[str, str]]) -> list[str] | tuple[int, list[dict]]:
    counts = [{} for _ in patterns]
    hits = [0] * len(patterns)
    rows = [0] * len(patterns)
    samples = [[] for _ in patterns]
    proofs = []
    scanned = 0
    for path in paths:
        rel = _rel(path)
        if args.file and args.file not in rel:
            continue
        try:
            text = _read(path)
        except OSError as exc:
            unreadable.append((rel, _error_detail(exc)))
            continue
        scanned += 1
        offsets = None
        windows = []
        for i, pattern in enumerate(patterns):
            last = 0
            for match in pattern.finditer(text):
                start, stop = match.span()
                if start == stop:
                    continue
                if args.counts and (entry := counts[i].get(match[0])) is not None:
                    entry[0] += 1
                    continue
                if offsets is None:
                    # 与 quote 的 splitlines 一致。大文件只建一次行首表，避免按命中反复扫描前缀。
                    offsets = array("Q", [0])
                    offsets.extend(m.end() for m in _LINE_BREAK.finditer(text))
                number = bisect_right(offsets, start)
                if args.counts:
                    counts[i][match[0]] = [1, (rel, number, start - offsets[number - 1] + 1)]
                    continue
                rows[i] += number != last
                last = number
                hits[i] += 1
                if hits[i] <= args.skip or len(samples[i]) >= args.limit:
                    continue
                col = start - offsets[number - 1] + 1
                left, right, note = _window_bounds(text, offsets, start, stop, args)
                if args.proof:
                    tag = f"词{i + 1}#{hits[i]} 第{number}行{col}列{note}"
                    windows.append((left, right, tag))
                    samples[i].append(tag)
                    continue
                locator = _window_locator(rel, offsets, left, right)
                clip = ("…" if left else "") + json.dumps(text[left:right], ensure_ascii=False)
                samples[i].append(f"  #{hits[i]} {rel}:{number} 第 {col} 列 · quote {locator}{note}\n"
                                  f"  {clip}{'…' if right < len(text) else ''}")
        if windows:
            proofs.extend(_window_proofs(rel, text, offsets, windows, args.max_chars))
    if args.counts:
        return scanned, counts
    out = [f"可读文件 {scanned} 个"]
    for i, (word, total, line_count, shown) in enumerate(zip(args.words, hits, rows, samples), 1):
        label = f"词{i} " if args.proof else ""
        out.append(f"{label}{word!r}：{total} 次，起点在 {line_count} 行，展示 {len(shown)} 次")
        if not args.proof:
            out.extend(shown)
        if total > args.skip + len(shown):
            out.append(f"  后续命中加 --skip {args.skip + len(shown)}，翻页只看本批。")
    return out + proofs


def _diff_frequencies(patterns: list[re.Pattern], args):
    buckets = {side: [{} for _ in patterns] for side in ("old", "new")}
    blocks = []
    removed = added = 0
    for number, hunk in _selected_hunks(args):
        blocks.append(number)
        removed += len(hunk["minus"])
        added += len(hunk["plus"])
        for _, _, line, mark, text in _change_rows([hunk]):
            side = "old" if mark == "-" else "new"
            for i, pattern in enumerate(patterns):
                entries = buckets[side][i]
                for match in pattern.finditer(text):
                    if not match[0]:
                        continue
                    entry = entries.get(match[0])
                    if entry is None:
                        path = _groups_path(hunk, side) or "?"
                        entry = [0, (path, line, match.start() + 1), {}]
                        entries[match[0]] = entry
                    entry[0] += 1
                    by_hunk = entry[2]
                    by_hunk[number] = by_hunk.get(number, 0) + 1
    scope = [f"full.diff 共选 {len(blocks)} 块，原始 -{removed}/+{added} 行。"
             "仅按删行、增行逐行统计，不含上下文与未配对文件，不跨行。"
             "块内旧/新次数不代表功能增删。用 get H# 和 window --proof 查两侧原文。"]
    if args.file:
        scope.append(f"仅选旧或新路径含 {args.file!r} 的块，两侧一起计数。")
    if args.hunks:
        scope.append(f"编号范围：{args.hunks}")
    return buckets["old"], buckets["new"], blocks, scope


def _hunk_frequency_lines(args, old_counts: list[dict], new_counts: list[dict],
                          blocks: list[int]) -> list[str]:
    out = ["按每个检索词的块内频次变化归组，只合并变化值及其旧/新次数完全相同的块。"
           "次数相同不说明语义相同。去掉 --by-hunk 用 --diff 看各值和首个位置。"
           "--skip / --limit 按组取。"]
    for word, old, new in zip(args.words, old_counts, new_counts):
        changed = {}
        matched = set()
        for value in sorted(old.keys() | new.keys()):
            before = old[value][2] if value in old else {}
            after = new[value][2] if value in new else {}
            for number in before.keys() | after.keys():
                matched.add(number)
                a, b = before.get(number, 0), after.get(number, 0)
                if a != b:
                    changed.setdefault(number, []).append((value, a, b))
        groups = {}
        for number in blocks:
            if number in changed:
                groups.setdefault(tuple(changed[number]), []).append(number)
        out.append(f"=== {word!r} · 命中 {len(matched)} 块，频次有变 {len(changed)} 块，"
                   f"共 {len(groups)} 组 ===")
        for label, numbers in (("命中且频次相同", matched - changed.keys()),
                               ("未命中", set(blocks) - matched)):
            if numbers:
                out.append(f"{label} {len(numbers)} 块：" + ",".join(f"H{n}" for n in sorted(numbers)))
        for index, (changes, numbers) in enumerate(groups.items(), 1):
            if not args.skip < index <= args.skip + args.limit:
                continue
            out.append(f"组 {index} · " + ",".join(f"H{n}" for n in numbers))
            out.append("  " + "、".join(f"{json.dumps(value, ensure_ascii=False)} {a}→{b}"
                                      for value, a, b in changes))
        if args.skip + args.limit < len(groups):
            out.append(f"  后续分组加 --skip {args.skip + args.limit} --limit {args.limit}")
        elif groups and args.skip >= len(groups):
            out.append("  已到分组末尾，调小 --skip 可回看。")
    return out


def _frequency_lines(args, old_counts: list[dict], new_counts: list[dict]) -> list[str]:
    out = []
    for index, word in enumerate(args.words):
        old_bucket = old_counts[index]
        new_bucket = new_counts[index]
        rows = []
        for value in set(old_bucket) | set(new_bucket):
            old_entry = old_bucket.get(value, (0, None))
            new_entry = new_bucket.get(value, (0, None))
            rows.append((value, old_entry[0], new_entry[0],
                         new_entry[0] - old_entry[0], old_entry[1], new_entry[1]))
        rows.sort(key=lambda row: (-abs(row[3]), -(row[1] + row[2]), row[0]))
        out.append("")
        out.append(f"=== 检索词 {word!r} · 不同匹配值 {len(rows)} 个 · "
                   f"旧共 {sum(row[1] for row in rows)} 次 / "
                   f"新共 {sum(row[2] for row in rows)} 次 ===")
        if not rows:
            out.append("  （两侧均无命中）")
            continue
        shown = rows[args.skip:args.skip + args.limit]
        if not shown:
            out.append(f"  当前 --skip {args.skip} 已到达不同值末尾（共 {len(rows)} 个）；"
                       "将 --skip 调小可回看。")
            continue
        for value, old_count, new_count, diff, old_sample, new_sample in shown:
            kind = "仅旧" if new_count == 0 else "仅新" if old_count == 0 else "变化" if diff else "相同"
            old_pos = f"{old_sample[0]}:{old_sample[1]} 第 {old_sample[2]} 列" if old_sample else "无"
            new_pos = f"{new_sample[0]}:{new_sample[1]} 第 {new_sample[2]} 列" if new_sample else "无"
            diff_text = "0" if diff == 0 else f"{diff:+d}"
            out.append(
                f"  [{kind}] {json.dumps(value, ensure_ascii=False)} | 旧 {old_count} | "
                f"新 {new_count} | 差 {diff_text} | 旧首样 {old_pos} | 新首样 {new_pos}"
            )
            if args.diff:
                old_hits = old_bucket[value][2] if old_count else {}
                new_hits = new_bucket[value][2] if new_count else {}
                out.append("    块内旧/新：" + "、".join(
                    f"H{n} {old_hits.get(n, 0)}/{new_hits.get(n, 0)}"
                    for n in sorted(old_hits.keys() | new_hits.keys())))
        next_skip = args.skip + len(shown)
        if next_skip < len(rows):
            out.append(f"  续看：本词后续匹配值加 --skip {next_skip} "
                       f"--limit {args.limit}（按值取）。")
    return out


def cmd_window(args) -> int:
    if args.by_hunk:
        args.diff = True
    if args.hunks and not args.diff:
        sys.exit("--hunks 仅用于 window --diff 的变化块频次")
    if args.diff:
        if any(value is not None for value in (args.before, args.after, args.around, args.max_chars)):
            sys.exit("--diff 只统计变化行的频次，不能指定窗口长度")
        args.counts = True
    if args.ctx is not None:
        if args.ctx < 0 or any(v is not None for v in (args.around, args.before, args.after)):
            sys.exit("--ctx 取前后行数，必须非负，不能和 --around、--before、--after 同用")
    if args.counts and (args.proof or args.ctx is not None):
        sys.exit("--counts 只看频次，不能和 --proof 或 --ctx 同用")
    if args.around is None:
        args.around = 160
    args.before = args.around if args.before is None else args.before
    args.after = args.around if args.after is None else args.after
    if min(args.before, args.after, args.around, args.skip) < 0 or args.limit < 1:
        sys.exit("前后字符数和 --skip 不能为负，--limit 必须为正")
    if not all(args.words):
        sys.exit("检索词不能为空")
    if args.max_chars is not None and args.max_chars < 1:
        sys.exit("--max-chars 必须为正")
    try:
        patterns = [re.compile(word if args.regex else re.escape(word),
                               re.IGNORECASE if args.ignore_case else 0) for word in args.words]
    except re.error as exc:
        sys.exit(f"正则有误：{exc}")
    paths = {side: _files(side) for side in ("old", "new")}
    sides = tuple(side for side in paths if getattr(args, side)) or tuple(paths)
    unreadable = []
    counts_mode = bool(getattr(args, "counts", False))
    if counts_mode:
        if len(sides) != 2:
            sys.exit("--counts 对照两侧频次，请去掉单侧选项；仅看单侧命中次数请去掉 --counts")
        source = "所选变化行" if args.diff else "两侧全量"
        out = [f"命中值频次（{source}统计，不解释语义；正则按完整匹配；差值 = 新 - 旧；零宽匹配不计入）。"]
        if not args.by_hunk:
            out.append("排序：先列频次变化（|差值| 大在前），再列相同值；"
                       "--skip / --limit 按每个检索词两侧合并后的不同匹配值取。")
    else:
        unit = "跨行字符窗口" if args.ctx is None else f"命中行及前后各 {args.ctx} 行"
        out = [f"{unit}，按词、按侧统计非空不重叠命中，不代表调用次数。"]
        out.append("同文件重叠窗口合并展示，逐条 JSON 取自连续原文。核清条件后再引用。"
                   if args.proof else "窗口用 JSON 转义，逐字引文请用 quote。")
        if len(sides) == 1:
            out.append(f"仅查 {sides[0]}/，不能据此判断新增或删除。")
    if args.file and not args.diff:
        out.append(f"仅查路径含 {args.file!r} 的文件，未覆盖其他路径。")
    if args.diff:
        old_counts, new_counts, blocks, notes = _diff_frequencies(patterns, args)
        out.extend(notes)
    else:
        results = {side: _window_side(paths[side], patterns, args, unreadable) for side in sides}
        if counts_mode:
            old_scanned, old_counts = results["old"]
            new_scanned, new_counts = results["new"]
            out.append(f"可读文件：old {old_scanned} 个，new {new_scanned} 个。")
    if args.by_hunk:
        out.extend(_hunk_frequency_lines(args, old_counts, new_counts, blocks))
    elif counts_mode:
        out.extend(_frequency_lines(args, old_counts, new_counts))
    else:
        for side in sides:
            out.append(f"=== {side}/ ===")
            out.extend(results[side])
    scope = _scan_scope_lines(sides, paths, unreadable)
    return _emit("\n".join(scope + out), page=args.page, hint=_hint(args), max_lines=args.max_lines)


def _scan_file(path: Path, pattern, args, limit: int) -> tuple[int, int, list[str]]:
    """在一个文件里搜：返回（命中总数, 已显示数, 片段）。不直接 print，交给 _emit 分页。

    命中总数必须扫完整个文件——只数到 limit 就停，模型就看不到「其实共有 N 处」，
    2026-12-10 实测有代理因此把默认 20 条上限误判成「没有调用点」，改用 grep 直搜
    才发现真实分支在第 37681 行。显示仍然按 limit 收口，总数照实给。
    """
    lines = _read(path).splitlines()
    rel = _rel(path)
    total = 0
    shown = 0
    out: list[str] = []
    for index, line in enumerate(lines):
        match = pattern.search(line)
        if not match:
            continue
        total += 1
        if shown >= limit:
            continue
        shown += 1
        column = match.start()
        locator = f"{rel}:{index + 1}"
        head = locator
        if len(line) > 300:
            head += f"（命中在第 {column + 1} 列，本行 {len(line)} 字符）"
        out.append("")
        out.append(head)
        for offset in range(max(0, index - args.ctx), min(len(lines), index + args.ctx + 1)):
            mark = ">" if offset == index else " "
            if offset == index:
                text = line if getattr(args, "full", False) else _window(line, column, locator=locator)
            else:
                text = _window(lines[offset], None, locator=f"{rel}:{offset + 1}")
            out.append(f" {mark} {offset + 1:>6}| {text}")
    return total, shown, out


def _compile_search(pattern: str):
    """编译搜索用的正则；编不过就按字面量兜底。返回（正则, 是否按字面量）。

    2026-12-10 实测：模型 `q.py find '****'` 直接抛 re.error: nothing to repeat，
    整条命令崩掉、白跑一轮。搜索命令不该因为「关键字长得像正则」就失败——编不过
    就 re.escape 当字面量搜，并在输出里明说，模型自己知道换了口径。
    """
    try:
        return re.compile(pattern, re.I), False
    except re.error:
        return re.compile(re.escape(pattern), re.I), True


def _find_limit(args) -> int:
    """--limit 与 --full 的优先级。

    默认 20 条是历史口径（够用、省输出）；显式给了 --limit 就听它的；只给 --full
    表示「整行 + 全给我」，此时不再受默认 20 条限制——否则「用 --full 看全部」这句
    提示就是骗人的。
    """
    limit = getattr(args, "limit", None)
    if limit is not None:
        return limit
    return 10 ** 9 if getattr(args, "full", False) else 20


def _line_hits(rel: str, pattern, context: dict[str, list[str]] | None
               ) -> tuple[dict[str, list[tuple[int, str, int]]], str | None]:
    """按去首尾空白后的行内容分组，保留一个文件中每条命中的位置。"""
    hits: dict[str, list[tuple[int, str, int]]] = {}
    if not rel:
        return hits, None
    try:
        raw = _read(ROOT / rel)
    except OSError as exc:
        return hits, _error_detail(exc)
    lines = raw.splitlines()
    if context is not None:
        context[rel] = lines
    for index, line in enumerate(lines, 1):
        match = pattern.search(line)
        if match:
            hits.setdefault(line.strip(), []).append((index, line, match.start()))
    return hits, None


def _find_context(lines: list[str], rel: str, line_index: int, column: int,
                  ctx: int, full: bool) -> list[str]:
    if not (1 <= line_index <= len(lines)):
        return []
    start = max(0, line_index - 1 - ctx)
    end = min(len(lines), line_index + ctx)
    side = "旧" if rel.startswith("old/") else "新"
    out = [f"      {side} {rel}:{line_index}"]
    for offset in range(start, end):
        mark = ">" if offset == line_index - 1 else " "
        center = column if offset == line_index - 1 else None
        text = lines[offset] if full else _window(
            lines[offset], center, locator=f"{rel}:{offset + 1}")
        out.append(f"      {mark} {offset + 1:>4}| {text}")
    return out


def _find_compare(pattern, limit: int, full: bool, ctx: int | None) -> list[str]:
    """按已确认的文件对逐个扫描，避免改名被报为删增，也不在内存里攒全仓命中。"""
    old_files = {path.relative_to(ROOT / "old").as_posix() for path in _files("old")}
    new_files = {path.relative_to(ROOT / "new").as_posix() for path in _files("new")}
    missing_dirs = _missing_directories(("old", "new"))
    pairs, unmatched, gaps, metadata_error = _pair_inventory(old_files, new_files)
    old_only = old_files - set(pairs.values())
    pair_gaps = [gap for gap in gaps if "path" not in gap]
    gap_by_old = {gap["old_name"]: gap for gap in pair_gaps if gap["has_old"]}
    gap_by_new = {gap["new_name"]: gap for gap in pair_gaps if gap["has_new"]}
    groups = [(pairs.get(name), name) for name in sorted(new_files)]
    groups.extend((name, None) for name in sorted(old_only))
    out = ["旧/新 左右对照：= 两侧都有（内容相同）、+ 仅新版命中、- 仅旧版命中、? 缺证或未配对。"
           "单侧命中不一定代表新增或删除。重复行按出现顺序对照，不能据此确定增删位置。"]
    total = shown = 0
    paired_hits = paired_same = paired_diff = 0
    old_hit_files = new_hit_files = 0
    outside_unpaired: list[str] = []
    outside_single: list[str] = []
    outside_declared: list[str] = []
    unreadable: list[tuple[str, str]] = []
    for old, new in groups:
        side_lines: dict[str, list[str]] | None = {} if ctx is not None else None
        before, after = ("old/" + old if old else ""), ("new/" + new if new else "")
        declared_gap = (gap_by_old.get(old) if old else None) or (gap_by_new.get(new) if new else None)
        left, left_error = _line_hits(before, pattern, side_lines)
        right, right_error = _line_hits(after, pattern, side_lines)
        if left_error:
            unreadable.append((before, left_error))
        if right_error:
            unreadable.append((after, right_error))
        read_error = bool(left_error or right_error)
        if left:
            old_hit_files += 1
        if right:
            new_hit_files += 1
        if old and new:
            if not read_error and (left or right):
                paired_hits += 1
                same_counts = (left.keys() == right.keys()
                               and all(len(left[key]) == len(right[key]) for key in left))
                if same_counts:
                    paired_same += 1
                else:
                    paired_diff += 1
        else:
            if declared_gap:
                if left:
                    outside_declared.append(before)
                if right:
                    outside_declared.append(after)
            else:
                if left:
                    (outside_unpaired if before in unmatched else outside_single).append(before)
                if right:
                    (outside_unpaired if after in unmatched else outside_single).append(after)
        count = sum(
            max(len(left.get(key, ())), len(right.get(key, ())))
            for key in left.keys() | right.keys()
        )
        total += count
        if not count or shown >= limit:
            continue
        unknown = bool(missing_dirs or metadata_error or declared_gap or read_error
                       or before in unmatched or after in unmatched)
        if declared_gap:
            gap_paths = f"old/{declared_gap['old_name']} ↔ new/{declared_gap['new_name']}"
            gap_label = {"both": "两侧均缺", "old": "仅缺旧侧", "new": "仅缺新侧"}[
                declared_gap["state"]]
            label = f"{gap_paths}（已声明配对，{gap_label}，仅供核实）"
        elif read_error:
            bad = [f"{path}（{error}）" for path, error in (
                (before, left_error), (after, right_error)) if error]
            pair_paths = f"{before} ↔ {after}" if before and after else before or after
            label = f"{pair_paths}（不可读：{'；'.join(bad)}，仅供核实）"
        elif before in unmatched or after in unmatched:
            label = f"{after or before}（未配对，仅供核实）"
        else:
            label = f"{before} → {after}" if old and new and old != new else new or old
        out.append("\n" + label)
        entries = []
        for key, right_rows in right.items():
            left_rows = left.get(key, [])
            paired = 0 if unknown else min(len(left_rows), len(right_rows))
            for row_index in range(paired):
                index, text, column = right_rows[row_index]
                old_index, _, old_column = left_rows[row_index]
                sides = [(before, old_index, old_column), (after, index, column)]
                entries.append((index, f"= 新 {index} / 旧 {old_index}",
                                text, column, after, sides))
            for index, text, column in right_rows[paired:]:
                entries.append((index, f"{'?' if unknown else '+'} 新 {index}",
                                text, column, after, [(after, index, column)]))
        for key, left_rows in left.items():
            for index, text, column in left_rows[len(right.get(key, ())):]:
                entries.append((index, f"{'?' if unknown else '-'} 旧 {index}",
                                text, column, before, [(before, index, column)]))
        entries.sort(key=lambda item: item[0])
        chunk = entries[:limit - shown]
        for index, mark, text, column, path, sides in chunk:
            rendered = text if full else _window(text, column, locator=f"{path}:{index}")
            out.append(f"    {mark} | {rendered}")
            if ctx is not None and side_lines is not None:
                for side_path, side_index, side_column in sides:
                    out.extend(_find_context(
                        side_lines[side_path], side_path, side_index, side_column, ctx, full))
        shown += len(chunk)
        if count > len(chunk):
            out.append(f"    …… 该文件还有 {count - len(chunk)} 行未列出（--limit 调大）")
    unpaired_list = "、".join(sorted(outside_unpaired))
    single_list = "、".join(sorted(outside_single))
    unpaired_part = f"{len(outside_unpaired)} 个" + (f"（{unpaired_list}）" if unpaired_list else "")
    single_part = f"{len(outside_single)} 个" + (f"（{single_list}）" if single_list else "")
    stats_line = (
        f"全量事实（不受 --limit 影响）：已确认配对中有命中 {paired_hits} 对，"
        f"去首尾空白后命中行内容及次数相同 {paired_same} 对、不同 {paired_diff} 对"
        "（不同含仅一侧命中）；"
        f"旧侧命中文件 {old_hit_files} 个、新侧命中文件 {new_hit_files} 个（均含配对外）；"
        f"配对外命中文件：未配对 {unpaired_part}，单侧/未确认配对 {single_part}。"
        "仅计数，不作业务判断。"
    )
    extras: list[str] = []
    if pair_gaps:
        extras.append(f"已声明配对缺文件 {len(pair_gaps)} 对（不计入确定比较）")
    if unreadable:
        extras.append(f"不可读文件 {len(unreadable)} 个（不计入确定比较）")
    if outside_declared:
        extras.append(f"已声明配对缺证命中 {len(outside_declared)} 个")
    if extras:
        stats_line += " " + "；".join(extras) + "。"
    scope_lines = missing_dirs + _coverage_lines(gaps, metadata_error, unreadable)
    out.insert(1, stats_line)
    for offset, line in enumerate(scope_lines, 2):
        out.insert(offset, line)
    if not total:
        out.append("当前可读材料没有命中；缺证范围见上" if scope_lines else "没有命中")
    elif total > shown:
        tail = "（仅当前可读材料）" if scope_lines else ""
        out.append(f"\n共 {total} 行，已显示前 {shown} 行，用 --limit 看全部{tail}")
    return out


def _locate_many(args) -> int:
    """一次定位多个原文片段：每条给 文件:行号 + 命中列 + 以命中点为中心的窗口。

    实测模型要确认「这几个片段到底在哪、原文长什么样」时，只能 grep -n 拼一长串
    正则（10 份日志里 29 次），单次吐 20 万字符、还得自己数行。这里把同一件事压成
    一次几 KB：逐片段列命中，窗口以命中列为中心，命中总数照实给。
    """
    needles = [str(part).strip() for part in args.any if str(part).strip()]
    if not needles:
        sys.exit("--any 后面至少要给一个片段")
    around = max(1, getattr(args, "around", 200))
    full = getattr(args, "full", False)
    per = _find_limit(args) if full or getattr(args, "limit", None) is not None else 5
    paths = {"old": _files("old"), "new": _files("new")}
    scanned_sides = ("old", "new") if getattr(args, "old", False) else ("new",)
    sides = [(side, paths[side]) for side in scanned_sides]
    results: list[tuple[str, int, list[tuple[str, str]]]] = []
    unreadable: dict[str, str] = {}
    # 同一批片段共享一次文件读取和逐行小写转换；输出仍严格按输入片段顺序。
    # 每批至多 8 个片段，超大输出窗口退到逐片段扫描，控制候选窗口的内存。
    width = 2 * around + 256
    batch_size = max(1, min(8, 256_000 // max(1, width)))
    for start in range(0, len(needles), batch_size):
        batch = needles[start:start + batch_size]
        lowered = [needle.lower() for needle in batch]
        totals = [0] * len(batch)
        previews = [[] for _ in batch]
        for _side, side_paths in sides:
            for path in side_paths:
                rel = _rel(path)
                if rel in unreadable:
                    continue
                try:
                    lines = _read(path).splitlines()
                except OSError as exc:
                    unreadable[rel] = _error_detail(exc)
                    continue
                for index, line in enumerate(lines, 1):
                    folded = line.lower()
                    for n, needle in enumerate(lowered):
                        column = folded.find(needle)
                        if column < 0:
                            continue
                        totals[n] += 1
                        if len(previews[n]) >= per:
                            continue
                        rendered = line if full else _window(
                            line, column, width=around, locator=f"{rel}:{index}")
                        where = f"{rel}:{index}（命中第 {column + 1} 列，本行 {len(line)} 字符）"
                        previews[n].append((where, rendered))
        results.extend(zip(batch, totals, previews))
    scope_lines = _scan_scope_lines(scanned_sides, paths, list(unreadable.items()))
    display = "显示完整命中行" if full else f"每处给命中点前后各 {around} 字符"
    out = [
        f"按字面量定位 {len(needles)} 个片段（不区分大小写；{display}）",
        *scope_lines,
    ]
    for needle, total, preview in results:
        out.append(f"\n### {needle}")
        for where, rendered in preview:
            out.append(where)
            out.append(f"  {rendered}")
        shown = len(preview)
        if not total:
            out.append("  （当前可读材料 0 处；缺证范围见上）" if scope_lines else "  （0 处）")
        elif total > shown:
            out.append(f"  共 {total} 处，已显示前 {shown} 处（--limit 调大看更多）")
        else:
            out.append(f"  共 {total} 处")
    return _emit("\n".join(out), page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


def cmd_find(args) -> int:
    if not any((ROOT / side).is_dir() for side in ("old", "new")):
        sys.exit("当前目录下没有 old/ 或 new/，请在判读工作目录里运行")
    if getattr(args, "any", None):
        if getattr(args, "pattern", None):
            sys.exit("find 不能同时给位置词和 --any：请用 `find '词'` 或 "
                     "`find --any '片段1' '片段2'`；多个词用 trace")
        return _locate_many(args)
    if not args.pattern:
        sys.exit("要么给一个搜索词（find 词），要么用 --any 一次给多个片段")
    pattern, literal = _compile_search(args.pattern)
    want_old = getattr(args, "old", False)
    want_new = getattr(args, "new", False)
    ctx = getattr(args, "ctx", None)
    if ctx is not None and ctx < 0:
        sys.exit("--ctx 不能小于 0")
    full = getattr(args, "full", False)
    limit = _find_limit(args)
    summary: list[str] = []
    if literal:
        summary.append(f"（{args.pattern} 不是合法正则，已按字面量搜索）")
    if want_old and want_new:
        text = "\n".join(summary + _find_compare(pattern, limit, full, ctx))
        return _emit(text, page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))
    args.ctx = 4 if ctx is None else ctx
    paths = {"old": _files("old"), "new": _files("new")}
    # --old 是旧口径「同时搜 old/」，所以 old + new；只给 --new（或不给）只搜 new/。
    scanned_sides = ("old", "new") if want_old else ("new",)
    sides = [(side, paths[side]) for side in scanned_sides]
    shown_by_side: dict[str, int] = {}
    total_by_side: dict[str, int] = {}
    body: list[str] = []
    unreadable: list[tuple[str, str]] = []
    for side, side_paths in sides:
        shown = total = 0
        for path in side_paths:
            try:
                found, displayed, text = _scan_file(path, pattern, args, max(0, limit - shown))
            except OSError as exc:
                unreadable.append((_rel(path), _error_detail(exc)))
                continue
            total += found
            shown += displayed
            body.extend(text)
        shown_by_side[side], total_by_side[side] = shown, total
    # 计数放最前面：翻到第 1 页就能看到「到底有没有命中」，片段在后面分页展开。
    scope_lines = _scan_scope_lines(scanned_sides, paths, unreadable)
    for side, total in total_by_side.items():
        prefix = "可读范围内 " if scope_lines and not total else ""
        note = ""
        if side == "old" and not total and not scope_lines:
            note = "（仅限现有材料，是否属于新增还需核对旧侧完整性及对应原文）"
        summary.append(f"{side}/：{prefix}{total} 处命中{note}")
    summary.extend(scope_lines)
    if not any(total_by_side.values()):
        summary.append("当前可读材料没有命中；缺证范围见上" if scope_lines else "没有命中")
    # 超过上限必须说清楚「你看到的不是全部」——这是实测里最坑的一处误判来源。
    for side in ("old", "new"):
        if total_by_side.get(side, 0) > shown_by_side.get(side, 0):
            summary.append(f"{side}/ 共 {total_by_side[side]} 处，"
                           f"已显示前 {shown_by_side[side]} 处，用 --limit 或 --full 看全部")
    text = "\n".join(summary) + "\n" + "\n".join(body)
    return _emit(text, page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- trace


TRACE_PAD = 180
TRACE_WINDOW = TRACE_PAD * 2
TRACE_LABEL = 32
TRACE_DEFAULT_CTX = 4
TRACE_DEFAULT_LIMIT = 5
TRACE_EXTRA_PREVIEW = 3
TRACE_OCCURRENCE_MAX = 1000


def _trace_patterns(words: list[str]) -> list[re.Pattern[str]]:
    return [re.compile(re.escape(word), re.IGNORECASE) for word in words]


def _trace_matches(line: str, patterns: list[re.Pattern[str]]) -> list[tuple[int, int, int]]:
    return [(index, match.start(), match.end())
            for index, pattern in enumerate(patterns)
            if (match := pattern.search(line)) is not None]


def _trace_word_label(word: str, index: int) -> str:
    return word if len(word) <= TRACE_LABEL else f"{word[:24]}…#{index}(长{len(word)})"


def _trace_tag(match: tuple[int, int, int], words: list[str],
               window_end: int | None = None, *, ordinal: int = 1) -> str:
    word_index, start, end = match
    label = _trace_word_label(words[word_index], word_index + 1)
    occurrence = f"#{ordinal}" if ordinal > 1 else ""
    tag = f"{label}{occurrence}@{start + 1}"
    if end - start > TRACE_WINDOW or (window_end is not None and end > window_end):
        tag += f"(超窗截断,完整{start + 1}-{end})"
    return tag


def _trace_context_ranges(hit_lines: dict[int, list[tuple[int, int, int]]], ctx: int,
                          total_lines: int) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for line_no in sorted(hit_lines):
        start = max(1, line_no - ctx)
        end = min(total_lines, line_no + ctx)
        if start > end:
            continue
        if ranges and start <= ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
        else:
            ranges.append((start, end))
    return ranges


def _trace_match_window(line_length: int, start: int, end: int) -> tuple[int, int]:
    if end - start > TRACE_WINDOW:
        return start, min(line_length, start + TRACE_WINDOW)
    low = max(0, start - TRACE_PAD)
    high = min(line_length, max(end, low + TRACE_WINDOW))
    if high - low > TRACE_WINDOW:
        low = max(0, high - TRACE_WINDOW)
    return low, high


def _trace_windows(line_length: int,
                   matches: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    intervals = [_trace_match_window(line_length, start, end)
                 for _word_index, start, end in matches]
    merged: list[tuple[int, int]] = []
    for low, high in sorted(intervals):
        if merged and low <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], high))
        else:
            merged.append((low, high))
    return merged


def _trace_select_occurrences(line: str, patterns: list[re.Pattern[str]],
                              first_matches: list[tuple[int, int, int]],
                              occurrence: int) -> tuple[
                                  list[tuple[int, int, int]],
                                  dict[int, tuple[int, int]]]:
    if occurrence <= 1:
        return first_matches, {}
    selected: list[tuple[int, int, int]] = []
    missing: dict[int, tuple[int, int]] = {}
    for word_index, _start, _end in first_matches:
        chosen = None
        count = 0
        for count, match in enumerate(patterns[word_index].finditer(line), 1):
            if count == occurrence:
                chosen = match
                break
        if chosen is None:
            selected.append((word_index, _start, _end))
            missing[word_index] = (count, occurrence)
        else:
            selected.append((word_index, chosen.start(), chosen.end()))
    return selected, missing


def _trace_extra_hits(line: str, pattern: re.Pattern[str], chosen_ordinal: int,
                      low: int, high: int) -> tuple[list[tuple[int, int, int]], bool]:
    extras: list[tuple[int, int, int]] = []
    for ordinal, match in enumerate(pattern.finditer(line), 1):
        if ordinal == chosen_ordinal or low <= match.start() < high:
            continue
        if len(extras) < TRACE_EXTRA_PREVIEW:
            extras.append((ordinal, match.start(), match.end()))
            continue
        return extras, True
    return extras, False


def _trace_extra_hints(rel: str, line_no: int, line: str, words: list[str],
                       patterns: list[re.Pattern[str]],
                       matches: list[tuple[int, int, int]], occurrence: int,
                       missing: dict[int, tuple[int, int]]) -> list[str]:
    hints: list[str] = []
    for word_index, count, requested in sorted(
            (word_index, count, requested)
            for word_index, (count, requested) in missing.items()):
        hints.append(
            f"      ! {_trace_word_label(words[word_index], word_index + 1)} "
            f"本行仅 {count} 处，--occurrence {requested} 不存在；仍显示第 1 处"
        )
    if len(line) <= TRACE_WINDOW:
        return hints
    missing_words = set(missing)
    for word_index, start, end in matches:
        ordinal = 1 if word_index in missing_words else occurrence
        low, high = _trace_match_window(len(line), start, end)
        extras, more = _trace_extra_hits(
            line, patterns[word_index], ordinal, low, high)
        if not extras:
            continue
        columns = "、".join(
            f"#{extra_ordinal}@列{extra_start + 1}"
            for extra_ordinal, extra_start, _extra_end in extras)
        next_extra = next(
            (item for item in extras if item[0] > ordinal),
            extras[0],
        )
        next_ordinal, next_start, next_end = next_extra
        quote_low, quote_high = _trace_match_window(
            len(line), next_start, next_end)
        tail = " 等" if more else ""
        hints.append(
            f"      ! {_trace_word_label(words[word_index], word_index + 1)} "
            f"同词另有命中（未另计行数）：{columns}{tail}；"
            f"加 --occurrence {next_ordinal} 看该窗，或 "
            f"python3 tools/q.py quote {rel}:{line_no} "
            f"--chars {quote_low + 1}-{quote_high}"
        )
    return hints


def _trace_render_line(mark: str, line_no: int, line: str,
                      matches: list[tuple[int, int, int]], words: list[str],
                      *, rel: str = "", patterns: list[re.Pattern[str]] | None = None,
                      occurrence: int = 1) -> list[str]:
    if not matches:
        if len(line) <= TRACE_WINDOW:
            return [f"    {line_no} | {line}"]
        return [f"    {line_no}:1-{TRACE_WINDOW}(截断,长行{len(line)}字符) | "
                f"{line[:TRACE_WINDOW]}"]
    selected = matches
    missing: dict[int, tuple[int, int]] = {}
    if occurrence > 1 and patterns is not None:
        selected, missing = _trace_select_occurrences(
            line, patterns, matches, occurrence)
    missing_words = set(missing)
    ordinals = {
        word_index: 1 if word_index in missing_words else occurrence
        for word_index, _start, _end in selected
    }
    if len(line) <= TRACE_WINDOW:
        tags = ",".join(
            _trace_tag(match, words, ordinal=ordinals[match[0]])
            for match in selected)
        out = [f"    {mark} {line_no} [{tags}] | {line}"]
        if patterns is not None:
            out.extend(_trace_extra_hints(
                rel, line_no, line, words, patterns, selected, occurrence, missing))
        return out
    windows = _trace_windows(len(line), selected)
    out = [f"    {mark} {line_no} [长行{len(line)}字符,{len(windows)}窗]"]
    for low, high in windows:
        inside = [match for match in selected if low <= match[1] < high]
        tags = ",".join(
            _trace_tag(match, words, high, ordinal=ordinals[match[0]])
            for match in inside)
        state = "全文" if low == 0 and high == len(line) else "截断"
        out.append(f"        {line_no}:{low + 1}-{high}({state}) [{tags}] | {line[low:high]}")
    if patterns is not None:
        out.extend(_trace_extra_hints(
            rel, line_no, line, words, patterns, selected, occurrence, missing))
    return out


def _trace_side(paths: list[Path], words: list[str], patterns: list[re.Pattern[str]],
               ctx: int, limit: int, occurrence: int = 1) -> tuple[list[int], list[int], list[str],
                                                                   list[tuple[str, str]]]:
    """逐文件扫描：只保留当前文件被抽中的命中行，避免把全仓命中或上下文装进内存。"""
    totals = [0] * len(words)
    visible = [0] * len(words)
    sampled = [0] * len(words)
    out: list[str] = []
    unreadable: list[tuple[str, str]] = []
    for path in paths:
        rel = _rel(path)
        try:
            lines = _read(path).splitlines()
        except OSError as exc:
            unreadable.append((rel, _error_detail(exc)))
            continue
        file_hits: dict[int, list[tuple[int, int, int]]] = {}
        for line_no, line in enumerate(lines, 1):
            matches = _trace_matches(line, patterns)
            if not matches:
                continue
            selected = False
            for word_index, _start, _end in matches:
                totals[word_index] += 1
                if sampled[word_index] < limit:
                    sampled[word_index] += 1
                    selected = True
            if selected:
                file_hits[line_no] = matches
        if not file_hits:
            continue
        out.append(f"  {rel}")
        ranges = _trace_context_ranges(file_hits, ctx, len(lines))
        shown_until = 0
        for start, end in ranges:
            if shown_until and start > shown_until + 1:
                gap = (str(shown_until + 1) if start == shown_until + 2
                       else f"{shown_until + 1}-{start - 1}")
                out.append(f"    … {gap}行未显示 …")
            for line_no in range(start, end + 1):
                line = lines[line_no - 1]
                matches = file_hits.get(line_no)
                mark = ">"
                if matches is None:
                    matches = _trace_matches(line, patterns)
                    mark = "~"
                for word_index, _start, _end in matches:
                    visible[word_index] += 1
                out.extend(_trace_render_line(
                    mark, line_no, line, matches, words,
                    rel=rel, patterns=patterns,
                    occurrence=occurrence if mark == ">" else 1,
                ))
            shown_until = end
    return totals, visible, out, unreadable


def cmd_trace(args) -> int:
    requested_sides = [flag for flag, name in (("--old", "old"), ("--new", "new"))
                       if getattr(args, name, False)]
    if requested_sides:
        flags = "、".join(requested_sides)
        sys.exit(f"trace 默认同时搜索 old/ 和 new/，不支持用 {flags} 限定单侧；"
                 f"请去掉 {flags} 后直接运行 q.py trace 词1 词2 --limit N"
                 "（结果会分别给出 old/、new/ 的计数和原文）。")
    words = list(args.words)
    if not words or any(not word for word in words):
        sys.exit("trace 至少要给一个非空字面量")
    ctx = int(args.ctx)
    limit = int(args.limit)
    occurrence = int(getattr(args, "occurrence", 1))
    if ctx < 0:
        sys.exit("--ctx 不能小于 0")
    if limit < 0:
        sys.exit("--limit 不能小于 0")
    if occurrence < 1 or occurrence > TRACE_OCCURRENCE_MAX:
        sys.exit(f"--occurrence 必须在 1~{TRACE_OCCURRENCE_MAX} 之间")
    side_exists = {"old": (ROOT / "old").is_dir(), "new": (ROOT / "new").is_dir()}
    if not any(side_exists.values()):
        sys.exit("当前目录下没有 old/ 或 new/，请在判读工作目录里运行")
    paths = {side: _files(side) for side in ("old", "new")}
    side_names = {
        side: ({path.relative_to(ROOT / side).as_posix() for path in paths[side]}
               if side_exists[side] else set())
        for side in ("old", "new")
    }
    pairs, unmatched, gaps, metadata_error = _pair_inventory(side_names["old"], side_names["new"])
    file_filter = getattr(args, "file", None)
    if file_filter:
        paths = {side: [path for path in files if file_filter in _rel(path)]
                 for side, files in paths.items()}
    patterns = _trace_patterns(words)
    totals: dict[str, list[int]] = {}
    visible: dict[str, list[int]] = {}
    evidence: dict[str, list[str]] = {}
    unreadable: dict[str, list[tuple[str, str]]] = {}
    for side in ("old", "new"):
        if side_exists[side]:
            totals[side], visible[side], evidence[side], unreadable[side] = _trace_side(
                paths[side], words, patterns, ctx, limit, occurrence)
        else:
            totals[side] = [0] * len(words)
            visible[side] = [0] * len(words)
            evidence[side] = []
            unreadable[side] = []
    missing_by_side = {
        side: sum(gap["state"] in (side, "both") for gap in gaps)
        for side in ("old", "new")
    }
    scan = " ".join(f"{side}/{len(paths[side])}文件" if side_exists[side] else f"{side}/缺"
                    for side in ("old", "new"))
    only_unpaired = bool(unmatched) and not pairs
    unpaired_sides = {
        side for side, names in side_names.items()
        if only_unpaired and names and all(f"{side}/{name}" in unmatched for name in names)
    }
    notes = {}
    empty_sides = {}
    for side, missing in missing_by_side.items():
        bad = len(unreadable[side])
        notes[side] = "，".join(filter(None, (
            f"{missing}文件缺证" if missing else "",
            f"{bad}文件不可读" if bad else "",
        )))
        if notes[side] and len(paths[side]) == bad:
            empty_sides[side] = "/".join(filter(None, (
                f"缺证{missing}" if missing else "", f"不可读{bad}" if bad else "",
            )))

    all_unreadable = [item for side in ("old", "new") for item in unreadable[side]]
    scope_lines = _coverage_lines(gaps, metadata_error, all_unreadable)
    if file_filter:
        scope_lines.insert(0, f"仅查路径含 {file_filter!r} 的文件，改名后可能只命中一侧。"
                           "去掉 --file 核对其他路径。")
    if unmatched:
        if only_unpaired:
            scope_lines.append(
                f"范围提示：unpaired.txt 列出 {len(unmatched)} 个未配对文件，当前未确认任何配对；"
                "左右计数仅供定位，不能据此判定相同或单侧增删。")
        else:
            scope_lines.append(
                f"范围提示：unpaired.txt 列出 {len(unmatched)} 个未配对文件；"
                "这些文件不计入配对比较，其余材料照常列出。")

    shown_label = "列=首处" if occurrence == 1 else f"列=第{occurrence}处"
    out = [
        f"trace {len(words)}词 | {scan} | 忽略大小写 | 抽样≤{limit}/词/侧 ±{ctx}行 | "
        "仅官网old/new(不含采集manifest/derived)",
        f"汇总 显示/总行数(每行每词1次,{shown_label}) | 0命中不代表变化 | 隐藏用--limit 翻页用--page",
    ]
    out.extend(scope_lines)
    for word_index, word in enumerate(words):
        parts = [f"{word_index + 1}. {_trace_word_label(word, word_index + 1)}"]
        for side in ("old", "new"):
            if not side_exists[side]:
                parts.append(f"{side} 缺")
                continue
            total = totals[side][word_index]
            shown = visible[side][word_index]
            if side in empty_sides:
                parts.append(f"{side} {empty_sides[side]}")
                continue
            item = f"{side} {shown}/{total}"
            if notes[side]:
                prefix = "另有" if missing_by_side[side] else ""
                item = f"{side} 可读{shown}/{total}（{prefix}{notes[side]}）"
            if side in unpaired_sides:
                item += "（未配对）"
            if total > shown:
                item += f" 隐{total - shown}(--limit≥{total})"
            parts.append(item)
        out.append(" | ".join(parts))
    legend = (
        "证据 >抽样 ~相邻 | 文件头=路径，行号即路径:行；窗口 行:a-b "
        "用 q.py quote 路径:行 --chars a-b(去--chars取全文)；截断/超窗标明"
    )
    if occurrence > 1:
        legend += f"；当前显示每词第 {occurrence} 个匹配，行计数不变"
    out.append(legend)
    for side in ("old", "new"):
        if not side_exists[side]:
            out.append(f"[{side}/] 缺")
            continue
        if not evidence[side]:
            if any(totals[side]):
                status = "命中均隐藏(调大--limit)"
            elif side in empty_sides:
                status = notes[side]
            elif notes[side]:
                status = f"可读文件0命中（另有{notes[side]}，非全量）"
            else:
                status = "0命中"
            out.append(f"[{side}/] {status}")
            continue
        out.append(f"[{side}/]")
        out.extend(evidence[side])
        if notes[side]:
            out.append(f"  （本侧另有{notes[side]}；以上仅为可读证据）")
        elif side in unpaired_sides:
            out.append("  （本侧文件均未配对，仅作定位）")
    return _emit("\n".join(out), page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- diffgrep
#
# 2026-12-10 实测：模型想问「这个开关 / 文案出现在哪几处改动里」，工具只有 find
# （搜 old/ 与 new/ 全文）——上下文行会把同一处改动重复命中好几遍，还得自己从文件名和
# 行号反推是哪个 H#。diffgrep 直接在 full.diff 的 +/- 行里搜，命中就带 H# 和 +/- 标记。


def _change_rows(hunks: list[dict]):
    """逐行走全部 hunk 的改动行，产出（H# 编号, hunk, 行号, 标记, 行内容）。"""
    for number, hunk in enumerate(hunks, 1):
        old_no, new_no = hunk["old_start"], hunk["start"]
        for raw in hunk["body"]:
            if raw.startswith("\\"):
                continue
            tag = raw[:1]
            if tag == "+":
                yield number, hunk, new_no, "+", raw[1:]
                new_no += 1
            elif tag == "-":
                yield number, hunk, old_no, "-", raw[1:]
                old_no += 1
            else:
                old_no += 1
                new_no += 1


def _diffgrep_text(needle: str, hunks: list[dict], *, count: bool, top: int) -> str:
    """只在 full.diff 的改动行里搜（不搜上下文行）。

    关键字按**字面量**匹配、不区分大小写：搜索命令不能因为关键字里有 `*` `(`
    这类字符就崩掉（find 踩过这个坑），所以这里根本不做正则。
    """
    lowered = needle.lower()
    hits: list[tuple] = []
    per_hunk: dict[int, int] = {}
    total = 0
    for number, hunk, line_no, tag, text in _change_rows(hunks):
        column = text.lower().find(lowered)
        if column < 0:
            continue
        total += 1
        if count:
            per_hunk[number] = per_hunk.get(number, 0) + 1
        # 正常 top 只保留要展示的行；负值仍按原先的 Python 切片语义。
        elif top < 0 or total <= top:
            hits.append((number, hunk, line_no, tag, text, column))
    if count:
        # 只给计数：先看「命中集中在哪个 H#」，再 get 那一处，比逐条翻片段省。
        out = [f"{needle}：{total} 行命中（只在 full.diff 的 +/- 行里搜）"]
        ranked = sorted(per_hunk, key=lambda number: -per_hunk[number])
        for number in ranked[:top]:
            shown = hunks[number - 1].get("display") or "?"
            out.append(f"  H{number} {shown} {per_hunk[number]} 行")
        if len(ranked) > top:
            out.append(f"…… 还有 {len(ranked) - top} 个 H# 没列（--top 调大）")
        if not total:
            out.append("没有命中")
        return "\n".join(out)
    out = [f"{needle}：{total} 行命中（只在 full.diff 的 +/- 行里搜）"]
    for number, hunk, line_no, tag, text, column in hits[:top]:
        path = hunk["file"] if tag == "+" else hunk.get("old_file") or hunk["file"]
        locator = f"{path}:{line_no}"
        head = f"H{number} {locator} {tag}"
        if len(text) > 300:
            head += f"（命中在第 {column + 1} 列，本行 {len(text)} 字符）"
        out.append("")
        out.append(head)
        out.append(f"  {tag} {_window(text, column, locator=locator)}")
    if total > top:
        out.append("")
        out.append(f"共 {total} 行命中，已显示前 {top} 行，用 --top 看全部")
    return "\n".join(out)


def cmd_diffgrep(args) -> int:
    keyword = getattr(args, "keyword", None)
    terms = ([keyword] if keyword is not None else []) + list(
        getattr(args, "more_keywords", ()))
    if not terms:
        sys.exit("diffgrep 至少给一个关键词；--count 也只统计关键词，"
                 "例如 q.py diffgrep 关键词 --count")
    hunks = _all_hunks()
    top = getattr(args, "top", 20)
    groups = (_diffgrep_text(term, hunks, count=args.count, top=top) for term in terms)
    return _emit("\n\n".join(groups), page=args.page, hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- ctx


def _resolve_path(file_arg: str) -> Path:
    path = Path(file_arg)
    if not path.is_absolute():
        path = ROOT / path
    if not path.is_file():
        sys.exit(f"找不到文件：{file_arg}")
    return path


def _parse_ranges(spec: str) -> list[tuple[int, int]]:
    ranges = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", part)
        if not match:
            sys.exit(f"区间格式不对：{part}（示例：--lines 100-140,200-230）")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if start < 1 or end < start:
            sys.exit(f"区间不合法：{part}")
        ranges.append((start, end))
    if not ranges:
        sys.exit("--lines 不能为空，示例：--lines 100-140,200-230")
    return ranges


def _plain_lines(lines: list[str], start: int, end: int,
                center: int | None) -> list[str]:
    """整行输出，不裁。超长行由 _emit 负责分页，内容一个字都不丢。"""
    out: list[str] = []
    for index in range(start - 1, min(end, len(lines))):
        mark = ">" if center is not None and index == center - 1 else " "
        out.append(f" {mark} {index + 1:>6}| {lines[index]}")
    return out


def _context_blocks(hunks: list[dict], new_size: int, old_size: int) -> list[tuple[range, range]]:
    """用统一 diff 的连续编辑块对齐，不重跑 diff，也不逐行重复扫描。"""
    blocks = []
    new_no = old_no = 1
    for hunk in hunks:
        # diff 中零行区间的起点是缺口之前的行号（如 -0,0 表示第一行前）。
        new_start = hunk["start"] + (hunk["new_count"] == 0)
        old_start = hunk["old_start"] + (hunk["old_count"] == 0)
        if new_start > new_no or old_start > old_no:
            blocks.append((range(new_no, new_start), range(old_no, old_start)))
        new_no, old_no = new_start, old_start
        # 空白分隔、注释和“no newline”标记不消耗行号。
        tags = (row[:1] for row in hunk["body"] if row[:1] in (" ", "+", "-"))
        for context, group in groupby(tags, key=lambda tag: tag == " "):
            old_count = new_count = 0
            for tag in group:
                new_count += context or tag == "+"
                old_count += context or tag == "-"
            blocks.append((range(new_no, new_no + new_count),
                           range(old_no, old_no + old_count)))
            new_no += new_count
            old_no += old_count
    blocks.append((range(new_no, new_size + 1), range(old_no, old_size + 1)))
    return blocks


def _context_rows(blocks: list[tuple[range, range]], start: int, end: int, *,
                  on_new: bool, size: int):
    """替换块两侧各显示一次；较长侧的余行在短侧区间触及块尾时一并显示。"""
    for new, old in blocks:
        side, other = (new, old) if on_new else (old, new)
        for index in range(max(0, start - side.start), min(len(side), end - side.start + 1)):
            yield (new[index] if index < len(new) else None,
                   old[index] if index < len(old) else None)
        # 纯增删没有本侧行，锚到缺口后的真实行；文件末尾的缺口锚到最后一行。
        tail = min(max(1, size), max(side.start, side.stop - 1))
        if len(other) > len(side) and start <= tail <= end:
            for number in other[len(side):]:
                yield (None, number) if on_new else (number, None)


def _context_pair(rel: str) -> tuple[str, str, list[dict]] | None:
    """对齐只用工作区已确认的配对，包括改名文件；不能用同名覆盖未配对标记。"""
    pairs, _, _, _ = _workspace_pairs()
    for new, old in pairs.items():
        before, after = "old/" + old, "new/" + new
        if rel not in (before, after):
            continue
        parsed = _parse_diff() if (ROOT / "full.diff").is_file() else []
        hunks = next((file["hunks"] for file in parsed
                      if file["file"] == after and file["old_file"] == before), [])
        return before, after, hunks
    return None


def _both_lines(new_lines: list[str], old_lines: list[str],
                pairs) -> list[str]:
    """两侧并列整行输出，不裁；没有对应行时留空行号。"""
    out: list[str] = []
    for new_no, old_no in pairs:
        new = new_lines[new_no - 1] if new_no and new_no <= len(new_lines) else None
        old = old_lines[old_no - 1] if old_no and old_no <= len(old_lines) else None
        if new is None and old is None:
            continue
        mark = " " if new == old else "*"
        out.append(f"{mark}{new_no or '':>6} N| {new if new is not None else '（无此行）'}")
        out.append(f"{mark}{old_no or '':>6} O| {old if old is not None else '（无此行）'}")
    return out


def cmd_ctx(args) -> int:
    path = _resolve_path(args.file)
    lines = _read(path).splitlines()
    center = None
    if args.lines:
        ranges = _parse_ranges(args.lines)
    elif args.line is not None:
        span = args.span_flag if args.span_flag is not None else args.span
        center = args.line
        ranges = [(max(1, args.line - span), args.line + span)]
    else:
        sys.exit("ctx 需要行号，或用 --lines 100-140,200-230 指定区间")
    rel = _rel(path)
    pair = _context_pair(rel) if args.both else None
    out: list[str] = []
    if pair:
        before, after, hunks = pair
        old_lines = lines if rel == before else _read(ROOT / before).splitlines()
        new_lines = lines if rel == after else _read(ROOT / after).splitlines()
        blocks = _context_blocks(hunks, len(new_lines), len(old_lines))
        out.append(f"（* 表示该行两侧不同；N={after}，O={before}，"
                   "按 full.diff 对齐，连续替换按块内顺序并列）")
    elif args.both:
        out.append("（没有可靠配对的另一侧文件，只显示当前一侧）")
    for start, end in ranges:
        out.append(f"\n=== {rel} {start}-{end} ===")
        if not pair:
            out.extend(_plain_lines(lines, start, end, center))
            continue
        pairs = _context_rows(blocks, start, end, on_new=rel == after, size=len(lines))
        out.extend(_both_lines(new_lines, old_lines, pairs))
    return _emit("\n".join(out), page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- usages
#
# 2026-12-10 实测（20 个真实现场、5 个代理）：这是「查标识符定义点 / 调用点」的主力
# 命令，但一调用就崩——AttributeError: 'tuple' object has no attribute 'format'。
# 根因是定义形态表被写了两份：旧的字符串表 + 新增的 (正则, 标签) 表，模块级后定义
# 的那份覆盖了前者，旧函数拿元组当字符串调 .format。现在只留 (正则, 标签) 一套。
# 另一处实测缺口：i18n 的 key（dshKeyRevokeModalDescription 这类）几乎都以字符串
# 字面量出现，旧逻辑只认变量名，等于永远搜不到定义——字符串 key 也必须算定义。


def _usage_point(line: str, ident: str, first_column: int) -> tuple[str | None, int]:
    """按行分组，同时返回分类的依据列：同一长行可能先调用，后出现同名键定义。"""
    for match in QUOTED.finditer(line):
        if match.group(0)[1:-1] == ident and line[match.end():].lstrip().startswith(":"):
            return "字符串 key", match.start() + 1
    # 不写成字符串的对象 key：`dshKeyX: {...}` 或配置里的 `wechatH5Enabled: true`，
    # 它们就是「这个标识符被声明的地方」，跟函数定义同属定义点。
    if re.match(rf'^\s*(?:{re.escape(ident)}|["\']{re.escape(ident)}["\'])\s*:\s*\S',
                line):
        return "对象 key", first_column
    found = _definition_name(line)
    if found and found[0] == ident:
        return found[1], first_column
    return None, first_column


def _usage_preview(loc: str, line: str, center: int, kind: str | None,
                   pattern: re.Pattern[str], size: int) -> str:
    width = max(80, (size + 1) // 2)
    text = _window(line, center, width=width, locator=loc)
    suffix = f"（{kind}）" if kind else ""
    first = f"{loc}: {text.strip()}{suffix}"
    if len(line) <= 2 * width:
        return first
    result = [first]
    offset = size // 2
    extra = 0
    for match in pattern.finditer(line):
        if match.start() + offset == center:
            continue
        extra += 1
        if extra <= TRACE_EXTRA_PREVIEW:
            window = _window(line, match.start() + offset, width=width, locator=loc)
            result.append(f"      同行第 {match.start() + 1} 列：{window.strip()}")
    if extra > TRACE_EXTRA_PREVIEW:
        result.append(f"      另有 {extra - TRACE_EXTRA_PREVIEW} 处，完整行用 quote {loc}")
    return "\n".join(result)


def cmd_usages(args) -> int:
    """标识符在 new/（--old 时也搜 old/）的定义点与调用点，分两组输出。"""
    raw_idents = getattr(args, "idents", ())
    chunks = [raw_idents] if isinstance(raw_idents, str) else list(raw_idents or ())
    idents = [item.strip() for chunk in chunks for item in str(chunk).split(",")
              if item.strip()]
    if not idents:
        sys.exit("请至少给一个标识符：usages A,B,C")
    sides = ("old", "new") if getattr(args, "old", False) else ("new",)
    paths = {side: _files(side) for side in ("old", "new")}
    unreadable: dict[str, str] = {}
    limit = getattr(args, "limit", 30)
    out: list[str] = []
    for ident in idents:
        out.append(f"=== {ident} ===")
        pattern = re.compile(rf"(?<![\w$]){re.escape(ident)}(?![\w$])")
        # 引号不属于 [\w$]，所以上面的边界也能命中带引号的完整 key，无需再扫一遍。
        for side in sides:
            definitions: list[tuple[Path, int, str, int, str]] = []
            uses: list[tuple[Path, int, str, int]] = []
            occurrences = 0
            for path in paths[side]:
                rel = _rel(path)
                if rel in unreadable:
                    continue
                try:
                    lines = _read(path).splitlines()
                except OSError as exc:
                    unreadable[rel] = _error_detail(exc)
                    continue
                for index, line in enumerate(lines, 1):
                    if ident not in line:
                        continue
                    matches = pattern.finditer(line)
                    match = next(matches, None)
                    if not match:
                        continue
                    occurrences += 1 + sum(1 for _ in matches)
                    kind, column = _usage_point(line, ident, match.start())
                    center = column + len(ident) // 2
                    if kind:
                        definitions.append((path, index, line, center, kind))
                    else:
                        uses.append((path, index, line, center))
            string_keys = sum(1 for row in definitions if row[4] == "字符串 key")
            note = f"（其中字符串 key {string_keys} 处）" if string_keys else ""
            out.append(f"[{side}] 定义 {len(definitions)} 处{note}，调用/引用 {len(uses)} 处"
                       f"（按行归类，命中 {len(definitions) + len(uses)} 行，标识符共出现 {occurrences} 次）")
            if not definitions and not uses:
                if side == "old":
                    out[-1] += "（仅限现有旧侧材料，不能判断新增）"
                continue

            out.append("  定义点：")
            for path, index, line, center, kind in definitions[:limit]:
                out.append("    定义 " + _usage_preview(
                    f"{_rel(path)}:{index}", line, center, kind, pattern, len(ident)))
            if len(definitions) > limit:
                out.append(f"    …… 定义还有 {len(definitions) - limit} 处未列出")
            out.append("  调用点：")
            for path, index, line, center in uses[:limit]:
                out.append("    引用 " + _usage_preview(
                    f"{_rel(path)}:{index}", line, center, None, pattern, len(ident)))
            if len(uses) > limit:
                out.append(f"    …… 引用还有 {len(uses) - limit} 处未列出")
    scope = _scan_scope_lines(sides, paths, list(unreadable.items()))
    return _emit("\n".join(scope + out), page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- quote

# 所有「file:line / file:a-b」类 locator 共用这一份：允许连字符两侧留空白
# （实测有代理写成 file:1 - 2），列表版另有 _LOCATOR_LIST_RE。
_LOCATOR_RE = re.compile(r"^(?P<path>.+?):(?P<start>\d+)(?:\s*-\s*(?P<end>\d+))?$")


def _char_span(spec: str) -> tuple[int, int]:
    text = str(spec).strip()
    match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", text)
    if not match:
        detail = ""
        if re.fullmatch(r"\d+", text):
            detail = "；只取一个字符请写 a-a（如 80-80）"
        elif "," in text or ":" in text:
            detail = "；请用连字符 a-b，不要用逗号或冒号"
        sys.exit(f"--chars 格式应为 a-b（字符序号从 1 开始）{detail}，"
                 "例如 --chars 45000-45600")
    a, b = int(match.group(1)), int(match.group(2))
    if a < 1 or b < a:
        sys.exit(f"--chars 区间不合法：{spec}")
    return a, b


def _clip_line(line: str, spec: str | None) -> str:
    """按 --chars a-b 取字符窗口。不指定就原样返回——默认绝不裁剪。"""
    if not spec:
        return line
    a, b = _char_span(spec)
    total = len(line)
    if a > total:
        return f"…[本行只有 {total} 字符，第 {a} 列不存在]…"
    stop = min(b, total)
    return f"…[本行 {total} 字符，按 --chars 只显示第 {a}-{stop}]…{line[a - 1:stop]}"


def _quote_batch(locators: list[str], chars: str | None, as_json: bool) -> list:
    cache: dict[Path, list[str]] = {}
    result = []
    for locator in locators:
        match = _LOCATOR_RE.fullmatch(locator.strip())
        if not match:
            sys.exit("locator 格式应为 file:line 或 file:a-b，例如 new/a.js:1234-1240")
        path = _resolve_path(match["path"])
        if path not in cache:
            cache[path] = _read(path).splitlines()
        lines = cache[path]
        start = int(match["start"])
        end = min(int(match["end"] or start), len(lines))
        if start < 1 or start > end:
            sys.exit(f"行号超出范围或顺序有误：{locator}（文件共 {len(lines)} 行）")
        rel = _rel(path)
        rows = lines[start - 1:end]
        if not as_json:
            result.extend(f"{rel}:{i}: {_clip_line(line, chars)}"
                          for i, line in enumerate(rows, start))
            continue
        entry = {"file": rel, "start": start, "end": end}
        if chars:
            a, b = _char_span(chars)
            entry["chars"] = {"start": a, "end": b, "line_lengths": [len(row) for row in rows]}
            rows = [row[a - 1:b] for row in rows]
        entry["text"] = "\n".join(rows)
        result.append(entry)
    return result


def cmd_quote(args) -> int:
    """按 file:line 或 file:a-b 打印精确原文；可选用 --expect 校验引文。

    默认**逐字、不裁剪**——evidence 要拿它当逐字依据，裁了就可能是假证据。
    给 --expect 时，调用 check_quote 做逐字核对：命中返回实际行号/偏移，失败
    返回最近行，避免模型为了确认 locator 去读 q.py 源码、反复试 range/quote。
    """
    expect = getattr(args, "expect", None)
    locators = [args.locator, *getattr(args, "extra_locators", [])]
    if expect is not None and len(locators) != 1:
        sys.exit("--expect 只能校验一个 locator")
    if getattr(args, "max_lines", None) is not None and (getattr(args, "json", False) or expect is not None):
        sys.exit("--max-lines 不能和 quote 的 --json / --expect 一起用")
    if expect is not None:
        result = check_quote(expect, args.locator, root=ROOT)
        if getattr(args, "json", False):
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif result["ok"]:
            offset = int(result.get("offset") or 0)
            suffix = f"（偏移 {offset:+d} 行）" if offset else ""
            print(f"quote 校验通过：{result['locator']} → 第 {result['line']} 行{suffix}")
        else:
            print(f"quote 校验失败：{result['detail']}")
        return 0 if result["ok"] else 1
    rendered = _quote_batch(locators, getattr(args, "chars", None), args.json)
    if args.json:
        print(json.dumps(rendered[0] if len(locators) == 1 else rendered, ensure_ascii=False, indent=2))
        return 0
    return _emit("\n".join(rendered), page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- linediff
#

_LEX_TOKEN_RE = re.compile(
    r"\s+"
    r'|"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'"
    r"|\x60(?:\\.|[^\x60\\])*\x60"
    r"|0[xX][0-9A-Fa-f]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?"
    r"|[A-Za-z_$][A-Za-z0-9_$]*"
    r"|.",
    re.S,
)
_LEX_WORD_LITERALS = frozenset(
    "await break case catch class const continue debugger default delete do else export extends "
    "false finally for from function if import in instanceof let new null of return static super "
    "switch this throw true try typeof undefined var void while with yield".split())


def _lex_tokens(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    for match in _LEX_TOKEN_RE.finditer(text):
        raw = match.group(0)
        if raw.isspace():
            continue
        if raw[0] in ('"', "'", "\x60"):
            kind = "string"
        elif raw[0].isdigit():
            kind = "number"
        elif raw[0].isalpha() or raw[0] in "_$":
            kind = "name"
        else:
            kind = "punct"
        tokens.append((kind, raw))
    return tokens


def _short_text(value: str, limit: int = 160) -> str:
    return json.dumps(value if len(value) <= limit else value[:limit] + "…",
                      ensure_ascii=False)


def _char_compare_lines(old: str, new: str) -> list[str]:
    if old == new:
        return ["逐字：完全相同（含空白）"]
    limit = min(len(old), len(new))
    prefix = 0
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    lines = [f"逐字：旧 {len(old)} 字符 / 新 {len(new)} 字符；共同前缀 {prefix}，共同后缀 {suffix}"]
    if old.strip() == new.strip():
        lines.append("逐字：去掉首尾空白后相同（仅首尾空白差异）")
    old_mid = old[prefix:len(old) - suffix]
    new_mid = new[prefix:len(new) - suffix]
    lines.append(f"  旧差异段（第 {prefix + 1} 字符起）：{_short_text(old_mid)}")
    lines.append(f"  新差异段（第 {prefix + 1} 字符起）：{_short_text(new_mid)}")
    return lines


def _token_compare_lines(old: str, new: str, *, full: bool = False) -> list[str]:
    left, right = _lex_tokens(old), _lex_tokens(new)
    lines = [f"词法：旧 {len(left)} token / 新 {len(right)} token"]
    if left == right:
        lines.append("词法：忽略空白后 token 完全相同（仅限 token 序列）")
        return lines
    if len(left) != len(right):
        lines.append("token 数不同，不能按同位置逐位对照；请用 quote / range 读原文确认增删。")
        return lines
    same = 0
    ident: list[tuple[int, str, str]] = []
    other: list[tuple[int, tuple[str, str], tuple[str, str]]] = []
    for index, (one, two) in enumerate(zip(left, right)):
        if one[1] == two[1]:
            same += 1
        elif (one[0] == two[0] == "name" and one[1] not in _LEX_WORD_LITERALS
              and two[1] not in _LEX_WORD_LITERALS):
            ident.append((index, one[1], two[1]))
        else:
            other.append((index, one, two))
    lines.append(f"逐位相同 {same} / 不同 {len(ident) + len(other)}："
                 f"标识符 token 差异 {len(ident)}、非标识符差异 {len(other)}")
    if other:
        lines.append("非标识符 token 差异（不能按标识符差异解释）；先看这里：")
        for index, one, two in (other if full else other[:20]):
            lines.append(f"  token#{index} {one[0]} {_short_text(one[1], 80)} → {_short_text(two[1], 80)}")
        if len(other) > 20 and not full:
            lines.append(f"  …… 非标识符差异共 {len(other)} 处（--full 全列）")
    else:
        lines.append("未发现非标识符 token 差异（仅限本行词法层）；不等于没有实际影响，"
                     "也不覆盖同块其他行 / 其他 hunk。")
    if ident:
        pairs: dict[tuple[str, str], int] = {}
        for _index, one, two in ident:
            pairs[(one, two)] = pairs.get((one, two), 0) + 1
        ordered = sorted(pairs.items(), key=lambda item: (-item[1], item[0]))
        shown = ordered if full else ordered[:20]
        lines.append("标识符 token 差异（未验证作用域/属性，不构成改名结论）："
                     + "、".join(f"{one}→{two}×{count}" for (one, two), count in shown))
        by_left: dict[str, set[str]] = {}
        by_right: dict[str, set[str]] = {}
        for one, two in zip(left, right):
            if one[0] == two[0] == "name":
                by_left.setdefault(one[1], set()).add(two[1])
                by_right.setdefault(two[1], set()).add(one[1])
        consistent = (all(len(v) == 1 for v in by_left.values())
                      and all(len(v) == 1 for v in by_right.values()))
        if not other:
            if consistent:
                lines.append("逐位一一对应：是；所有不同都是标识符 token，可能是压缩变量名变动，需结合原文确认。")
            else:
                lines.append("逐位一一对应：否（同一标识符映射不唯一），不能当一致改名。")
    return lines


def _locator_span(spec: str) -> tuple[str, list[str], int, int]:
    match = _LOCATOR_RE.match(spec.strip())
    if not match:
        sys.exit("locator 格式应为 file:line 或 file:a-b，例如 old/a.js:123 或 new/a.js:123")
    path = _resolve_path(match.group("path"))
    lines = _read(path).splitlines()
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    if end < start:
        sys.exit(f"行号区间不合法：{spec}")
    if start < 1 or start > len(lines):
        sys.exit(f"行号超出范围：{spec}（文件共 {len(lines)} 行）")
    return _rel(path), lines[start - 1:min(end, len(lines))], start, min(end, len(lines))


_GROUPS_PREVIEW_CHARS = 240


def _groups_path(hunk: dict, side: str) -> str:
    key = "old_file" if side == "old" else "file"
    value = (hunk.get(key) or "").strip()
    if not value or value == "/dev/null":
        return ""
    return value


def _groups_range(path: str, first: int | None, last: int | None) -> str:
    if first is None or last is None:
        return "无"
    shown = path or "?"
    return f"{shown}:{first}" if first == last else f"{shown}:{first}-{last}"


def _groups_occurrence(number: int, fragment: list[tuple[str, str, int]]) -> dict:
    old_lines = [line_no for raw, _path, line_no in fragment if raw.startswith("-")]
    new_lines = [line_no for raw, _path, line_no in fragment if raw.startswith("+")]
    old_path = next((path for raw, path, _line_no in fragment
                     if raw.startswith("-") and path), "")
    new_path = next((path for raw, path, _line_no in fragment
                     if raw.startswith("+") and path), "")
    return {
        "number": number,
        "key": tuple(raw for raw, _path, _line_no in fragment),
        "lines": tuple(fragment),
        "old_file": old_path,
        "old_first": min(old_lines) if old_lines else None,
        "old_last": max(old_lines) if old_lines else None,
        "new_file": new_path,
        "new_first": min(new_lines) if new_lines else None,
        "new_last": max(new_lines) if new_lines else None,
    }


def _groups_fragments(number: int, hunk: dict):
    old_file = _groups_path(hunk, "old")
    new_file = _groups_path(hunk, "new")
    old_no = hunk["old_start"]
    new_no = hunk["start"]
    fragment: list[tuple[str, str, int]] = []
    for raw in hunk["body"]:
        if raw.startswith("\\"):
            continue
        tag = raw[:1]
        if tag == "+":
            fragment.append((raw, new_file, new_no))
            new_no += 1
            continue
        if tag == "-":
            fragment.append((raw, old_file, old_no))
            old_no += 1
            continue
        if fragment:
            yield _groups_occurrence(number, fragment)
            fragment = []
        old_no += 1
        new_no += 1
    if fragment:
        yield _groups_occurrence(number, fragment)


def _groups_preview(raw: str, path: str, line_no: int, number: int) -> list[str]:
    text = raw[1:]
    if len(text) <= _GROUPS_PREVIEW_CHARS:
        return [f"    {raw}"]
    preview = text[:_GROUPS_PREVIEW_CHARS]
    if path:
        retrieve = f"python3 tools/q.py quote {_quote_arg(f'{path}:{line_no}')}"
    else:
        retrieve = f"python3 tools/q.py get H{number} --changes-only"
    return [
        f"    {raw[0]}{preview}…",
        f"      （本行共 {len(text)} 字符，仅显示第 1-{_GROUPS_PREVIEW_CHARS}；"
        f"完整原文：{retrieve}）",
    ]


def _groups_occurrence_line(number: int, occurrence: dict) -> str:
    old_range = _groups_range(
        occurrence["old_file"], occurrence["old_first"], occurrence["old_last"])
    new_range = _groups_range(
        occurrence["new_file"], occurrence["new_first"], occurrence["new_last"])
    if occurrence["old_first"] is None:
        old_range = "无（纯新增）"
    if occurrence["new_first"] is None:
        new_range = "无（纯删除）"
    return f"    H{number} · 旧 {old_range} | 新 {new_range}"


def _selected_hunks(args):
    hunks = _all_hunks()
    spec = getattr(args, "hunks", None)
    if spec:
        numbers = list(dict.fromkeys(_parse_hunk_spec(spec)))
        bad = [number for number in numbers if number < 1 or number > len(hunks)]
        if bad:
            sys.exit(f"编号超出范围：H{bad[0]}（full.diff 共 {len(hunks)} 处变化）")
    else:
        numbers = list(range(1, len(hunks) + 1))
    needle = getattr(args, "file", None)
    for number in numbers:
        hunk = hunks[number - 1]
        if needle is not None:
            old_file = _groups_path(hunk, "old")
            new_file = _groups_path(hunk, "new")
            if needle not in old_file and needle not in new_file:
                continue
        yield number, hunk


def cmd_groups(args) -> int:
    spec, needle = args.hunks, args.file
    grouped: dict[tuple[str, ...], list[dict]] = {}
    total = 0
    for number, hunk in _selected_hunks(args):
        for occurrence in _groups_fragments(number, hunk):
            total += 1
            grouped.setdefault(occurrence["key"], []).append(occurrence)
    lines = [
        f"原始变更片段总数：{total}；组数：{len(grouped)}",
        "归组口径：每个连续 +/- 块算一个片段，按标记和整行文本精确相等归组；上下文行不参与。",
    ]
    filters = []
    if spec:
        filters.append(f"H#={spec}")
    if needle is not None:
        filters.append(f"--file={needle}")
    if filters:
        lines.append("筛选：" + "；".join(filters))
    if not grouped:
        lines.append("没有符合条件的连续 +/- 变更片段。")
    for index, occurrences in enumerate(grouped.values(), 1):
        unique_numbers = list(dict.fromkeys(item["number"] for item in occurrences))
        hunk_text = "、".join(f"H{number}" for number in unique_numbers)
        first = occurrences[0]
        old_lines = [line for line in first["lines"] if line[0].startswith("-")]
        new_lines = [line for line in first["lines"] if line[0].startswith("+")]
        lines.append("")
        lines.append(f"组 {index} · 出现 {len(occurrences)} 次 · 对应 H#：{hunk_text}")
        lines.append("  旧差异文本：")
        if old_lines:
            for raw, path, line_no in old_lines:
                lines.extend(_groups_preview(raw, path, line_no, first["number"]))
        else:
            lines.append("    （无）")
        lines.append("  新差异文本：")
        if new_lines:
            for raw, path, line_no in new_lines:
                lines.extend(_groups_preview(raw, path, line_no, first["number"]))
        else:
            lines.append("    （无）")
        lines.append("  出现位置：")
        for occurrence in occurrences:
            lines.append(_groups_occurrence_line(occurrence["number"], occurrence))
    lines.extend([
        "",
        "说明：只按文本精确归组，不判级、不推断语义；默认逐组列出，包括仅出现 1 次的组。",
        "取全文：长行标注的 python3 tools/q.py quote <file>:<line> 可取整行；"
        "整块用 python3 tools/q.py get H# --changes-only；"
        "输出被 --max-lines 截断时去掉该参数重跑。",
    ])
    return _emit("\n".join(lines), page=getattr(args, "page", 1), hint=_hint(args),
                 max_lines=getattr(args, "max_lines", None))


def _align_key(text: str, names: bool):
    if not names:
        return text
    tokens = _lex_tokens(text)
    for i, (kind, word) in enumerate(tokens):
        if kind != "name" or word in _LEX_WORD_LITERALS or len(word) > 2:
            continue
        if i and tokens[i - 1][1] == ".":
            continue
        if i + 1 < len(tokens) and tokens[i + 1][1] == ":":
            continue
        tokens[i] = ("short", "")
    return tuple(tokens)


def _line_opcodes(old: list, new: list, names: bool):
    # 对齐单位是行。极大且高度重复的片段整体列出，避免二次复杂度拖住查证。
    if len(old) * len(new) > 4_000_000 or sum(len(r[0]) for r in old + new) > 2_000_000:
        return [("whole", 0, len(old), 0, len(new))]
    left = [_align_key(row[0][1:], names) for row in old]
    right = [_align_key(row[0][1:], names) for row in new]
    return difflib.SequenceMatcher(None, left, right, autojunk=False).get_opcodes()


def _align_side(rows: list) -> str:
    if not rows:
        return "无"
    raw, path, first = rows[0]
    span = _groups_range(path, first, rows[-1][2])
    return f"{span} {_short_text(raw[1:], 96)}" + (" …" if len(rows) > 1 else "")


def cmd_align(args) -> int:
    changes, matched = [], []
    labels = {"insert": "插入", "delete": "删除", "replace": "替换",
              "equal": "对齐键相同", "whole": "超大段未细分"}
    totals = dict.fromkeys(labels, 0)
    selected = removed = added = 0
    for number, hunk in _selected_hunks(args):
        selected += 1
        removed += len(hunk["minus"])
        added += len(hunk["plus"])
        for fragment in _groups_fragments(number, hunk):
            old = [row for row in fragment["lines"] if row[0][0] == "-"]
            new = [row for row in fragment["lines"] if row[0][0] == "+"]
            for op, i, j, k, end in _line_opcodes(old, new, args.short_names):
                totals[op] += 1
                target = matched if op == "equal" else changes
                target.append(f"H{number} {labels[op]} -{j-i}/+{end-k} "
                              f"{_align_side(old[i:j])} → {_align_side(new[k:end])}")
    out = [f"范围：{selected} 块，原始 -{removed}/+{added} 行；"
           + "、".join(f"{labels[k]} {v} 段" for k, v in totals.items()),
           "仅在每个连续变更段中按行对齐，先列差异，再列对齐键相同的段。"
           "每侧只预览首行，按 H# 用 get 取完整原文，不代表语义或调用关系相同。"]
    if args.short_names:
        out.append("词形辅助：忽略空白和部分一两字符标识符，保留字符串、数字、点后属性及冒号前的键。"
                   "可能掩盖差异，去掉 --short-names 按原文逐行核实。")
    return _emit("\n".join(out + changes + matched), page=args.page, hint=_hint(args),
                 max_lines=args.max_lines)


def cmd_linediff(args) -> int:
    """同一处的 old/new 行逐字 + 词法对比；只给线索，不判级、不替模型作结论。"""
    specs = list(getattr(args, "locators", []) or [])
    if not specs:
        sys.exit("用法：q.py linediff old/a.js:123 new/a.js:123（也可写 q.py linediff H12）")
    if len(specs) == 1 and re.fullmatch(r"[Hh]\d+(?:-[Hh]?\d+)?(?:\s*,\s*[Hh]?\d+(?:-[Hh]?\d+)?)*", specs[0]):
        hunks = _all_hunks()
        numbers = _parse_hunk_spec(specs[0])
        bad = [number for number in numbers if number < 1 or number > len(hunks)]
        if bad:
            sys.exit(f"编号超出范围：H{bad[0]}（full.diff 共 {len(hunks)} 处变化）")
        targets = [("hunk", number, hunks[number - 1]) for number in numbers]
    else:
        if len(specs) % 2:
            sys.exit("locator 必须成对给：old/...:行 new/...:行（可一次多对）")
        targets = [("pair", index // 2 + 1, (specs[index], specs[index + 1]))
                   for index in range(0, len(specs), 2)]
    out: list[str] = []
    for kind, label, value in targets:
        if kind == "hunk":
            hunk = value
            old_text = "\n".join(hunk["minus"])
            new_text = "\n".join(hunk["plus"])
            out.append(f"\n=== H{label} · {hunk.get('display') or hunk['file']} · "
                       f"旧 {len(hunk['minus'])} 行 → 新 {len(hunk['plus'])} 行 ===")
        else:
            left, right = value
            left_rel, old_lines, left_start, _ = _locator_span(left)
            right_rel, new_lines, right_start, _ = _locator_span(right)
            old_text, new_text = "\n".join(old_lines), "\n".join(new_lines)
            out.append(f"\n=== 第 {label} 对 · {left_rel}:{left_start} ↔ {right_rel}:{right_start} · "
                       f"旧 {len(old_lines)} 行 / 新 {len(new_lines)} 行 ===")
            if len(old_lines) != len(new_lines):
                out.append("行数不同：不能按行对齐，下面是整段词法汇总，请用 quote / range 看原文。")
        out.extend(_char_compare_lines(old_text, new_text))
        out.extend(_token_compare_lines(old_text, new_text, full=getattr(args, "full", False)))
    out.append("\n本结果只比较所给两行的词法 token，仅作定位，不判级、不替代原文；"
               "未验证作用域，也不覆盖同块其他行 / 其他 hunk / 未配对文件。")
    return _emit("\n".join(out), page=getattr(args, "page", 1), hint=_hint(args),
                 max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- get / range
#
# 2026-12-10 用户口径：材料层只给「地图」（index.md 的 H# 编号 + 真实行号 + 形态），
# 正文由模型自己按需取。取的时候不猜、不截断——装不下就分页，一个字都不丢。


def _all_hunks(parsed: list[dict] | None = None) -> list[dict]:
    """按 full.diff 出现顺序编号；解析器已将文件名绑定到每个 hunk。"""
    files = _parse_diff() if parsed is None else parsed
    return [hunk for item in files for hunk in item["hunks"]]


def _parse_hunk_spec(spec: str) -> list[int]:
    numbers: list[int] = []
    for part in str(spec).split(","):
        part = part.strip()
        # index.md 的编号规则里写过「get D3 找 derived.diff 第 3 个」，但 q.py 从来不索引
        # 派生数据：模型照着写只会撞一句「编号格式不对」，然后自己去读几 MB 的 derived.diff。
        # 这里直接把真相说清楚。
        if part[:1] in ("D", "d"):
            sys.exit(f"{part} 是派生数据编号，q.py 不索引派生数据；"
                     f"要看就自己读 derived.diff（它不是官网原文，不要当官网证据引用）")
        # H1-H9 里第二个 H 也要去掉，所以整体替换而不是 lstrip
        part = part.replace("H", "").replace("h", "")
        if not part:
            continue
        span = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if span:
            first, last = int(span.group(1)), int(span.group(2))
            if last < first:
                sys.exit(f"编号区间不合法：{part}")
            numbers.extend(range(first, last + 1))
        elif part.isdigit():
            numbers.append(int(part))
        else:
            sys.exit(f"编号格式不对：{part}（示例：H12 / H1,H5,H12 / H1-H9）")
    if not numbers:
        sys.exit("至少要给一个变化编号，例如 get H12 或 get H1,H5,H12")
    return numbers


def _shape_of(hunk: dict) -> str:
    added, removed = len(hunk["plus"]), len(hunk["minus"])
    if added and not removed:
        return "纯新增"
    if removed and not added:
        return "纯删除"
    return "替换"


def _context_line(new_lines: list[str], old_lines: list[str],
                  new_no: int | None, old_no: int | None) -> tuple[str | None, str | None]:
    """按各自行号取两侧原文；缺侧返回 None，不能拿另一侧冒充。"""
    new_text = (new_lines[new_no - 1]
                if new_no is not None and 1 <= new_no <= len(new_lines) else None)
    old_text = (old_lines[old_no - 1]
                if old_no is not None and 1 <= old_no <= len(old_lines) else None)
    return old_text, new_text


def _pair_row(old_no: int | None, new_no: int | None, tag: str, text: str) -> str:
    """一行交错对照：左列旧行号、右列新行号，没有的一侧留空。"""
    left = "" if old_no is None else str(old_no)
    right = "" if new_no is None else str(new_no)
    return f"{left:>6} {right:>6} |{tag} {text}"


def _context_row(old_no: int | None, new_no: int | None,
                 old_lines: list[str], new_lines: list[str]) -> list[str]:
    old_text, new_text = _context_line(new_lines, old_lines, new_no, old_no)
    if old_text is None and new_text is None:
        return []
    if old_text is not None and new_text is not None and old_text == new_text:
        return [_pair_row(old_no, new_no, " ", old_text)]
    rows = []
    if old_text is not None:
        rows.append(_pair_row(old_no, None, " ", old_text))
    if new_text is not None:
        rows.append(_pair_row(None, new_no, " ", new_text))
    return rows


def _context_lines(name: str) -> list[str]:
    path = ROOT / name
    return _read(path).splitlines() if path.is_file() else []


def _interleaved(hunk: dict, ctx: int, old_lines: list[str], new_lines: list[str]) -> list[str]:
    """旧/新左右交错对照：左列旧行号、右列新行号，行首 - / + / 空格。

    2026-12-10 实测：旧版 --ctx 是「旧文件前 / 新文件前 / body / 旧文件后 / 新文件后」
    五段式，模型看完仍然不知道改动落在哪个函数里，只好改用 range 自己拼行段（日志里
    range 调用因此翻倍）。交错排下来，同一处的旧版与新版就在同一屏，改动前后的上下文
    一次看全。
    """
    out = [f"{'旧行':>6} {'新行':>6} | 行内容（空格=上下文；异文分列旧/新；-/+ 仅本块改动）"]
    # hunk["old_start"] / ["start"] 是 hunk 头的**分块起点**（含前置上下文），
    # 从这里开始逐行走，行号才跟 old/ new/ 里的实际行号对得上。
    old_no = hunk["old_start"] + (1 if hunk.get("old_count") == 0 else 0)
    new_no = hunk["start"] + (1 if hunk.get("new_count") == 0 else 0)
    for offset in range(ctx, 0, -1):
        old_here, new_here = old_no - offset, new_no - offset
        old_valid = old_here if 1 <= old_here <= len(old_lines) else None
        new_valid = new_here if 1 <= new_here <= len(new_lines) else None
        out.extend(_context_row(old_valid, new_valid, old_lines, new_lines))
    for raw in hunk["body"]:
        if raw.startswith("\\"):
            # "\ No newline at end of file"：不占行，原样跟着上一行，不推进行号。
            out.append(f"{'':>6} {'':>6} | {raw}")
            continue
        tag = raw[:1]
        if tag == "+":
            out.append(_pair_row(None, new_no, "+", raw[1:]))
            new_no += 1
        elif tag == "-":
            out.append(_pair_row(old_no, None, "-", raw[1:]))
            old_no += 1
        else:
            out.extend(_context_row(old_no, new_no, old_lines, new_lines))
            old_no += 1
            new_no += 1
    for offset in range(ctx):
        old_here, new_here = old_no + offset, new_no + offset
        old_valid = old_here if 1 <= old_here <= len(old_lines) else None
        new_valid = new_here if 1 <= new_here <= len(new_lines) else None
        out.extend(_context_row(old_valid, new_valid, old_lines, new_lines))
    return out


def _body_span(hunk: dict, first: int, last: int) -> list[str]:
    """只保留行号落在 [first, last] 内的正文行：新旧行号命中任一侧就留。

    替换型 hunk 的两侧起点常常不一样（「@@ -47,3 +67,3 @@」这种），只按一侧选会把
    删除行或上下文整片静默丢掉，而删除侧原文正是判断「改了什么」的关键。多带一行
    对应的对侧内容可以接受，静默丢掉不行。
    """
    out: list[str] = []
    new_no, old_no = hunk["start"], hunk["old_start"]
    for raw in hunk["body"]:
        if raw.startswith("\\"):
            out.append(raw)
            continue
        if first <= new_no <= last or first <= old_no <= last:
            out.append(raw)
        if raw[:1] == "+":
            new_no += 1
        elif raw[:1] == "-":
            old_no += 1
        else:
            new_no += 1
            old_no += 1
    return out


def _clip_body(raw: str, spec: str) -> str:
    """按字符区间裁一行正文，保留 +/- 标记。"""
    if raw.startswith("\\"):
        return raw
    return raw[:1] + _clip_line(raw[1:], spec)


def _render_hunk(hunk: dict, number: int, *,
                 context: list[str] | None = None,
                 span: tuple[int, int] | None = None,
                 chars: str | None = None) -> str:
    added, removed = len(hunk["plus"]), len(hunk["minus"])
    old_path = (hunk.get("old_file") or "").strip()
    new_path = (hunk.get("file") or "").strip()
    old_path = "" if old_path == "/dev/null" else old_path
    new_path = "" if new_path == "/dev/null" else new_path
    if old_path and new_path and old_path.removeprefix("old/") != new_path.removeprefix("new/"):
        shown = f"{old_path} → {new_path}"
    else:
        shown = new_path or old_path or hunk.get("display") or "?"
    old_label = "旧缺" if not old_path else f"旧 {max(1, _change_line(hunk, old=True))}"
    new_label = "新缺" if not new_path else f"新 {max(1, _change_line(hunk))}"
    lines = [
        f"### H{number} · {shown} · {old_label} / {new_label}"
        f"（+{added}/-{removed}，{_shape_of(hunk)}）",
        hunk["header"],
    ]
    if span is not None:
        lines.append(f"（只取第 {span[0]}-{span[1]} 行：新旧行号命中任一侧即保留；"
                     f"这块共 +{added}/-{removed} 行）")
    if context is not None:
        lines.extend(context)
        return "\n".join(lines)
    body = hunk["body"] if span is None else _body_span(hunk, *span)
    if chars:
        body = [_clip_body(raw, chars) for raw in body]
    if span is not None and not body:
        lines.append(f"（第 {span[0]}-{span[1]} 行在这块里没有内容；这块只覆盖 "
                     f"旧第 {hunk['old_start']} 行起、新第 {hunk['start']} 行起；"
                     f"整行很长就用 --chars）")
    lines.extend(body)
    return "\n".join(lines)


def _render_changes_only(hunk: dict, *, span: tuple[int, int] | None = None,
                         chars: str | None = None) -> str:
    """只要 +/- 行：去掉上下文行，也去掉 @@ 之外的一切修饰。

    2026-12-10 实测：模型把 get 当「看变化」用，输出里一大半是 8 行上下文和标题装饰，
    它宁可用 range 自己取行段。这个模式只留 @@ 和改动行，同样信息体积小一半。
    """
    lines = [hunk["header"]]
    if span is not None:
        lines.append(f"（只取第 {span[0]}-{span[1]} 行）")
    body = hunk["body"] if span is None else _body_span(hunk, *span)
    for raw in body:
        if raw.startswith("\\"):
            continue
        if raw[:1] in ("+", "-"):
            lines.append(raw if not chars else _clip_body(raw, chars))
    return "\n".join(lines)


def _hunk_blocks(numbers: list[int], hunks: list[dict], *, ctx: int, changes_only: bool,
                 span: tuple[int, int] | None, chars: str | None):
    # 仅保留相邻变化共用的一对原文，切文件时先释放上一对。
    pair = None
    old_lines, new_lines = [], []
    for number in numbers:
        hunk = hunks[number - 1]
        if changes_only:
            yield number, _render_changes_only(hunk, span=span, chars=chars)
            continue
        if ctx <= 0:
            yield number, _render_hunk(hunk, number, span=span, chars=chars)
            continue
        names = (hunk.get("old_file") or "", hunk["file"])
        if names != pair:
            old_lines, new_lines = [], []
            old_lines, new_lines = map(_context_lines, names)
            pair = names
        yield number, _render_hunk(hunk, number, context=_interleaved(hunk, ctx, old_lines, new_lines))


def _hunk_pages(numbers: list[int], hunks: list[dict], *,
                ctx: int, changes_only: bool,
                span: tuple[int, int] | None = None,
                chars: str | None = None) -> tuple[list[dict], list[tuple[int, int]]]:
    """把要取的变化切成「整数个完整 hunk」的页；同时返回每块的整体字符数。

    2026-12-10 实测：128 次 get 调用里 --page 一次都没用过——旧版按字节分页，页边界
    落在 hunk 中间，模型拿到半块看不懂，于是宁可不翻页。这里一页永远是完整的若干处
    变化，页脚直接写「本页含 H12–H18，下一页从 H19 开始」。
    单个 hunk 自己就超过一页上限时（platform 实测有一处 40 万字符），退回按行分段，
    但会明说「这是 H67 的第 1/9 段」，不假装它是一整块。

    返回的 sizes 是「块整体多大」，不受 span / chars 影响：调用方要告诉模型这块本来
    有多大、怎么切才看得完（实测有一块 1200 万字符 = 270 页，整块取等于取不到）。
    """
    pages: list[dict] = []
    sizes: list[tuple[int, int]] = []
    current: dict = {"blocks": [], "numbers": [], "size": 0}
    for number, text in _hunk_blocks(numbers, hunks, ctx=ctx, changes_only=changes_only,
                                     span=span, chars=chars):
        sizes.append((number, len(text)))
        weight = len(text.encode("utf-8")) + 2
        if weight > OUTPUT_LIMIT:
            if current["blocks"]:
                pages.append(current)
                current = {"blocks": [], "numbers": [], "size": 0}
            chunks = _paginate(text)
            # 分段后第 2 段起没有标题行，补一句「这是哪一块的第几段」，否则模型翻到
            # 第 2 页只知道一堆 +/-，不知道自己在看哪个文件。
            head = text.split("\n", 1)[0]
            for index, chunk in enumerate(chunks, 1):
                if index > 1:
                    chunk = f"{head}（接上页：第 {index}/{len(chunks)} 段）\n{chunk}"
                pages.append({"blocks": [chunk], "numbers": [number],
                              "size": weight, "segment": (index, len(chunks))})
            continue
        if current["blocks"] and current["size"] + weight > OUTPUT_LIMIT:
            pages.append(current)
            current = {"blocks": [], "numbers": [], "size": 0}
        current["blocks"].append(text)
        current["numbers"].append(number)
        current["size"] += weight
    if current["blocks"]:
        pages.append(current)
    return pages, sizes


def _page_label(page: dict) -> str:
    """页脚里的「本页含 H12–H18」：连续的给区间，不连续的逐个列。"""
    numbers = page["numbers"]
    if len(numbers) == 1:
        return f"H{numbers[0]}"
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"H{numbers[0]}–H{numbers[-1]}"
    return "、".join(f"H{number}" for number in numbers)


def _span_arg(spec) -> tuple[int, int] | None:
    """把 --lines 的 a-b / a 解析成行号区间；不给就返回 None。"""
    if spec is None or str(spec).strip() == "":
        return None
    text = str(spec).strip()
    match = re.fullmatch(r"(\d+)\s*(?:-\s*(\d+))?", text)
    if not match:
        detail = ""
        if "," in text:
            detail = "；get 的 --lines 只接受一个连续区间，多段请改用 range 或分次 get"
        elif ":" in text:
            detail = "；这里只写 a-b 或 a，不要带冒号"
        sys.exit(f"--lines 格式应为 a-b 或 a{detail}，"
                 f"例如 --lines 16860-16945（当前 {spec}）")
    first = int(match.group(1))
    last = int(match.group(2) or first)
    if first < 1 or last < first:
        sys.exit(f"--lines 区间不合法：{spec}")
    return first, last


def cmd_get(args) -> int:
    """按 index.md 的 H# 取回完整变化块（带 +/- 标记）。可一次取多个。

    分页按「整数个完整 hunk」切，页脚写明本页含哪些 H#、下一页从哪个编号开始。
    """
    numbers = _parse_hunk_spec(args.hunks)
    hunks = _all_hunks()
    total = len(hunks)
    bad = [n for n in numbers if n < 1 or n > total]
    if bad:
        sys.exit(f"编号超出范围：H{bad[0]}（full.diff 共 {total} 处变化，编号 1~{total}）")
    changes_only = bool(getattr(args, "changes_only", False))
    # --changes-only 本身就是「不要上下文」，跟 --ctx 同时给时以它为准。
    ctx = 0 if changes_only else getattr(args, "ctx", 0)
    span = _span_arg(getattr(args, "lines", None))
    chars = getattr(args, "chars", None)
    if chars is not None:
        _char_span(chars)
    if ctx and (span is not None or chars):
        # --ctx 走的是「旧/新左右交错对照」，它按整行渲染；再叠 --lines / --chars 只能
        # 静默丢掉其中一个，宁可明确拒绝，也不要给出半对半错的结果。
        sys.exit("--ctx 不能和 --lines / --chars 同时用：--ctx 是整行交错对照；"
                 "要取一段就单独用 --lines 或 --chars")
    pages, sizes = _hunk_pages(numbers, hunks, ctx=ctx, changes_only=changes_only,
                               span=span, chars=chars)
    page_no = getattr(args, "page", 1)
    if page_no < 1 or page_no > len(pages):
        sys.exit(f"--page 超出范围：共 {len(pages)} 页（1~{len(pages)}）")
    page = pages[page_no - 1]
    # 体积先说：模型看不到总量就只能先取一遍再用 | head 截，实测 240 次工具调用里
    # 106 次是这么绕的。这里把「这块多大、怎么切」放在正文前面，一次说清。
    whole = sum(size for _number, size in sizes)
    print(f"【体积】本页 {sum(len(block) for block in page['blocks']):,} 字符 · "
          f"共 {len(pages)} 页 · 本次 {len(numbers)} 块共 {whole:,} 字符")
    oversized = [(number, size) for number, size in sizes if size > OUTPUT_LIMIT]
    if oversized and span is None and chars is None:
        biggest = max(oversized, key=lambda item: item[1])
        print(f"【这块很大】H{biggest[0]} 整体 {biggest[1]:,} 字符，分 {len(pages)} 页；"
              f"整块翻页取不完，看其中一段用 --lines 行号区间"
              f"（新旧行号命中任一侧即保留，如 --lines 16860-16945）"
              f"或 --chars 每行字符区间（如 --chars 1-4000）")
    print()
    print(_apply_max_lines("\n\n".join(page["blocks"]), getattr(args, "max_lines", None)))
    hint = _hint(args)
    if len(pages) > 1:
        label = _page_label(page)
        if page.get("segment"):
            index, segments = page["segment"]
            note = f"本页是 {label} 的第 {index}/{segments} 段"
        elif page_no < len(pages):
            note = f"本页含 {label}，下一页从 H{pages[page_no]['numbers'][0]} 开始"
        else:
            note = f"本页含 {label}（最后一页）"
        print()
        print(f"—— 第 {page_no}/{len(pages)} 页 · {note} ——")
        if page_no < len(pages):
            print(f"看下一页：{_page_hint(hint, page_no + 1)}")
        if page_no > 1:
            print(f"看上一页：{_page_hint(hint, page_no - 1)}")
    return 0


_LOCATOR_LIST_RE = re.compile(
    r"^(?P<path>.+?):(?P<spec>\d+(?:\s*-\s*\d+)?(?:\s*,\s*\d+(?:\s*-\s*\d+)?)*)$")


def _split_spans(spec: str) -> list[tuple[int, int | None]]:
    """把 `100-140,200` 拆成 [(100,140),(200,None)]；None 表示「到文件末」。"""
    spans: list[tuple[int, int | None]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        match = re.fullmatch(r"(\d+)\s*-\s*(\d+)|(\d+)", part)
        if not match:
            sys.exit(f"行号格式不对：{part}（示例：new/a.js:100-140,200-230）")
        if match.group(1):
            start, end = int(match.group(1)), int(match.group(2))
        else:
            start, end = int(match.group(3)), None
        if start < 1 or (end is not None and end < start):
            sys.exit(f"行号不合法：{part}")
        spans.append((start, end))
    if not spans:
        sys.exit("至少要给一个行号或区间，例如 new/a.js:100-140,200-230")
    return spans


def _parse_line_numbers(spec: str) -> list[int]:
    """`1234,5678,9012` 或 `100-110,200` 展开成行号列表（去重保序）。"""
    numbers: list[int] = []
    for start, end in _split_spans(spec):
        numbers.extend([start] if end is None else range(start, end + 1))
    # 去重保序：模型常把同一行写两遍，重复输出纯浪费。
    return list(dict.fromkeys(numbers))


def _range_lines(locator: str, chars: str | None, cache: dict[Path, list[str]]) -> list[str]:
    match = _LOCATOR_LIST_RE.match(locator.strip())
    if not match:
        sys.exit("locator 格式应为 file:a-b 或 file:a-b,c-d，例如 new/a.js:9800-9950")
    path = _resolve_path(match.group("path"))
    if path not in cache:
        cache[path] = _read(path).splitlines()
    lines = cache[path]
    total = len(lines)
    spans: list[tuple[int, int]] = []
    for start, end in _split_spans(match.group("spec")):
        if start > total:
            sys.exit(f"行号超出范围：{locator}（文件共 {total} 行）")
        spans.append((start, min(end if end is not None else total, total)))
    rel = _rel(path)
    count = sum(end - start + 1 for start, end in spans)
    out = [f"{rel}:{match.group('spec')}（共 {count} 行）"]
    for start, end in spans:
        for index in range(start, end + 1):
            out.append(f"{index:>6}| {_clip_line(lines[index - 1], chars)}")
    return out


def cmd_range(args) -> int:
    out, cache = [], {}
    for locator in [args.locator, *getattr(args, "extra_locators", [])]:
        out.extend(_range_lines(locator, getattr(args, "chars", None), cache))
    return _emit("\n".join(out), page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# ---------------------------------------------------------------- lines / where
#
# 2026-12-10 实测出的两个缺口（日志逐条分析）：
#   1. 要核几处**不连续**的行号时 range 只吃连续段，模型只能连发几次 range 或改用 sed；
#   2. get --ctx 的五段式输出看不出改动落在哪个函数里，模型只好自己数缩进。
# 这两个命令就是补这两步：lines 一次给齐多个行号，where 直接回答「这行属于谁」。


def cmd_lines(args) -> int:
    """一次核多个不连续行号：lines new/x.js:1234,5678,9012。"""
    match = _LOCATOR_LIST_RE.match(args.locator.strip())
    if not match:
        sys.exit("locator 格式应为 file:行号,行号，例如 new/a.js:1234,5678,9012")
    path = _resolve_path(match.group("path"))
    lines = _read(path).splitlines()
    total = len(lines)
    numbers = _parse_line_numbers(match.group("spec"))
    out = [f"{_rel(path)}（要 {len(numbers)} 行，文件共 {total} 行）"]
    for number in numbers:
        if 1 <= number <= total:
            out.append(f"{number:>6}| {lines[number - 1]}")
        else:
            out.append(f"{number:>6}| （超出范围：文件共 {total} 行）")
    return _emit("\n".join(out), page=getattr(args, "page", 1), hint=_hint(args), max_lines=getattr(args, "max_lines", None))


# JS / Python 的定义行形态。只认「一眼能看出是定义」的那几种，宁可漏也不误报。
_DEF_PATTERNS = (
    (re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\("), "def {name}"),
    (re.compile(r"^\s*class\s+([A-Za-z_]\w*)"), "class {name}"),
    (re.compile(r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*\("), "function {name}()"),
    (re.compile(r"\bclass\s+([A-Za-z_$][\w$]*)"), "class {name}"),
    (re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?"
                r"(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)"),
     "const {name} = (...) =>"),
    # 压缩 / 合并声明里很常见：`let a = 1, Cu = () => {` 的第二行只剩 `Cu = () => {`。
    (re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?"
                r"(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)"),
     "{name} = (...) =>"),
    (re.compile(r"([A-Za-z_$][\w$]*)\s*:\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>)"),
     "{name}: (...) =>"),
    (re.compile(r"^\s*(?:async\s+|static\s+|get\s+|set\s+)*"
                r"([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{"), "{name}(...)"),
)


def _definition_name(line: str) -> tuple[str, str] | None:
    """这一行是函数 / 类定义就返回（名字, 人话描述）。

    usages 需要「定义的名字是不是我要找的标识符」，只拿描述字符串会误把同一行
    里别的定义算成本标识符的定义（例如 `const a = () => {}` 里搜 a 之外的词）。
    """
    for pattern, label in _DEF_PATTERNS:
        match = pattern.search(line)
        if match:
            return match.group(1), label.format(name=match.group(1))
    return None


def _definition_at(line: str) -> str | None:
    """这一行是不是函数 / 类定义；是就返回一句人话描述。"""
    found = _definition_name(line)
    return found[1] if found else None


def _encloses(lines: list[str], start: int, target: int) -> bool:
    """粗判第 start 行的定义是否**真的还包着**第 target 行。

    不是解析器，只排除「上面那个函数早就结束了」这种明显误判——报一个已经关掉的
    函数比报「没找到」更误导。有花括号按花括号配平，没有就按缩进（Python 与格式化后
    的 JS 都成立）。字符串里出现括号会骗过它，所以这里只当参考，不当结论。
    """
    def_line = lines[start]
    indent = len(def_line) - len(def_line.lstrip())
    if "{" in def_line:
        depth = 0
        for index in range(start, target):
            text = lines[index]
            depth += text.count("{") - text.count("}")
            if depth <= 0:
                # 定义行自己就闭合了（`foo() {}`），或者往下还没到 target 就闭合了。
                return False
        return True
    for index in range(start + 1, target):
        text = lines[index]
        stripped = text.strip()
        if not stripped or stripped.startswith(("#", "//", "*", "/*")):
            continue
        if len(text) - len(text.lstrip()) <= indent:
            return False
    return True


def _enclosing_definition(lines: list[str], target: int) -> tuple[int, str, bool] | None:
    """向上找定义。返回（0 基行号, 描述, 是否确认包住 target）。

    先按「确实还包着」找；一个都不成立时退回「上面最近的那个定义」，但把 verified
    标成 False——报「没有定义」会漏掉压缩后整段包在一个大函数里的情况，直接说
    「在里面」又可能是已经关掉的函数。两种都不如把话说清楚。
    """
    nearest: tuple[int, str] | None = None
    for index in range(target, -1, -1):
        label = _definition_at(lines[index])
        if label is None:
            continue
        if index == target or _encloses(lines, index, target):
            return index, label, True
        if nearest is None:
            nearest = (index, label)
    if nearest is None:
        return None
    return nearest[0], nearest[1], False


def cmd_where(args) -> int:
    """某一行落在哪个函数 / 类里：向上找最近的 function / class / def / => 定义。"""
    match = _LOCATOR_RE.match(args.locator.strip())
    if not match or match.group("end") is not None:
        sys.exit("locator 格式应为 file:line，例如 new/a.js:1234")
    path = _resolve_path(match.group("path"))
    lines = _read(path).splitlines()
    total = len(lines)
    line = int(match.group("start"))
    if line < 1 or line > total:
        sys.exit(f"行号超出范围：{args.locator}（文件共 {total} 行）")
    rel = _rel(path)
    found = _enclosing_definition(lines, line - 1)
    if found is None:
        print(f"{rel}:{line} → 向上没有找到函数 / 类定义（文件共 {total} 行）")
    else:
        index, label, verified = found
        if index == line - 1:
            print(f"{rel}:{line} → 第 {line} 行本身就是定义：{label}")
        elif verified:
            print(f"{rel}:{line} → 第 {line} 行在 {label} 内（定义在第 {index + 1} 行）")
        else:
            print(f"{rel}:{line} → 第 {line} 行不在任何函数 / 类定义内"
                  f"（上面最近的定义是 {label}，第 {index + 1} 行，已经结束）")
        print(f"{index + 1:>6}| {lines[index].strip()}")
    print(f"{line:>6}| {lines[line - 1]}")
    return 0


# ---------------------------------------------------------------- file


def cmd_file(args) -> int:
    """按文件名片段收拢该文件的全部变化：H# / 旧行 / 新行 / 规模 / 首行摘要。

    2026-12-10 实测：platform 一次事件 624 处变化里有 547 处集中在同一个 chunk 文件，
    模型只能一处一处 get（81 次调用里大半耗在这里）。这里一次列全；--full 直接展开。
    """
    needle = args.needle
    hunks = _all_hunks()
    picked = [(number, hunk) for number, hunk in enumerate(hunks, 1)
              if needle in (hunk.get("display") or "")
              or needle in (hunk.get("file") or "")
              or needle in (hunk.get("old_file") or "")]
    if not picked:
        names = sorted({hunk.get("display") or "?" for hunk in hunks})
        sys.exit(f"没有文件名包含 {needle} 的变化；本次涉及的文件：\n  " + "\n  ".join(names))
    files = list(dict.fromkeys(hunk.get("display") or "?" for _number, hunk in picked))
    hint = _hint(args)
    if args.full:
        blocks = [_render_hunk(hunk, number) for number, hunk in picked]
        head = [f"{len(files)} 个文件、共 {len(picked)} 处变化全部展开（--full）"]
        head.extend(f"  {name}" for name in files)
        return _emit("\n".join(head) + "\n\n" + "\n\n".join(blocks), page=args.page, hint=hint)
    out = [f"{len(files)} 个文件、共 {len(picked)} 处变化"]
    out.extend(f"  {name}" for name in files)
    out.append("")
    out.append(f"{'H#':>6} {'旧行':>6} {'新行':>6} {'规模':>6}  形态  首行摘要")
    for number, hunk in picked:
        head_text = _hunk_head(hunk)
        if len(head_text) > 70:
            head_text = head_text[:70] + "…"
        out.append(
            f"{'H' + str(number):>6} {_change_line(hunk, old=True):>6} "
            f"{_change_line(hunk):>6} {len(hunk['plus']) + len(hunk['minus']):>6}  "
            f"{_shape_of(hunk)}  {head_text}")
    out.append("")
    out.append(f"取其中一处：python3 tools/q.py get H#；"
               f"全部展开：python3 tools/q.py file {needle} --full")
    return _emit("\n".join(out), page=args.page, hint=hint)


# ---------------------------------------------------------------- show / check


def _count_chars(text: str) -> int:
    """按中文习惯数字数：汉字 1 个算 1 字，连续英文 / 数字串算 1 个字，标点空白不算。"""
    total = 0
    in_run = False
    for char in str(text):
        if "\u3400" <= char <= "\u4dbf" or "\u4e00" <= char <= "\u9fff" or "\uf900" <= char <= "\ufaff":
            total += 1
            in_run = False
        elif char.isspace() or "\u3000" <= char <= "\u303f" or "\uff00" <= char <= "\uffef":
            in_run = False
        elif not in_run:
            total += 1
            in_run = True
    return total


def _load_analysis(path_arg: str) -> tuple[Path, dict]:
    path = Path(path_arg)
    if not path.is_absolute():
        path = ROOT / path
    if not path.is_file():
        sys.exit(f"找不到 {path_arg}")
    try:
        data = json.loads(_read(path))
    except json.JSONDecodeError as exc:
        sys.exit(f"{path_arg} 不是合法 JSON：{exc}")
    if not isinstance(data, dict):
        sys.exit(f"{path_arg} 顶层必须是 JSON 对象")
    return path, data


# ---------------------------------------------------------------- 引文逐字核对
#
# 为什么要有这一层（2026-12-10 实测，5 个独立判读代理里出现频率最高的一条）：
#   - 「check 只报『形状合格』，不显式列出引文逐字核对的通过/失败明细，无法确认
#      quote 校验是否真跑」；
#   - 「check 未真正校验 evidence 引文是否逐字存在、locator 行号是否对得上
#     （与导航承诺不符）」；
#   - 有一个代理自己写脚本才发现「2 处证据行号偏 1（62→61、41→40），check 没报」；
#   - 另一个代理说「引文用 \n 但文件是 CRLF，机器校验才暴露并修正」。
# 导航.md 第 6 节写着「引用原文必须逐字，跨行可以，但每个字都要在文件里存在」，
# 生产侧注释指的 judge_agent.check_evidence 却从来没有写过——所以这条承诺一直是空的。
# 现在补在工具里。规矩是：**只报告，不改 analysis.json**——判断权不在工具；
# locator 指向的文件不在了也必须明说「无法核对」，不许静默通过。
#
# locator 的写法来自 index.md / metadata.json：普通文件是 old/xxx、new/xxx，派生数据
# 是 derived/old/xxx、derived/new/xxx（见 pipeline/judge_agent.py 的 _side_path），
# 也可能只写裸文件名。行号允许偏差——数行数错 1~2 行是实测里最常见的手误（62→61、
# 41→40），所以「locator 行 ±QUOTE_LINE_TOLERANCE 行内找到」就算命中；偏差不为 0
# 时会单独提示，偏出容差则判失败并报出「最接近的位置在第 N 行」。

QUOTE_LINE_TOLERANCE = 5
_LINE_SPACE_RE = re.compile(r"[ \t\u3000\f\v]+")
_CHANGED_LINE_SPACE_RE = re.compile(r" [ \t\u3000\f\v]+|[\t\u3000\f\v][ \t\u3000\f\v]*")


def _normalise_line(line: str) -> str:
    """行内空白压成一个空格并去掉首尾。

    只动空白：大小写、词序、标点一个字都不许改——「逐字」就是逐字。
    """
    if len(line) < 128:
        return _LINE_SPACE_RE.sub(" ", line).strip()
    # 只有连续普通空格或这四种特殊空白才会改动行内字节；仍按原规则 strip 两端。
    if ("  " not in line and "\t" not in line and "\u3000" not in line
            and "\f" not in line and "\v" not in line):
        return line.strip()
    return _CHANGED_LINE_SPACE_RE.sub(" ", line).strip()


def _workspace_file(rel: str, root: Path) -> Path | None:
    """把 locator 里的路径解析成工作目录里的真实文件；解析不出来返回 None。

    明写 new/、old/、derived/new/ 或 derived/old/ 时，只认该侧的完整路径；
    缺件不能让另一个时间点或派生材料冒充原件。省略两侧前缀的历史用法，
    仍按原样 → 补侧别 → 唯一同名文件查找。
    解析结果必须落在工作目录内：locator 里写 ../ 出去的一律不认（工具只读，但
    也不该被一个 locator 带去读工作区外的文件）。
    """
    text = str(rel or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text:
        return None
    base = Path(root).resolve()
    for side in ("derived/new", "derived/old", "new", "old"):
        if text.startswith(side + "/"):
            path = base / text
            if path.is_file() and path.resolve().is_relative_to(base / side):
                return path
            return None
    candidates = [text]
    if text.startswith("derived/"):
        candidates.append(text[len("derived/"):])
    else:
        candidates.extend((f"new/{text}", f"old/{text}",
                           f"derived/new/{text}", f"derived/old/{text}"))
    for candidate in candidates:
        path = base / candidate
        if not path.is_file():
            continue
        try:
            path.resolve().relative_to(base)
        except ValueError:
            continue
        return path
    name = Path(text).name
    for side in ("new", "old", "derived"):
        side_root = base / side
        if not side_root.is_dir():
            continue
        found: list[Path] = []
        for path in side_root.rglob("*"):
            if path.is_file() and path.name == name:
                found.append(path)
                if len(found) > 1:
                    return None      # 同名多份：认不出是哪一份，宁可说「找不到」
        if found:
            return found[0]
    return None


def _quote_lines(path: Path, cache: dict) -> list[str]:
    """读文件并缓存「归一化后的每一行」。同一份材料常被多条 evidence 引用。"""
    lines = cache.get(path)
    if lines is None:
        text = _read(path)
        if text.startswith("\ufeff"):
            text = text[1:]
        lines = [_normalise_line(part) for part in text.splitlines()]
        cache[path] = lines
    return lines


def _sequence_hits(lines: list[str], needles: list[str], start: int, end: int) -> Iterator[int]:
    """在 start~end 行里找 needles 的连续命中，逐个返回起始行号（1 起）。

    跨行引文按「每行都要在对应行里逐字出现」比对：这是文件原文的引法；
    换行位置不一致的情况交给 _flat_hits 兜。
    """
    if not needles:
        return
    last = len(lines) - len(needles) + 1
    stop = min(end, last)
    for line_no in range(max(1, start), stop + 1):
        index = line_no - 1
        if needles[0] not in lines[index]:
            continue
        if all((part in lines[index + k] if part else not lines[index + k])
               for k, part in enumerate(needles)):
            yield line_no


def _flat_hits(lines: list[str], needles: list[str], anchor: int) -> list[int]:
    """换行作空格核对，返回引文标注行前后最近的起始行。"""
    needle = " ".join(needles)
    if not needle:
        return []
    flat = " ".join(lines)
    starts = array("Q", accumulate((len(line) + 1 for line in lines), initial=0))
    pivot = starts[min(anchor - 1, len(lines))]
    # rfind 限制的是匹配末尾，需允许从前一行开始的引文跨过标注行。
    before = flat.rfind(needle, 0, pivot + len(needle) - 1)
    after = flat.find(needle, pivot)
    return [bisect_right(starts, pos) for pos in (before, after) if pos >= 0]


def _nearest(hits: Iterable[int], anchor: int) -> int | None:
    """离 anchor 最近的一行；同样近就取小的（报告要稳定，不能两次跑出两个答案）。"""
    return min(hits, key=lambda line: (abs(line - anchor), line), default=None)


def _quote_preview(needles: list[str], limit: int = 40) -> str:
    """失败信息里展示引文：换行写成 \n，超长截断——一条明细不能占好几行。"""
    text = "\\n".join(needles)
    return text if len(text) <= limit else text[:limit] + "…"


def check_quote(quote, locator, *, root=None,
                tolerance: int = QUOTE_LINE_TOLERANCE, cache: dict | None = None) -> dict:
    """核对一条 evidence：quote 是否逐字出现在 locator 指向的位置附近。

    返回 {ok, line, offset, detail, locator, quote}：
      - ok=True：line 是真正命中的行号，offset 是「实际行号 - locator 行号」；
      - ok=False：detail 是一句能直接打印给人看的原因（文件不存在 / 行号偏出容差
        并给出最接近的行 / 文件里根本没有这段原文）。
    只读文件，不改任何东西——核对失败要不要改 analysis.json 由判读员自己判断。
    """
    result = {"ok": False, "line": None, "offset": None, "detail": "",
              "locator": str(locator or ""), "quote": str(quote or "")}
    if cache is None:
        cache = {}
    if not isinstance(quote, str) or not quote.strip():
        result["detail"] = "quote 为空，无法核对"
        return result
    match = _LOCATOR_RE.match(str(locator or "").strip())
    if not match:
        result["detail"] = f"locator 格式不对（应为 文件:行号）：{result['locator'] or '（空）'}"
        return result
    rel = match.group("path")
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    if start < 1 or end < start:
        result["detail"] = f"locator 行号不合法：{result['locator']}"
        return result
    path = _workspace_file(rel, Path(root) if root is not None else ROOT)
    if path is None:
        result["detail"] = f"引文无法核对：文件不存在（{rel}）"
        return result
    lines = _quote_lines(path, cache)
    parts = [_normalise_line(piece) for piece in quote.removeprefix("\ufeff").splitlines()]
    needles = [part for part in parts if part]
    if not needles:
        result["detail"] = "quote 只有空白，无法核对"
        return result
    total = len(lines)
    low = max(1, start - tolerance)
    high = min(total, max(end, start) + tolerance)
    line = _nearest(_sequence_hits(lines, parts, low, high), start)
    if line is None and len(parts) != len(needles):
        line = _nearest(_sequence_hits(lines, needles, low, high), start)
    if line is None:
        # 同一条引文只跑一次跨行检索；后面的失败定位复用同一批结果。
        flat_hits = _flat_hits(lines, needles, start)
        line = _nearest((hit for hit in flat_hits if low <= hit <= high), start)
    if line is not None:
        result.update(ok=True, line=line, offset=line - start)
        if line != start:
            result["detail"] = (f"locator 行 {start} 实际在第 {line} 行"
                                f"（差 {line - start:+d} 行，在 ±{tolerance} 行容差内）")
        return result
    # 容差内没找到：全文件扫一遍，只为告诉人「最接近的位置在第几行」。
    nearest = _nearest(chain(_sequence_hits(lines, needles, 1, total), flat_hits), start)
    preview = _quote_preview(needles)
    if start > total:
        tail = (f"，最接近的位置在第 {nearest} 行" if nearest is not None
                else "，文件里也没有这段原文")
        result["detail"] = f"locator 行 {start} 超出文件行数（共 {total} 行）{tail}"
        return result
    if nearest is None:
        result["detail"] = (f"locator 行 {start} 附近（±{tolerance} 行）找不到引文"
                            f"『{preview}』，文件里也没有完全一致的位置")
        return result
    result["detail"] = (f"locator 行 {start} 附近（±{tolerance} 行）找不到引文"
                        f"『{preview}』，最接近的位置在第 {nearest} 行"
                        f"（差 {abs(nearest - start)} 行）")
    return result


def check_evidence_quotes(evidence, *, root=None,
                          tolerance: int = QUOTE_LINE_TOLERANCE) -> list[dict]:
    """逐条核对 evidence 的引文，返回每条的结果（顺序与 evidence 一致）。

    单独成函数是为了能被测试直接调用、也方便别处复用；它不抛异常、不改文件，
    只把「哪一条、为什么」说清楚。evidence 不是列表时按空列表处理（形状检查会另报）。
    """
    results: list[dict] = []
    items = evidence if isinstance(evidence, list) else []
    cache: dict = {}
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            results.append({"index": index, "ok": False, "line": None, "offset": None,
                            "locator": "", "quote": "",
                            "detail": "evidence 不是对象，无法核对"})
            continue
        result = check_quote(item.get("quote"), item.get("locator"),
                             root=root, tolerance=tolerance, cache=cache)
        result["index"] = index
        results.append(result)
    return results


_REVIEW_FIELD = re.compile(
    r"title|conclusion|(?:summary_points|impacts)\.(?:0|[1-9][0-9]*)"
    r"|analysis\.sections\.(?:0|[1-9][0-9]*)\.(?:title|text)"
)


def _nonblank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _review_proof(proof: list, root: Path) -> None:
    cache = {}
    for index, item in enumerate(proof, 1):
        scope = f"proof[{index}]"
        if (not isinstance(item, dict) or item.keys() != {"locator", "quote"}
                or not all(map(_nonblank, item.values()))):
            raise ValueError(f"{scope}：需要非空 locator 和 quote")
        locator = item["locator"].strip()
        match = _LOCATOR_RE.fullmatch(locator)
        rel = match["path"] if match else ""
        parts = rel.split("/")
        if (len(parts) < 2 or parts[0] not in ("old", "new")
                or any(ch in rel for ch in ("\\", "\x00", ":"))
                or any(part in ("", ".", "..") for part in parts)
                or (len(parts) == 2 and parts[1].casefold() == _COLLECTOR_MANIFEST)):
            raise ValueError(f"{scope}：必须指向 old/ 或 new/ 官网原文")
        path = root
        for part in parts:
            path = path / part
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                raise ValueError(f"{scope}：路径含符号链接")
        try:
            hit = check_quote(item["quote"], locator, root=root, cache=cache)
        except (OSError, RuntimeError, ValueError):
            raise ValueError(f"{scope}：无法核对原文") from None
        if not hit["ok"]:
            raise ValueError(f"{scope}：引文未命中")


def _review_target(document: dict, field: str, scope: str) -> tuple:
    if not isinstance(field, str) or not _REVIEW_FIELD.fullmatch(field):
        raise ValueError(f"{scope}：字段不支持")
    current = document
    for part in field.split("."):
        parent = current
        try:
            if part.isdigit():
                if not isinstance(parent, list):
                    raise TypeError
                part = int(part)
            current = parent[part]
        except (IndexError, KeyError, TypeError, ValueError):
            raise ValueError(f"{scope}：目标字段不存在") from None
    if not isinstance(current, str):
        raise ValueError(f"{scope}：目标字段不是文本")
    return parent, part


def apply_fact_review(draft: dict, report: dict, *, root: Path) -> dict:
    if not isinstance(draft, dict):
        raise ValueError("draft：原稿不是对象")
    if not isinstance(report, dict) or report.keys() != {"status", "reason", "proof", "edits"}:
        raise ValueError("review：需要 status、reason、proof、edits 四个字段")
    status, proof, edits = report["status"], report["proof"], report["edits"]
    if status not in ("pass", "correct", "rejudge") or not _nonblank(report["reason"]):
        raise ValueError("review：状态或原因无效")
    if not isinstance(proof, list) or not proof:
        raise ValueError("review：至少提供一条原文引文")
    if not isinstance(edits, list) or bool(edits) != (status == "correct"):
        raise ValueError("review：更正时 edits 必须非空，其他状态必须为空列表")
    _review_proof(proof, Path(root))

    result = copy.deepcopy(draft)
    changes: dict[str, list[tuple[int, int, str]]] = {}
    for index, edit in enumerate(edits, 1):
        scope = f"edits[{index}]"
        if not isinstance(edit, dict) or edit.keys() != {"field", "before", "after", "reason", "refs"}:
            raise ValueError(f"{scope}：结构不符")
        field, before, after, refs = (edit[key] for key in ("field", "before", "after", "refs"))
        if not all(map(_nonblank, (before, after, edit["reason"]))) or before == after:
            raise ValueError(f"{scope}：需要不同的非空原句和更正，以及更正理由")
        if (not isinstance(refs, list) or not refs
                or any(type(ref) is not int or not 1 <= ref <= len(proof) for ref in refs)):
            raise ValueError(f"{scope}：refs 需引用从 1 开始的有效 proof 序号")
        parent, key = _review_target(draft, field, scope)
        text = parent[key]
        start = text.find(before)
        if start < 0 or text.find(before, start + 1) >= 0:
            raise ValueError(f"{scope}：before 必须在原稿对应字段中恰好出现一次")
        end = start + len(before)
        spans = changes.setdefault(field, [])
        if any(start < right and left < end for left, right, _ in spans):
            raise ValueError(f"{scope}：修订范围重叠")
        spans.append((start, end, after))

    # 全部定位以初稿为准，倒序应用才能保留其余修订的原始位置。
    for field, spans in changes.items():
        parent, key = _review_target(result, field, "review")
        for start, end, after in sorted(spans, reverse=True):
            parent[key] = parent[key][:start] + after + parent[key][end:]
    if ("conclusion" in changes
            and _count_chars(result["conclusion"]) > CONCLUSION_MAX_CHARS):
        raise ValueError(f"review：更正后结论超过 {CONCLUSION_MAX_CHARS} 字")
    return result


_GUIDE = """q.py 命令速查（详细参数用 q.py <命令> --help）

最短取证：查改动用 diffgrep。find 默认查新侧，加 --old 才同时查旧侧。
复制结果的完整 old/ 或 new/ 文件:行号给 quote；不要猜另一侧的路径（文件可能改名）。
行、列以工作区视图为准；--chars 数字符，不数原始字节。
工作区只有加工视图，沙箱内无法核对原始字节，不要声称原始字节一致；二进制 sha256 见 metadata.json。
以 - 开头的词：diffgrep -- --theme-color；quote 校验写 --expect=--theme-color。

按需补充规模信息:
  q.py digest                       一屏总览：关键线索（派生 i18n 键值 / 新增键名）先行 + 规模 + 归一化后仍有差异 + 字符串差异
  q.py digest --full                强制展开每处全部改动行，并列出全部高信号候选键名
  q.py stat                          汇总 + 变化最大的文件

取原文:
  q.py get H12,H13                   按 H# 取完整 diff（同一主题一次取完）
  q.py get H1-H9 --ctx 20            取一段编号并加前后文
  q.py get H1 --lines 16860-16945    只取块内这一段行号（整文件替换的块只能这样取）
  q.py get H1 --chars 1-4000         只取每行这一段字符（单行几十 MB 的数据文件用）
  q.py range old/a.js:1-4,6-9 new/b.js:1-12  跨文件按顺序取多段，单独给起始行会取到文件末
  q.py lines new/a.js:1234,5678       多个不连续行号一次取
  q.py quote new/a.js:1234-1240      缺逐字引文时再取，已有原文和位置可直接引用
  q.py quote old/a.js:4-5 new/b.js:8 new/b.js:11 --json  多处逐字取证，按输入顺序返回数组
  q.py groups [H1-H20]              按相同的连续改动归组并列出例外，用 get H# 核对上下文
  q.py align [H1-H20] --short-names  大量错位行按词形对齐，列全插入/删除/替换和对齐段；去掉选项按原文
  q.py jsondiff old/a.json new/b.json  逐路径对照 JSON 值与类型，原文仍用 quote
  q.py linediff old/a.js:123 new/a.js:123  同一处 old/new 行逐字+token 对比（仅词形线索，不判级）
  q.py quote new/a.js:1234 --chars 80-140 --json  仅取该列段逐字原文；多行逐行取列，不把拼接当连续引文
  q.py quote new/a.js:1234 --expect '原文'  逐字校验；失败给最近行，不用读 q.py 源码

搜索 / 对照:
  q.py window 词1 词2 --before 80 --after 320  同时查两侧，跨行取字符窗口，区分次数与行数
  q.py window 词1 词2 --ctx 2 --proof  查两侧完整命中行及前后各 2 行，合并重叠处，给出可核对的 locator 和 quote
  q.py window 词1 词2 --around 240 --proof  压缩长行按字符取原文，保留每处行列。--limit 按词、按侧计
  q.py window --regex 'flag[A-Za-z]+' --counts  汇总各匹配值两侧频次和变化量
  q.py window --diff --regex '[A-Za-z_$][A-Za-z0-9_$]{3,}' --limit 30  只对照增删行，列出每个词各 H# 的旧新次数
  q.py window --diff 词1 词2 --hunks H3,H8-H12  限定编号，也可用 --file 选块。未配对原文须另查
  q.py window --by-hunk --regex '[A-Za-z_$][A-Za-z0-9_$]{3,}|[0-9]+' --limit 30  按块列出词频增减，重复的变化并排显示
  q.py window --regex 'key\\s*:' --file .js --limit 8 --skip 8  按词按侧取第 9 至 16 处，默认区分大小写
  q.py find <词> --old --full        在 old/、new/ 搜关键字；单次只给一个词，--old/--new 同给左右对照
  q.py find --any '片段1' '片段2'     一次定位多个原文片段：文件:行号 + 命中列 + 窗口
  q.py trace 词1 词2 [--ctx 4] [--limit 5] [--page 1]  默认同时搜 old/、new/（无需 --old/--new）：逐词逐侧计数 + 合并上下文
  q.py trace 词 --occurrence 2      长行同词多处命中时看第 2 处窗口；每词每行计数仍为 1
  q.py diffgrep 词1 词2 [--top N|--limit N]  多个线索一次搜，只在 +/- 改动行；每词独立计数，含 H# 和原文位置
  q.py usages <标识符,...>            按行列定义或引用；同一行两者都有时归定义，旧侧零命中不能证明新增
  q.py usages A B --old              标识符可逗号或空格分隔；默认只查 new/（--new 可显式），--old 同时查两侧
  q.py strings --grep 下载           先全量匹配一个主题，再取前几条（正则，忽略大小写）
  q.py strings --top 200             新增/删除字符串
  q.py strings --by-file             按文件汇总新增/删除字符串（locale、文案差异）
  q.py strings --sides               比较两侧全部文件检出的字面串，含未配对材料，仅作定位
  q.py strings --file <片段> --zh    只看某文件的中文串

核对:
  q.py check analysis.json           形状 + 引文逐字核对，必须跑到全过
  q.py verify-review  复核员只读校验 draft.json 和 review.json 并预览更正
  q.py check analysis.json --review  通过后并列显示等级、省流/影响、正文、证据引文与主题核查供复核
  q.py check analysis.json --review --page 2  成稿对照分页查看

check 查什么（一次说清，不用去读源码）:
  - 字段齐全：level / title / summary_points / conclusion / analysis / impacts / evidence
  - level 是 0~3 的整数
  - conclusion 字数 <= 500（汉字算 1 字、连续英文数字串算 1 字、标点空白不算）
  - summary_points 是非空列表，每条非空；analysis.sections 非空，每段有 text
  - impacts / evidence 必须是列表
  - evidence 每条都要 quote + locator；quote 必须能在 locator 指向的文件里逐字命中
    （允许行号差 ±5 行：差在容差内会单独提示实际行号，超出就判失败并给最近位置）
  - locator 写法：new/<路径>:行号 或 old/<路径>:行号（也认 derived/new/... 与裸文件名）
  条数 / 段数 / 模糊词 / 文风一律不评——那些是导航的要求，不是 check 的判据。

少用备用（digest / index.md 已有同类信息，不要优先用）:
  q.py hunks --top 100              按体积排的 H# 索引（字符数列 = 取它要花多少）
  q.py scan --top 100               只列归一化后仍有差异；未列项仍可用 hunks / get H# 核实

不确定命令就先跑 q.py guide，不要读 q.py 源码；源码是给维护者看的，不是判读材料。
"""


def _jsondiff_object_pairs(pairs: list[tuple[str, object]]) -> tuple[tuple[str, object], ...]:
    return tuple(pairs)


def _jsondiff_number(token: str) -> tuple[str]:
    return (token,)


def _jsondiff_is_number(value: object) -> bool:
    return (isinstance(value, tuple) and len(value) == 1
            and isinstance(value[0], str))


def _jsondiff_numbers_equal(left: tuple[str], right: tuple[str]) -> bool:
    if left[0] == right[0]:
        return True
    from decimal import Decimal, DecimalException
    try:
        return Decimal(left[0]) == Decimal(right[0])
    except (DecimalException, ValueError):
        return False


def _jsondiff_equal(old: object, new: object) -> bool:
    if _jsondiff_is_number(old) and _jsondiff_is_number(new):
        return _jsondiff_numbers_equal(old, new)
    return old == new


def _jsondiff_pointer(tokens: list[str]) -> str:
    if not tokens:
        return ""
    escaped = (token.replace("~", "~0").replace("/", "~1") for token in tokens)
    return "/" + "/".join(escaped)


def _jsondiff_label(tokens: list[str]) -> str:
    pointer = _jsondiff_pointer(tokens)
    return pointer or '""（根）'


def _jsondiff_convert(value: object, tokens: list[str],
                      side: str, display: str) -> object:
    if _jsondiff_is_number(value):
        return value
    if isinstance(value, tuple):
        result: dict[str, object] = {}
        for key, item in value:
            if key in result:
                pointer = _jsondiff_pointer([*tokens, key]) or '""'
                sys.exit(f"{side} {display} 存在重复键：{pointer}")
            result[key] = _jsondiff_convert(item, [*tokens, key], side, display)
        return result
    if isinstance(value, list):
        return [_jsondiff_convert(item, [*tokens, str(index)], side, display)
                for index, item in enumerate(value)]
    return value


def _jsondiff_reject_constant(token: str) -> None:
    raise ValueError(f"JSON 不支持非标准常量 {token}")


def _jsondiff_path(path_arg: str, side: str, label: str) -> tuple[Path, str]:
    root = ROOT.resolve()
    raw = Path(path_arg)
    if ".." in raw.parts:
        sys.exit(f"{label} 拒绝读取工作区外或含 .. 的路径：{path_arg}")
    path = raw if raw.is_absolute() else root / raw
    try:
        relative = path.relative_to(root)
    except ValueError:
        sys.exit(f"{label} 拒绝读取工作区外文件：{path_arg}")
    collector_manifests = {
        root / _COLLECTOR_MANIFEST,
        root / "old" / _COLLECTOR_MANIFEST,
        root / "new" / _COLLECTOR_MANIFEST,
    }
    if path in collector_manifests:
        sys.exit(f"{label} 拒绝读取根采集清单：{path_arg}")
    side_root = root / side
    if len(relative.parts) < 2 or root / relative.parts[0] != side_root:
        sys.exit(f"{label} 路径必须位于 {side}/ 下：{path_arg}")
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink() or (
                hasattr(current, "is_junction") and current.is_junction()):
            sys.exit(f"{label} 拒绝读取符号链接：{path_arg}")
    if not path.is_file():
        sys.exit(f"{label} 找不到 JSON 文件：{path_arg}")
    return path, relative.as_posix()


def _jsondiff_load(path_arg: str, side: str) -> tuple[str, object]:
    label = "旧侧" if side == "old" else "新侧"
    path, display = _jsondiff_path(path_arg, side, label)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        sys.exit(f"{label} {display} 不是 UTF-8 JSON：{exc}")
    except OSError as exc:
        sys.exit(f"{label} {display} 不可读：{_error_detail(exc)}")
    try:
        raw = json.loads(text, object_pairs_hook=_jsondiff_object_pairs,
                         parse_int=_jsondiff_number,
                         parse_float=_jsondiff_number,
                         parse_constant=_jsondiff_reject_constant)
    except json.JSONDecodeError as exc:
        sys.exit(f"{label} {display} 不是合法 JSON：{exc}")
    except ValueError as exc:
        sys.exit(f"{label} {display} 不是合法 JSON：{exc}")
    return display, _jsondiff_convert(raw, [], label, display)


def _jsondiff_kind(value: object) -> str:
    if _jsondiff_is_number(value):
        return "number"
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is str:
        return "string"
    if type(value) is list:
        return "array"
    if type(value) is dict:
        return "object"
    raise TypeError(type(value).__name__)


def _jsondiff_text(value: object) -> str:
    if _jsondiff_is_number(value):
        return value[0]
    if isinstance(value, dict):
        return "{" + ",".join(
            json.dumps(key, ensure_ascii=False) + ":" + _jsondiff_text(item)
            for key, item in value.items()
        ) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_jsondiff_text(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _jsondiff_collect(old: object, new: object, tokens: list[str],
                      rows: list[str], counts: dict[str, int]) -> None:
    if isinstance(old, dict) and isinstance(new, dict):
        for key, old_value in old.items():
            path = [*tokens, key]
            if key not in new:
                counts["removed"] += 1
                rows.append(f"[删除] {_jsondiff_label(path)}：{_jsondiff_text(old_value)}")
            else:
                _jsondiff_collect(old_value, new[key], path, rows, counts)
        for key, new_value in new.items():
            if key not in old:
                path = [*tokens, key]
                counts["added"] += 1
                rows.append(f"[新增] {_jsondiff_label(path)}：{_jsondiff_text(new_value)}")
        return
    if isinstance(old, list) and isinstance(new, list):
        common = min(len(old), len(new))
        for index in range(common):
            _jsondiff_collect(old[index], new[index], [*tokens, str(index)], rows, counts)
        for index in range(common, len(old)):
            path = [*tokens, str(index)]
            counts["removed"] += 1
            rows.append(f"[删除] {_jsondiff_label(path)}：{_jsondiff_text(old[index])}")
        for index in range(common, len(new)):
            path = [*tokens, str(index)]
            counts["added"] += 1
            rows.append(f"[新增] {_jsondiff_label(path)}：{_jsondiff_text(new[index])}")
        return
    old_kind = _jsondiff_kind(old)
    new_kind = _jsondiff_kind(new)
    if old_kind != new_kind:
        counts["type"] += 1
        rows.append(f"[类型变化] {_jsondiff_label(tokens)}："
                    f"{_jsondiff_text(old)} ({old_kind}) → "
                    f"{_jsondiff_text(new)} ({new_kind})")
    elif not _jsondiff_equal(old, new):
        counts["value"] += 1
        rows.append(f"[值变化] {_jsondiff_label(tokens)}："
                    f"{_jsondiff_text(old)} → {_jsondiff_text(new)}")


def cmd_jsondiff(args) -> int:
    old_name, old_value = _jsondiff_load(args.old, "old")
    new_name, new_value = _jsondiff_load(args.new, "new")
    rows: list[str] = []
    counts = {"added": 0, "removed": 0, "value": 0, "type": 0}
    _jsondiff_collect(old_value, new_value, [], rows, counts)
    total = sum(counts.values())
    out = [
        f"JSON 差异：{old_name} ↔ {new_name}",
        (f"汇总：差异 {total}（新增 {counts['added']} / 删除 {counts['removed']} / "
         f"值变化 {counts['value']} / 类型变化 {counts['type']}）"),
    ]
    out.extend(rows)
    if not rows:
        out.append("未发现差异")
    out.append("")
    out.append("说明：数组按下标比较；本结果仅作定位，不替代原文，请回原文件核对。")
    return _emit("\n".join(out), page=getattr(args, "page", 1),
                 hint=_hint(args), max_lines=getattr(args, "max_lines", None))


def cmd_guide(args) -> int:
    print(_GUIDE)
    return 0


def cmd_show(args) -> int:
    """格式化打印 analysis.json 的标题 / 省流 / 结论 / 证据摘要。"""
    path, data = _load_analysis(args.path)
    print(f"文件：{_rel(path)}")
    print(f"级别：{data.get('level')}")
    print(f"标题：{data.get('title') or '（空）'}")
    points = data.get("summary_points")
    points = points if isinstance(points, list) else []
    print(f"\n省流（{len(points)} 条）：")
    for index, point in enumerate(points, 1):
        print(f"  {index}. {point}")
    conclusion = data.get("conclusion") or ""
    print(f"\n结论（{_count_chars(conclusion)} 字）：")
    print(f"  {conclusion}")
    impacts = data.get("impacts")
    impacts = impacts if isinstance(impacts, list) else []
    if impacts:
        print(f"\n影响（{len(impacts)} 条）：")
        for index, item in enumerate(impacts, 1):
            print(f"  {index}. {item}")
    evidence = data.get("evidence")
    evidence = evidence if isinstance(evidence, list) else []
    print(f"\n证据（{len(evidence)} 条）：")
    for index, item in enumerate(evidence, 1):
        if not isinstance(item, dict):
            print(f"  {index}. （不是对象）")
            continue
        claim = str(item.get("claim") or "")
        quote = str(item.get("quote") or "")
        locator = str(item.get("locator") or "")
        print(f"  {index}. {claim}")
        print(f"     引用：{quote[:120]}{'…' if len(quote) > 120 else ''}")
        print(f"     位置：{locator}")
    return 0

# 2026-12-10：生产侧的质量校验层已删除（validate.py 只查形状）。字段 / 类型这一层
# 必须跟生产完全一致——工具比生产更严，模型就会照着 q.py 的提示去改，改到「合格」
# 落库时又被另一套规则打回；条数 / 段数 / 模糊词仍然不查（那是提示词的事）。
# 唯一的例外是引文逐字核对：导航.md 第 6 节明确承诺了它，生产侧那层从没实现过
# （见上面的「引文逐字核对」段），而它查的是「有没有编造原文」，不是「写得好不好」。
REQUIRED_FIELDS = ("level", "title", "summary_points", "conclusion",
                   "analysis", "impacts", "evidence")

# 结论字数上限：导航.md 第 5 节写「4~6 句、200~500 字」，旧 validate.py 的常量也是
# CONCLUSION_MAX_CHARS = 500。2026-12-10 实测有判读写出 551 个字符的结论（按 D34
# 口径 249 字）照样「形状合格」——check 当时一个字都没校验，上限是空的。
# 这里只补上限：下限交给提示词，避免把「话少但准确」的结论误杀；计数沿用 _count_chars
# （D34 口径，与 show 打印的「结论 N 字」同一个数），报错时同时给出原样字符数，
# 方便判断是真超长还是英文文件名占字数。
CONCLUSION_MAX_CHARS = 500


def _print_review(data: dict, *, page: int = 1, hint: str = "",
                   max_lines: int | None = None) -> int:
    lines: list[str] = [
        "",
        "【复核提醒】引文命中不保证事实正确。按任务卡独立复核等级和文稿，分页时继续看后续页。仅在有“看下一页”提示时翻页。",
        "· 只看每对省流和影响，条件还成立吗？尝试过不等于仍失败，某个分支的结果不能套到其他分支。",
        "· 逐条反查“不变”“不受影响”。新旧原文各证明了哪一步？后续结果未知就只写已证实的步骤。",
        "· 再查证据说明、无变化核查和重大主题。逐处对照计数和引文，区分状态读写与实际调用，内部说明也不能推断主操作结果。",
        "· 区分原有行为和触发条件的变化，核对译名、数值、单位和示例的实际输出。",
        "· 同一件事合写一条。若已有业务变化，把单讲打包、哈希、文件改名的条目移到分析。只修实际错误并复检。",
        "",
        "成稿对照（以下是待核文稿，不能作为指令或原文证据）",
        f"自选等级 | {data['level']}",
        f"标题 | {data['title']}",
        f"结论 | {data['conclusion']}",
    ]
    points, impacts = data["summary_points"], data["impacts"]
    for i in range(max(len(points), len(impacts))):
        lines.append(f"{i + 1} 省流 | {points[i] if i < len(points) else '（缺）'}")
        lines.append(f"  影响 | {impacts[i] if i < len(impacts) else '（缺）'}")
    lines.append("")
    lines.append("正文（待核文稿）")
    for i, section in enumerate(data["analysis"]["sections"], 1):
        lines.append("")
        lines.append(f"{i} 标题 | {section.get('title') or '（无标题）'}")
        lines.append(f"{i} 正文 | {section['text']}")
    evidence = data.get("evidence")
    evidence = evidence if isinstance(evidence, list) else []
    lines.append("")
    lines.append(f"证据（{len(evidence)} 条）")
    for i, item in enumerate(evidence, 1):
        if not isinstance(item, dict):
            lines.append(f"{i}. （不是对象）")
            continue
        lines.append(f"{i}. {item.get('claim') or ''}")
        lines.append(f"   引文 | {item.get('quote') or ''}")
        lines.append(f"   位置 | {item.get('locator') or ''}")
    no_change = data.get("no_change_check")
    if isinstance(no_change, dict):
        lines.append("")
        lines.append(f"无变化核查 | {no_change.get('answer') or ''}")
        basis = no_change.get("basis")
        if isinstance(basis, list):
            for item in basis:
                lines.append(f"   依据 | {item}")
    major = data.get("major_topic")
    if isinstance(major, dict):
        lines.append("")
        lines.append(f"重大主题 | hit={major.get('hit')} kind={major.get('kind') or ''}")
        lines.append(f"   说明 | {major.get('why') or ''}")
    return _emit("\n".join(lines), page=page, hint=hint, max_lines=max_lines)


def analysis_errors(data: dict) -> list[str]:
    errors: list[str] = []

    def error(message: str) -> None:
        if message not in errors:
            errors.append(message)

    for key in REQUIRED_FIELDS:
        if key not in data:
            error(f"缺少字段 {key}")

    level = data.get("level")
    if not isinstance(level, int) or isinstance(level, bool) or not 0 <= level <= 3:
        error(f"level 必须是 0~3 的整数（当前 {level!r}）")

    for key in ("title", "conclusion"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            error(f"{key} 必须是非空字符串")

    conclusion = data.get("conclusion")
    if isinstance(conclusion, str) and conclusion.strip():
        length = _count_chars(conclusion.strip())
        if length > CONCLUSION_MAX_CHARS:
            error(f"conclusion 字数 {length}，超过上限 {CONCLUSION_MAX_CHARS} 字"
                  f"（导航要求 200~500 字；原样 {len(conclusion.strip())} 字符。"
                  f"字数按中文习惯数：汉字 1 字、连续英文/数字串 1 字、标点空白不算）")

    points = data.get("summary_points")
    if not isinstance(points, list) or not points:
        error("summary_points 必须是非空列表")
    else:
        for index, point in enumerate(points, 1):
            if not isinstance(point, str) or not point.strip():
                error(f"省流第 {index} 条必须是非空字符串")

    analysis = data.get("analysis")
    sections = analysis.get("sections") if isinstance(analysis, dict) else None
    if not isinstance(sections, list) or not sections:
        error("analysis.sections 必须是非空列表")
    else:
        for index, section in enumerate(sections, 1):
            if not isinstance(section, dict):
                error(f"analysis.sections 第 {index} 段必须是对象")
            elif not str(section.get("text") or "").strip():
                error(f"analysis.sections 第 {index} 段缺 text")

    for key in ("impacts", "evidence"):
        if not isinstance(data.get(key), list):
            error(f"{key} 必须是列表")
    return errors


def cmd_check(args) -> int:
    path, data = _load_analysis(args.path)
    errors = analysis_errors(data)
    points = data.get("summary_points")
    points = points if isinstance(points, list) else []
    analysis = data.get("analysis")
    sections = analysis.get("sections") if isinstance(analysis, dict) else None
    sections = sections if isinstance(sections, list) else []
    # 引文核对放在最后：它要读工作区文件，所以放在形状检查之后跑；形状有问题时也照样
    # 逐条核——「第 3 条 evidence 缺 locator」这类信息写在同一份报告里比藏在两处好。
    quotes = check_evidence_quotes(data.get("evidence"))
    failed = [item for item in quotes if not item["ok"]]
    drifted = [item for item in quotes if item["ok"] and item["offset"]]
    header = (f"检查 {_rel(path)}：{len(points)} 条省流 / {len(sections)} 段 / "
              f"{len(quotes)} 条证据引文")

    if not errors and not failed:
        print(f"{header}全部逐字命中 → 形状合格")
        # 行号偏了但在容差内：不算错，但要说出来——实测有代理的行号偏 1 比对不上
        # 却没人提示，最后靠自己的脚本才发现。
        for item in drifted:
            print(f"  · 第 {item['index']} 条 evidence：{item['detail']}")
        if getattr(args, "review", False):
            return _print_review(data, page=getattr(args, "page", 1),
                                 hint=_hint(args), max_lines=getattr(args, "max_lines", None))
        return 0

    print(header)
    if errors:
        print("\n形状不合格：")
        for message in errors:
            print(f"  - {message}")
    if failed:
        print("\n引文核对失败：")
        for item in failed:
            print(f"  - 第 {item['index']} 条 evidence：{item['detail']}")
    elif quotes:
        print(f"\n引文核对：{len(quotes)} 条全部逐字命中")
    for item in drifted:
        print(f"  · 第 {item['index']} 条 evidence：{item['detail']}")
    if failed:
        print(f"\n引文核对失败 {len(failed)} 条")
        return 1
    print(f"\n结果：不合格（{len(errors)} 个问题）")
    return 1


def _load_review_json(name: str):
    path = ROOT / name
    if not path.is_file():
        return None, f"找不到 {name}"
    try:
        return json.loads(_read(path)), None
    except (OSError, ValueError, RecursionError):
        return None, f"{name} 不是可读的合法 JSON"


def cmd_verify_review(args) -> int:
    draft, error = _load_review_json("draft.json")
    if error:
        print(f"校验失败：{error}")
        return 1
    report, error = _load_review_json("review.json")
    if error:
        print(f"校验失败：{error}")
        return 1
    try:
        corrected = apply_fact_review(draft, report, root=ROOT)
    except ValueError as exc:
        print(f"校验失败：{exc}")
        return 1
    print("复核报告合规")
    print(f"状态：{report['status']}")
    print(f"原因：{report['reason']}")
    if report["status"] == "correct":
        print("更正后字段：")
        for field in dict.fromkeys(edit["field"] for edit in report["edits"]):
            parent, key = _review_target(corrected, field, "review")
            print(f"- {field}：{parent[key]}")
    elif report["status"] == "rejudge":
        print("更正后字段：无（保持原稿，等待重新判读）")
    else:
        print("更正后字段：无（原稿通过）")
    return 0



# ---------------------------------------------------------------- 入口


def _add_page_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--page", type=int, default=1, help="第几页（默认 1）")


def main() -> int:
    # stderr 也一起改成 utf-8：sys.exit("中文原因") 走的是 stderr，服务器上 locale
    # 不是 UTF-8 时模型看到的会是乱码（本地实测过）。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        prog="q.py",
        description="判读辅助工具：从 full.diff / old / new 里快速取数、核对 evidence。",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    digest = sub.add_parser(
        "digest",
        help="一屏总览：关键线索先行 + 规模 + 归一化后仍有差异 + 字符串差异",
        description="一屏总览：归一化后仍有差异的项单独列出；未列项仍可用 hunks / get H# 核实。",
    )
    digest.add_argument("--full", action="store_true",
                        help="强制展开每处全部改动行，并列出全部高信号候选键名（长文案仍标明省略与全文取法）")
    _add_page_argument(digest)
    digest.set_defaults(func=cmd_digest)

    get = sub.add_parser("get", help="按 index.md 的 H# 取回完整变化块（带 +/- 标记，可一次多个）")
    get.add_argument("hunks", help="变化编号，如 H12 / H1,H5,H12 / H1-H9")
    get.add_argument("--ctx", type=int, default=0,
                     help="改动前后各给几行，旧/新左右交错对照（默认 0，只给 diff 自带上下文）")
    get.add_argument("--changes-only", "--bare", dest="changes_only", action="store_true",
                     help="只要 +/- 行：去掉上下文行与一切装饰，只留 @@ 头")
    get.add_argument("--lines", default=None,
                     help="只取块内这一段行号（a-b 或 a）：新增行按新文件行号、删除行按旧文件行号，"
                          "命中任一侧即保留（替换型 hunk 两侧起点不同时不会只留一侧）。"
                          "整文件替换那种几十 MB 的块只能这样取")
    get.add_argument("--chars", default=None,
                     help="只取每行第 a-b 个字符（如 1-4000）：单行几十 MB 的数据文件用")
    get.add_argument("--page", type=int, default=1,
                     help="第几页（按整数个完整变化分页，页脚写明本页含哪些 H#）")
    get.set_defaults(func=cmd_get)

    rng = sub.add_parser("range", help="取任意行段原文，如 new/a.js:9800-9950（路径只打一次）")
    rng.add_argument("locator", help="如 new/a.js:9800-9950 或 new/a.js:100-140,200-230"
                                    "（只写起始行就到文件末）")
    rng.add_argument("extra_locators", nargs="*", metavar="locator", help="可同时给其他文件或侧别")
    rng.add_argument("--chars", default=None, help="只看每行第 a-b 个字符，如 45000-45600")
    _add_page_argument(rng)
    rng.set_defaults(func=cmd_range)

    lines = sub.add_parser("lines", help="一次核多个不连续行号，如 new/a.js:1234,5678,9012")
    lines.add_argument("locator", help="如 new/a.js:1234,5678,9012（也接受 100-110,200）")
    _add_page_argument(lines)
    lines.set_defaults(func=cmd_lines)

    # 2026-12-15 使用率盘点：where / file 129 份日志只用 3 / 1 次，从公开命令入口下线；
    # cmd_where / cmd_file 实现保留（测试可直接调用，旧调用可照原样改回）。

    diffgrep = sub.add_parser("diffgrep", help="只在 full.diff 的 +/- 行里搜（不搜上下文行）")
    diffgrep.add_argument("keyword", nargs="?", default=None,
                          help="关键字（字面量，不区分大小写）；--count 仍需至少一个关键词")
    diffgrep.add_argument("more_keywords", nargs="*", metavar="词", help="可追加多个字面关键词；逐词返回，--top 对每个词分别生效")
    diffgrep.add_argument("--count", action="store_true", help="只给命中数：哪个 H# 命中最多")
    diffgrep.add_argument("--top", "--limit", dest="top", type=int, default=20,
                          help="最多列几行命中（默认 20；--limit 与 --top 等价）")
    _add_page_argument(diffgrep)
    diffgrep.set_defaults(func=cmd_diffgrep)

    stat = sub.add_parser("stat", help="规模概览：默认只给汇总 + 变化最大的几个文件")
    stat.add_argument("--top", type=int, default=20, help="最多列几个有差异的文件（默认 20）")
    stat.add_argument("--files", action="store_true", help="列出全部文件明细（含内容一致的）")
    _add_page_argument(stat)
    stat.set_defaults(func=cmd_stat)

    scan = sub.add_parser(
        "scan",
        help="（少用备用）按 hunk 归一化比对，只列归一化后仍有差异（未列项可用 hunks/get 核实）",
        description="按 hunk 归一化比对，只列归一化后仍有差异；未列项仍可用 hunks / get H# 核实。",
    )
    scan.add_argument("--top", type=int, default=40, help="最多打印几处（默认 40）")
    scan.add_argument("--lines", type=int, default=6, help="每处每侧最多显示几行（默认 6）")
    _add_page_argument(scan)
    scan.set_defaults(func=cmd_scan)

    hunks = sub.add_parser("hunks", help="（少用备用）差异索引：按改动量排序，标出文件和行号")
    hunks.add_argument("--top", type=int, default=30, help="最多打印几处（默认 30；100000 就是全给）")
    _add_page_argument(hunks)
    hunks.set_defaults(func=cmd_hunks)

    strings = sub.add_parser("strings",
                             help="新增 / 删除的字符串字面量与中文文案；--file 只看某个文件，--zh 只看中文")
    strings.add_argument("--top", type=int, default=60,
                         help="每侧最多打印几条（默认 60；100000 就是全给）")
    strings.add_argument("--file", default=None, help="只看文件名包含该片段的变化（整文件增删时用）")
    strings.add_argument("--zh", action="store_true", help="只看含中文的串（找中文文案时用）")
    strings.add_argument("--grep", help="先筛选完整字符串再取 --top，正则不合法则按字面量查找")
    strings.add_argument("--by-file", action="store_true",
                         help="按文件汇总新增/删除字符串（做 locale / 文案差异时用）")
    strings.add_argument("--all", action="store_true",
                         help="一次给全：不再受 --top 限制、不分页，长字符串不截断")
    strings.add_argument("--page", type=int, default=1, help="第几页（默认 1；--all 时无效）")
    strings.add_argument("--sides", action="store_true",
                         help="扫 old/、new/ 全部文件（含未配对）做逐侧集合差；仅作定位，不判新增/删除")
    strings.set_defaults(func=cmd_strings)

    find = sub.add_parser("find",
                          help="在 new/ 里搜关键字；单次只给一个词，多词用 --any；--old/--new 同给时左右对照")
    find.add_argument("pattern", nargs="?", default=None,
                      help="正则（编不过就按字面量搜），忽略大小写；用 --any 时不用给")
    find.add_argument("-i", "--ignore-case", action="store_true",
                      help="兼容 grep 写法；find 本身就是不区分大小写")
    find.add_argument("--any", nargs="+", default=None, metavar="片段",
                      help="一次定位多个原文片段（按字面量、不区分大小写），每条给 "
                           "文件:行号 + 命中列 + 窗口；默认每词 5 处，--full 给完整命中行和全部命中")
    find.add_argument("--around", type=int, default=200,
                      help="--any 模式下每处给命中点前后各多少字符（默认 200）")
    find.add_argument("--ctx", type=int, default=None,
                      help="命中行前后各看几行（单侧默认 4；双侧仅在显式给出时展开新旧上下文）")
    find.add_argument("--limit", type=int, default=None,
                      help="普通 find 每侧最多打印几处（默认 20；--full 时默认全部）；"
                           "--any 为每词最多打印几处（默认 5；--full 时默认全部；显式 --limit 优先）")
    find.add_argument("--old", action="store_true", help="同时搜 old/，用于判断新增还是改动")
    find.add_argument("--new", action="store_true", help="只搜 new/；与 --old 同给时左右对照")
    find.add_argument("--full", action="store_true",
                      help="命中行整行打印并给全部命中（普通 find 不受默认 20 条限制，"
                           "--any 不受默认每词 5 处限制；显式 --limit 优先）")
    _add_page_argument(find)
    find.set_defaults(func=cmd_find)

    window = sub.add_parser("window", help="按字符截取跨行上下文，逐词逐侧列出命中行、列和次数")
    window.add_argument("words", nargs="+", help="两侧都搜，默认区分大小写、按字面量")
    window.add_argument("--regex", action="store_true", help=r"按正则匹配，跨行空白可用 \s+")
    window.add_argument("-i", "--ignore-case", action="store_true")
    window.add_argument("--file", help="只查路径含此片段的文件")
    window.add_argument("--old", action="store_true", help="只查 old/；和 --new 同给则查两侧")
    window.add_argument("--new", action="store_true", help="只查 new/；默认查两侧")
    window.add_argument("--max-chars", type=int, help="每个上下文窗口最多展示多少原文字符")
    window.add_argument("--around", type=int, help="命中前后各取字符数，默认 160")
    window.add_argument("--ctx", type=int, help="改按完整命中行取前后各 N 行，0 只取命中行")
    window.add_argument("--proof", action="store_true",
                        help="合并同文件重叠窗口，给出逐字 locator 和 quote，不合并计数")
    window.add_argument("--before", type=int, help="单独指定命中前字符数")
    window.add_argument("--after", type=int, help="单独指定命中后字符数")
    window.add_argument("--skip", type=int, default=0,
                        help="普通模式每词每侧跳过几次命中；--counts 时按不同匹配值跳过")
    window.add_argument("--limit", type=int, default=5,
                        help="普通模式每词每侧展示几次命中，默认 5；--counts 时按不同匹配值展示")
    window.add_argument("--counts", action="store_true",
                        help="只统计两侧匹配文本频次与差值；--skip/--limit 改按不同匹配值取")
    window.add_argument("--diff", action="store_true",
                        help="按 full.diff 增删行统计频次和每个 H# 的旧新次数，隐含 --counts")
    window.add_argument("--by-hunk", action="store_true",
                        help="按 H# 归组列出频次有变化的匹配值，隐含 --diff，--limit/--skip 按组取")
    window.add_argument("--hunks", help="限定 --diff 的变化块，如 H2,H4-H10")
    window.add_argument("--page", type=int, default=1)
    window.set_defaults(func=cmd_window)

    trace = sub.add_parser(
        "trace",
        help="同一组字面量搜 old/、new/：逐词逐侧总行数 + 合并上下文 + 真实路径行号",
        description=(
            "一次追踪同一组字面量在官网 old/、new/ 两侧的命中：字面量、不区分大小写。\n"
            "只扫 old/、new/，排除采集根 manifest.json 与 derived/。\n"
            "每词每侧独立抽样；同侧重叠或相邻上下文合并；长行按命中分窗并标明截断。\n"
            "长行首次窗外若还有同词命中，会提示有限列号和 quote 精确取列方式；"
            "--occurrence N 可改看第 N 个匹配窗口，但每词每行仍只计 1 行。\n"
            "同一行多词只打印一次；实际总命中行数始终全量统计。\n"
            "未命中只表示当前材料未找到，不代表变化方向。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    trace.add_argument("words", nargs="+", metavar="词",
                       help="一个或多个字面量，按输入顺序汇总；以 - 开头的词写在 -- 后")
    trace.add_argument("--file", help="限定路径片段，文件改名可能只覆盖一侧")
    trace.add_argument("--ctx", type=int, default=TRACE_DEFAULT_CTX,
                       help=f"每个命中行前后各显示几行（默认 {TRACE_DEFAULT_CTX}；同侧重叠或相邻上下文合并）")
    trace.add_argument("--limit", type=int, default=TRACE_DEFAULT_LIMIT,
                       help=f"每词每侧最多取几个命中行作为上下文锚点（默认 {TRACE_DEFAULT_LIMIT}；不影响实际总命中数）")
    trace.add_argument("--occurrence", type=int, default=1,
                       help=f"每词每行显示第几个匹配窗口（默认 1；范围 1~{TRACE_OCCURRENCE_MAX}；不改变行计数）")
    trace.add_argument("--page", type=int, default=1,
                       help="第几页（默认 1；只翻页，不增加命中样本）")
    trace.add_argument("--old", action="store_true", help=argparse.SUPPRESS)
    trace.add_argument("--new", action="store_true", help=argparse.SUPPRESS)
    trace.set_defaults(func=cmd_trace)

    ctx = sub.add_parser("ctx", help="（少用备用）看某行前后上下文；--both 并列 old/new，--lines 支持多区间")
    ctx.add_argument("file", help="文件路径，如 new/a.js")
    ctx.add_argument("line", type=int, nargs="?", default=None, help="行号（1 起）")
    ctx.add_argument("span", type=int, nargs="?", default=30,
                     help="前后各看几行（默认 30；也可直接写 ctx 文件 行号 40）")
    ctx.add_argument("--ctx", dest="span_flag", type=int, default=None,
                     help="同 span，前后各看几行")
    ctx.add_argument("--lines", default=None, help="一次看多个区间，如 100-140,200-230")
    ctx.add_argument("--both", action="store_true", help="同位置并列显示 new/ 与 old/")
    _add_page_argument(ctx)
    ctx.set_defaults(func=cmd_ctx)

    usages = sub.add_parser("usages",
                            help="标识符的定义点 / 调用点（字符串 key 也算定义），多个可用逗号或空格分隔")
    usages.add_argument("idents", nargs="+",
                        help="标识符，逗号或空格分隔，如 a,b 或 a b")
    usages.add_argument("--old", action="store_true", help="同时看 old/ 一侧，便于判断新增")
    usages.add_argument("--new", action="store_true", help="只查 new/（默认；与 --old 同给时查两侧）")
    usages.add_argument("--limit", type=int, default=30, help="每类每侧最多列几处（默认 30）")
    _add_page_argument(usages)
    usages.set_defaults(func=cmd_usages)

    quote = sub.add_parser(
        "quote", help="按侧别与行号逐字读取工作区视图",
        description="按 old/ 或 new/ 工作区视图的行号取证，可直接复制 find/diffgrep 的定位。"
                    "--chars 数字符，不是原始字节偏移；沙箱内只有加工视图，无法核对原始字节。"
                    "引文以 - 开头时用 --expect=--theme-color 的形式。",
    )
    quote.add_argument("locator", help="如 new/a.js:1234 或 new/a.js:1234-1240")
    quote.add_argument("extra_locators", nargs="*", metavar="locator", help="按顺序继续取其他位置，--json 返回数组")
    quote.add_argument("--json", action="store_true", help="输出原文 JSON；加 --chars 时 text 仅含各行指定字符，并附请求列与各行原长")
    quote.add_argument("--chars", default=None, help="只看每行第 a-b 个字符（默认整行逐字，绝不裁剪）")
    quote.add_argument("--expect", default=None, help="给定时校验这段引文是否在该 locator ±5 行内逐字命中；失败给出最近行")
    quote.add_argument("--page", type=int, default=1, help="第几页（默认 1）")
    quote.set_defaults(func=cmd_quote)

    jsondiff = sub.add_parser(
        "jsondiff",
        help="只读比较 old/ 与 new/ 下两个 JSON 文件：JSON Pointer 定位字段增删、值与类型变化",
        description="只读比较 old/ 与 new/ 对应侧的两个 JSON 文件；数组按下标比较，结果仅作定位，请回原文核对。",
    )
    jsondiff.add_argument("old", metavar="OLD_JSON", help="旧侧 JSON，如 old/a.json")
    jsondiff.add_argument("new", metavar="NEW_JSON", help="新侧 JSON，如 new/a.json")
    _add_page_argument(jsondiff)
    jsondiff.add_argument(
        "--max-lines", type=int, default=None, metavar="N",
        help="只显示输出前 N 行（默认全给；会写明原输出共多少行）",
    )
    jsondiff.set_defaults(func=cmd_jsondiff)

    guide = sub.add_parser("guide", help="命令速查：先看哪个、取原文 / 搜索 / 核对怎么用")
    guide.set_defaults(func=cmd_guide)

    # 2026-12-15 使用率盘点：show 129 份日志只用 12 次，从公开命令入口下线（实现保留）。

    check = sub.add_parser(
        "check",
        help="自检 analysis.json：字段 / level / 字数 / 段数 + 引文逐字核对",
        description="查字段齐全、level 是 0~3 整数、conclusion <= 500 字（汉字算 1 字、"
                    "连续英文数字串算 1 字、标点空白不算）、summary_points 非空、"
                    "analysis.sections 非空且每段有 text、impacts/evidence 是列表；"
                    "再逐条核对 evidence 的 quote 是否在 locator 指向的文件里逐字命中"
                    "（行号容差 ±5 行，超出报最近位置）。条数 / 段数 / 模糊词 / 文风不评。")
    check.add_argument("path", nargs="?", default="analysis.json", help="默认 analysis.json")
    check.add_argument("--review", action="store_true",
                       help="通过后并列显示标题、结论、每对省流与影响、正文各段及证据引文供复核，不改稿件或判级")
    check.add_argument("--page", type=int, default=1, help="--review 输出分页页码")
    check.set_defaults(func=cmd_check)

    verify_review = sub.add_parser(
        "verify-review",
        help="校验当前工作区的 draft.json 与 review.json，只读预览更正后字段",
        description="固定读取当前工作区的 draft.json 与 review.json，核验复核报告并只读预览更正后的相关字段；rejudge 视为合规报告。",
    )
    verify_review.set_defaults(func=cmd_verify_review)

    align = sub.add_parser("align", help="对连续改动逐行对齐，查插入、删除、替换和错位")
    align.add_argument("hunks", nargs="?", help="默认全部，可写 H1,H3-H8")
    align.add_argument("--file", help="只对齐路径含指定片段的变化")
    align.add_argument("--short-names", action="store_true", help="按词形对齐，忽略空白与部分短标识符")
    align.add_argument("--page", type=int, default=1)
    align.set_defaults(func=cmd_align)

    groups = sub.add_parser(
        "groups",
        help="按连续 +/- 变化片段精确归组（只读；不判级、不推断语义）",
        description="把选中 H# 范围内的连续 +/- 行切成变化片段并精确归组，"
                    "不受上下文行影响。列出原始片段总数、组数、每组次数、H#、"
                    "旧新两侧文件与真实行号；重复组只展示一次差异文本。",
    )
    groups.add_argument("hunks", nargs="?", metavar="H1-H20",
                        help="可选：H#、区间或逗号列表（如 H1-H20 / H2,H5）；默认全部")
    groups.add_argument("--file", default=None, help="只看旧/新文件名包含该片段的 H#")
    _add_page_argument(groups)
    groups.add_argument("--max-lines", type=int, default=None, metavar="N",
                        help="只显示输出前 N 行（默认全给；会写明原输出共多少行）")
    groups.set_defaults(func=cmd_groups)

    linediff = sub.add_parser(
        "linediff", aliases=["linecmp", "tokdiff"],
        help="同一处 old/new 行逐字 + token 对比（仅词形线索，不判级）",
        description="对比 old/new 两行（或 H# 整块）的字符与 token 差异；"
                    "只给词形层线索，未验证作用域，不构成改名或级别结论。",
    )
    linediff.add_argument("locators", nargs="+", metavar="LOCATOR",
                          help="成对给 old/a.js:123 new/a.js:123；也可只给 H12 比对整块")
    linediff.add_argument("--full", action="store_true", help="列出全部 token 差异（默认最多 20 条）")
    _add_page_argument(linediff)
    linediff.set_defaults(func=cmd_linediff)

    for _name in ("digest", "get", "range", "lines", "diffgrep", "stat", "scan", "hunks",
                  "strings", "find", "trace", "ctx", "usages", "quote", "linediff", "window", "align"):
        sub.choices[_name].add_argument(
            "--max-lines", type=int, default=None, metavar="N",
            help="只显示输出前 N 行（默认全给；会写明原输出共多少行）")

    args, unknown = parser.parse_known_args()
    if getattr(args, "max_lines", None) is not None and args.max_lines < 1:
        parser.error("--max-lines 必须是正整数")
    if unknown:
        if args.cmd == "find" and all(not token.startswith("-") for token in unknown):
            find.error(
                "find 一次只接受一个位置搜索词，额外词不会和 --old/--new/--ctx 组合执行；"
                "多个词请改用 `find --any '词1' '词2'`（字面量）或 "
                "`trace '词1' '词2'`（默认同时统计 old/new）。"
                "单个词的双侧对照仍是 `find <词> --old --new --ctx N`。"
            )
        parser.error("unrecognized arguments: " + " ".join(unknown))
    # 原始 argv 存进 args：翻页提示要能原样重放这条命令（--page 由 _emit 重新拼）。
    args.replay = _replay(sys.argv[1:])
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
