"""判读共用的取值、短文案与延迟导入助手。"""

from __future__ import annotations

import re
from typing import Any


def get_field(obj: Any, key: str, default: Any = None) -> Any:
    """按字段读 outcome / decision：dict 或带同名属性的对象都能读。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _clip(text: str, limit: int = 120) -> str:
    """压成一行并截断（展示 / 日志用）；超长补省略号。"""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _dedup_strings(values: Any) -> list[str]:
    """去空白、去重、保序（只保留非空字符串）。"""
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def judge_module() -> Any:
    """调用时拿公共入口 judge：既让 mock.patch.object(judge, X) 生效，也避开循环导入。

    子模块如果在模块级 from . import judge，任何子模块被单独 import 时都会撞上
    「judge 正在初始化、本模块还没定义完」的循环导入；放进函数里就没有这条依赖边。
    """
    from . import judge as entry
    return entry
