"""两份观测的逐字段对比：把差异分成「预期内」「不稳定」「真差异」三类。

分类不靠人猜：先让同一版代码跑两遍（自检），跑出来的差异就是这套环境里的不稳定项，
比两版时按同一份清单忽略。清单是算出来的，不是写死的——写死的清单一旦漏项，就会把
真差异当噪声静默掉。
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

# 这次改动本身就要加的东西：口径指纹写进基线 meta。除它之外任何差异都要能解释。
EXPECTED_PREFIXES = ("baseline.meta.compare_contract",)

# 多轮观测把每轮包在 rounds[i] 下面；预期前缀按「轮内路径」匹配。
_ROUND = re.compile(r"^rounds\[\d+\]\.")


def strip_round(path: str) -> str:
    return _ROUND.sub("", path)


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(value, dict):
        if not value:
            out[prefix] = {}
        for key, item in value.items():
            child = str(key) if not prefix else prefix + "." + str(key)
            out.update(flatten(item, child))
        return out
    if isinstance(value, list):
        if not value:
            out[prefix] = []
        for index, item in enumerate(value):
            out.update(flatten(item, prefix + "[" + str(index) + "]"))
        return out
    out[prefix] = value
    return out


def leaves(value: Any) -> dict[str, Any]:
    return flatten(value)


def compare(left: Any, right: Any) -> list[dict[str, Any]]:
    a, b = flatten(left), flatten(right)
    rows: list[dict[str, Any]] = []
    for path in sorted(set(a) | set(b)):
        if path in a and path in b and a[path] == b[path]:
            continue
        rows.append({"path": path,
                     "left": a.get(path, "<缺失>"),
                     "right": b.get(path, "<缺失>")})
    return rows


def volatile_paths(first: Any, second: Any) -> list[str]:
    """同一版代码跑两遍的差异 = 这套环境里的不稳定项。"""
    return [row["path"] for row in compare(first, second)]


def classify(rows: Iterable[dict[str, Any]], *, volatile: Iterable[str] = (),
             expected: Iterable[str] = EXPECTED_PREFIXES) -> dict[str, list[dict[str, Any]]]:
    volatile_set = set(volatile)
    prefixes = tuple(expected)
    out: dict[str, list[dict[str, Any]]] = {"real": [], "expected": [], "volatile": []}
    for row in rows:
        path = str(row["path"])
        inner = strip_round(path)
        if path in volatile_set:
            out["volatile"].append(row)
        elif any(inner == prefix or inner.startswith(prefix) for prefix in prefixes):
            out["expected"].append(row)
        else:
            out["real"].append(row)
    return out


def brief(value: Any, limit: int = 120) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"
