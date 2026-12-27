"""JSON 读盘 / 解析的唯一口径：读不出来、不是对象，一律由调用方给的兜底值接住。

为什么要单独一个模块（2026-12-05 收口）：
    「read_text → json.loads → 不是 dict 就兜底」这段原本在 evidence / run /
    ledger / store / compare 里各写了一份，吞哪些异常、兜底成 {} 还是 None
    全靠各自记。收口后只有这里决定「怎么吞」，调用方只负责说清楚
    「读失败算什么」——兜底值不同是有意的，不许在这里统一掉：
      * 证据 / 告警状态读坏 → 当空对象（{}），主流程继续；
      * 基线 / 任务状态读坏 → 返回 None（要能和「合法的空对象」区分开）。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, overload


def parse_json_object(raw: object, default: dict[str, Any] | None = None
                      ) -> dict[str, Any] | None:
    """把一段 JSON 文本解析成对象；解析不出来 / 不是对象一律返回 default。

    raw 已经是 dict 时原样返回（数据库列有时会被上游直接塞成对象）。
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return data if isinstance(data, dict) else default


def parse_json_array(raw: object, default: list[Any] | None = None
                     ) -> list[Any] | None:
    """把一段 JSON 文本解析成数组；解析不出来 / 不是数组一律返回 default。

    raw 已经是 list 时原样返回（数据库列有时会被上游直接塞成对象）。
    """
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return data if isinstance(data, list) else default


@overload
def read_json_object(path: str | Path, default: dict[str, Any]) -> dict[str, Any]:
    ...


@overload
def read_json_object(path: str | Path, default: None = None) -> dict[str, Any] | None:
    ...


def read_json_object(path: str | Path, default: dict[str, Any] | None = None
                     ) -> dict[str, Any] | None:
    """读一个 JSON 对象文件；文件不在 / 坏了 / 不是对象一律返回 default。

    OSError（不在、没权限）与 ValueError（坏 JSON、编码不对）一起兜：
    这几处调用方都要求「坏状态文件不许带崩整轮」。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return default
    return parse_json_object(text, default)


def iter_json_lines(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """逐条解析 JSONL；保留 strip 和 splitlines 对 Unicode 分行/空白的口径。"""
    for chunk in lines:
        for line in chunk.splitlines():
            item = parse_json_object(line.strip(), None)
            if item is not None:
                yield item


def parse_json_lines(text: str) -> list[dict[str, Any]]:
    """JSONL 文本 → 行列表，坏行跳过（账本是解释材料，不能因为它报错）。"""
    return list(iter_json_lines((str(text),)))


def read_json_lines(path: str | Path) -> list[dict[str, Any]]:
    """读 JSONL 文件，坏行跳过。

    只兜 OSError：文件不在就当没有；单行坏 JSON 靠 parse_json_object 跳过。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        # ValueError 覆盖 UnicodeDecodeError：账本非原子追加被中断时会留下残缺
        # UTF-8，日报不能因为读一行坏字节就整份崩掉（与 read_json_object 同口径）。
        return []
    return parse_json_lines(text)
