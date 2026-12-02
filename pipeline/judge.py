"""唯一的 AI 终审骨架：完整证据包 -> 提示词 -> 固定 JSON -> 多片合并。

口径（2026-12-01）：
    - D0-1：有变化绝不允许漏报。交给 AI 的 signals 一条都不能少；
            超长时不丢信号，只按重要度切片，并留下截断 / 切片痕迹。
    - D0-2：说不清变了什么就不许发布。每条结论都要能指向逐字 quote + locator。
    - D1 / D5：规则只做内部初判；AI 是终审，也是唯一对外内容的作者。
    - D27：AI 必须回答「这轮真的没有变化吗？依据是什么？」。
    - D34 / D35：省流 1~20 条、每条 10~30 字；详细分析不设字数硬限；
                 输出由纯代码校验器（validate.py）按逐字引文检查。
    - D42：规则初判 1/2 级时逐条复核重大主题，涉及则升 3 级。

依赖方向：本模块只依赖 rules / compare 的纯数据、config 的网关配置、validate 的纯代码
校验与 store 的事件落库，**不 import publish / notify**。唯一网络出口是 `_call_gateway()`：
POST AI 网关 的 Anthropic Messages 接口，失败分类 + 有限重试，异常 / 日志里不带 token（D30）。
"""

from __future__ import annotations

import copy
import http.client
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable

from . import compare, config, levels, rules, store, validate

logger = logging.getLogger(__name__)

# 单个证据包（序列化后）的字符上限。超过就按重要度切片，不静默截断。
# 测试可以直接改这个模块级常量来构造超限场景。
PACKAGE_MAX_CHARS = 400_000
# 单次判读提示词的 token 预算。只看字符数是不够的：中文约 1 token/字，十几万字符的
# 中文证据包已经超过常见上下文；网关回 4xx 又不重试，事件就永远卡在「待解读」= 漏报。
# 这里按「CJK 1 字 1 token、其余 4 字符 1 token」估算，留出输出与模板的余量。
PROMPT_TOKEN_BUDGET = 96_000
# 切片数上限。真的超过时把余下各片合并进最后一片，并写入 truncation 痕迹：
# 「所有信号都在包里」优先于「每片都不超长」。
MAX_BATCHES = 20
# 单条文本的上限。超长只截这一条，不减少条目数；截断会记进 package["truncated"]。
TEXT_ENTRY_MAX_CHARS = 8_000

# 网关请求参数。max_tokens 是输出上限，证据包再大也不会挤压答案。
_MAX_TOKENS = 8000
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# 重试退避基数（秒）：第 N 次失败后等 N * 基数再试。
_RETRY_BACKOFF_SECONDS = 1.0

# answer 的固定字段（CONTEXT 第 4 节）。缺一个都不合格，不做补默认值的宽容。
ANSWER_FIELDS = (
    "level",
    "summary_points",
    "analysis",
    "impact",
    "advice",
    "evidence",
    "no_change_check",
    "major_topic",
)

# 用户可见的变化类型。判定「visible_changes / tech_only」时只按信号种类和信号里
# 已经抽取出来的原文，不重新写一套采集规则。
_VISIBLE_KINDS = frozenset({
    "page_text",
    "new_page",
    "gone_page",
    "frontend_visible",
    "banner",
    "release",
    "app_version",
    "desktop_release",
    "catalog_change",
    "model_version_change",
})

# 可能属于「纯技术变化」的信号类型；具体还要看单条信号的证明字段（D29）。
# asset_content 不在此列：文件内容真的变了（哪怕只是英文文案 / CSS / JS 逻辑，
# 没抽到中文）就是内容变化，至少 1 级，不能给 AI「纯技术变化、判 0 级」的借口。
_TECH_KINDS = frozenset({"asset_url", "page_html"})

# 提示词里的输出模板。字段必须与 CONTEXT 第 4 节完全一致。
_ANSWER_TEMPLATE = """{
  "level": 0,
  "summary_points": ["10~30 字一条，1~20 条"],
  "analysis": {"sections": [{"title": "主题", "text": "详细分析"}]},
  "impact": "影响",
  "advice": "建议",
  "evidence": [{"claim": "结论", "quote": "逐字原文", "locator": "texts 中的键"}],
  "no_change_check": {"answer": "这轮真的没有变化吗？依据是什么？", "basis": ["texts 中的键"]},
  "major_topic": {"hit": false, "kind": "none", "why": "逐条复核依据"}
}"""

class JudgeError(Exception):
    """判读失败：没有可用的 chat、网关调用失败，或没有可合并的结果。"""


class JudgeParseError(JudgeError):
    """AI 输出的不是合格固定 JSON。"""


class JudgeGatewayError(JudgeError):
    """判读网关调用失败：带「试了几次、最后什么错」，供 run.py 写状态（D30）。"""

    def __init__(self, reason: str, *, attempts: int, last_error: str,
                 retryable: bool, status: int = 0) -> None:
        self.attempts = int(attempts)
        self.last_error = last_error
        self.retryable = bool(retryable)
        self.status = int(status)
        super().__init__(f"判读网关调用失败（尝试 {self.attempts} 次）：{reason}")


# ---------------------------------------------------------------- 证据包


def build_package(outcome: Any, decision: dict) -> dict:
    """把一轮比对结果组装成 AI 看到的完整证据包。

    outcome 可以是 compare.Outcome，也可以是同名字段的 dict（测试用）。
    signals 原样复制、一条不删；texts 为每条信号提供可逐字核对的原文片段。
    """
    signals = copy.deepcopy(list(_get(outcome, "signals") or []))
    # sensitive_text 必须留给 validate 的 D42 复核：它含全量差异，删掉后校验器
    # 只能看前 20 行，第 21 行以后才出现的价格 / 限流会绕过闸门。
    # 它不进提示词——_build_batch 组装提示词副本时再剥离，避免重复撑大证据包。
    texts, truncated = _collect_texts(enumerate(signals))
    return {
        "task_id": str(_get(outcome, "task_id") or ""),
        "source": str(_get(outcome, "source") or ""),
        "complete": bool(_get(outcome, "complete", False)),
        "signals": signals,
        "texts": texts,
        "rule": _normalize_rule(decision),
        "visible_changes": _visible_changes(signals),
        "tech_only": _tech_only(signals),
        # complete=false 时 AI 必须写清「缺了什么」；没有这些明细它只能瞎猜（D24/D27）。
        "incomplete": _incomplete_results(outcome),
        "notes": _outcome_notes(outcome),
        "truncated": truncated,
    }


def _incomplete_results(outcome: Any) -> list[dict]:
    results = _get(outcome, "results", []) or []
    out: list[dict] = []
    for result in results:
        status = str(_get(result, "status", ""))
        if status not in compare.INCOMPLETE_STATUSES:
            continue
        out.append({
            "key": str(_get(result, "key", "")),
            "status": status,
            "detail": str(_get(result, "detail", "")),
        })
    return out


def _outcome_notes(outcome: Any) -> list[str]:
    return [str(item) for item in (_get(outcome, "notes", []) or [])]


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _normalize_rule(decision: Any) -> dict:
    reasons = _get(decision, "reasons", []) or []
    by_level = _get(decision, "by_level", {}) or {}
    try:
        normalized_by_level = {int(k): int(v) for k, v in dict(by_level).items()}
    except (TypeError, ValueError):
        # 规则引擎的返回值一定是 int 键；手工构造的异常输入不在这里猜。
        normalized_by_level = {}
    return {
        "level": int(_get(decision, "level", 0) or 0),
        "reasons": [str(item) for item in reasons],
        "by_level": normalized_by_level,
    }


def _collect_texts(
        items: Iterable[tuple[int, dict]]) -> tuple[dict[str, str], list[dict]]:
    """按 (全局信号序号, 信号) 生成 texts；单条超长只截该条，切片时序号指向原包。"""
    texts: dict[str, str] = {}
    truncated: list[dict] = []
    for index, signal in items:
        for locator, value in _signal_texts(signal, index).items():
            text = str(value)
            if len(text) > TEXT_ENTRY_MAX_CHARS:
                truncated.append({
                    "locator": locator,
                    "kept_chars": TEXT_ENTRY_MAX_CHARS,
                    "original_chars": len(text),
                })
                text = text[:TEXT_ENTRY_MAX_CHARS]
            texts[locator] = text
    return texts, truncated


def _signal_texts(signal: dict, index: int) -> dict[str, str]:
    """一条信号 -> {locator: 原文片段}。

    locator 里带 signal 序号，保证不同信号即使指向同一个页面也不会互相覆盖；
    页面正文同时给「整段」和「按行」两种粒度：
      - signal:0 page:<url>             整段新正文（可引多行）
      - signal:0 page:<url> 第 12 行    第 12 行原文（可引行级证据）
      - signal:0 page:<url> 旧 第 12 行 改动前第 12 行原文
    """
    out: dict[str, str] = {}
    prefix = f"signal:{index}"
    kind = str(signal.get("kind") or "")
    page = str(signal.get("page") or "")
    asset = str(signal.get("asset") or "")

    if kind == "page_text":
        before = _as_text(signal.get("before"))
        after = _as_text(signal.get("after"))
        if after:
            out[f"{prefix} page:{page}"] = after
        if before:
            out[f"{prefix} page:{page} 旧"] = before
        _add_numbered_lines(out, f"{prefix} page:{page}", after, old=False)
        _add_numbered_lines(out, f"{prefix} page:{page}", before, old=True)
        # 整段原文缺失时才退回逐行列表，避免同一内容出现两份不同粒度的重复。
        if not after:
            _add_list_lines(out, f"{prefix} 新增", signal.get("added_lines"))
        if not before:
            _add_list_lines(out, f"{prefix} 删除", signal.get("removed_lines"))
    else:
        _add_text(out, f"{prefix} 旧值", signal.get("before"))
        _add_text(out, f"{prefix} 新值", signal.get("after"))

    # frontend_visible / banner 的逐条文案；其它信号的 added / removed 也照收。
    for key, label in (("added", "新增"), ("removed", "移除")):
        _add_list_lines(out, f"{prefix} {label}", signal.get(key), unit="条")

    # 逐行差异字段（page_text 正常情况下已由整段正文覆盖）。
    if kind != "page_text":
        _add_list_lines(out, f"{prefix} 新增", signal.get("added_lines"))
        _add_list_lines(out, f"{prefix} 删除", signal.get("removed_lines"))

    _add_text(out, f"{prefix} 说明", signal.get("detail"))
    _add_text(out, f"{prefix} 下载链接", signal.get("download_url"))
    _add_text(out, f"{prefix} 版本", signal.get("version"))
    _add_text(out, f"{prefix} 平台", signal.get("platform"))
    if kind != "page_text":
        _add_text(out, f"{prefix} 页面", page)
    _add_text(out, f"{prefix} 资源", asset)
    return out


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _add_text(out: dict[str, str], locator: str, value: Any) -> None:
    if isinstance(value, str) and value.strip():
        out[locator] = value


def _add_numbered_lines(out: dict[str, str], prefix: str, text: str, *, old: bool) -> None:
    if not text:
        return
    for line_number, line in enumerate(text.split("\n"), 1):
        line = line.strip()
        if not line:
            continue
        suffix = " 旧" if old else ""
        out[f"{prefix}{suffix} 第 {line_number} 行"] = line


def _add_list_lines(out: dict[str, str], prefix: str, values: Any, *,
                    unit: str = "行") -> None:
    if not isinstance(values, list):
        return
    for index, item in enumerate(values, 1):
        if isinstance(item, str) and item.strip():
            out[f"{prefix} 第 {index} {unit}"] = item.strip()


# ---------------------------------------------------------------- 可见变化 / 纯技术


def _visible_changes(signals: list[dict]) -> list[str]:
    """用户可见变化的一句话摘要（价格 / 文案 / 字段 / 模型名）。"""
    changes: list[str] = []
    for signal in signals:
        summary = _visible_summary(signal)
        if summary and summary not in changes:
            changes.append(summary)
    return changes


def _visible_summary(signal: dict) -> str:
    kind = str(signal.get("kind") or "")
    if kind not in _VISIBLE_KINDS:
        return ""
    page = str(signal.get("page") or "")
    asset = str(signal.get("asset") or "")
    if kind == "new_page":
        return "新增页面：" + page
    if kind == "gone_page":
        return "页面消失：" + page
    if kind == "desktop_release":
        download = str(signal.get("download_url") or "")
        return ("DSH 桌面客户端发布：" + _clip(str(signal.get("detail") or ""))
                + (f"，官方下载：{download}" if download else ""))

    blob = rules.changed_blob(signal)
    sensitive = rules.has_sensitive(blob)
    suffix = "（涉及" + "、".join(sensitive) + "）" if sensitive else ""

    if kind == "page_text":
        detail = (_delta_text(signal, "added_lines", "removed_lines", "删除")
                  or _clip(blob))
        return f"{page} 正文变化：{detail}{suffix}"
    if kind in ("frontend_visible", "banner"):
        prefix = (f"{asset} 用户可见文案变化："
                  if kind == "frontend_visible" else "Platform 公告变化：")
        delta = _delta_text(signal, "added", "removed", "移除") or "有用户可见文案变化"
        return prefix + delta + suffix
    detail = _clip(str(signal.get("detail") or "")) or _clip(blob) or "发生变化"
    return detail + suffix


def _delta_text(signal: dict, added_key: str, removed_key: str,
                removed_word: str) -> str:
    added = _first_text(signal.get(added_key))
    removed = _first_text(signal.get(removed_key))
    parts: list[str] = []
    if added:
        parts.append("新增「" + _clip(added) + "」")
    if removed:
        parts.append(removed_word + "「" + _clip(removed) + "」")
    return "，".join(parts)


def _first_text(values: Any) -> str:
    if not isinstance(values, list):
        return ""
    for item in values:
        if isinstance(item, str) and item.strip():
            return item.strip()
    return ""


def _clip(text: str, limit: int = 120) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _tech_only(signals: list[dict]) -> bool:
    """只有被证明过的技术变化时才算 tech_only（D29 / D35）。

    保守口径：文件名变了但内容没核对、页面结构变了但正文没比，都不算
    「只有技术变化」——那可能藏着用户可见改动，不能给 AI 一个可以判 0 级的借口。
    """
    if not signals:
        return False
    for signal in signals:
        kind = str(signal.get("kind") or "")
        if kind not in _TECH_KINDS:
            return False
        if kind == "asset_url":
            if signal.get("action") != "rename":
                return False
            # img / other 的改名在 compare._verify_rebuild 里根本不做内容核对，
            # rules.signal_level 也明确不给它们 0 级；这里必须一致，否则会给
            # AI 一个「纯技术变化、必须判 0」的借口（D0-1 / D29）。
            if signal.get("ref_kind") in ("img", "other"):
                return False
            if signal.get("content_verified") is not True:
                return False
        elif kind == "page_html":
            if signal.get("parse_failed") or signal.get("refs_only") is not True:
                return False
            if signal.get("content_verified") is not True:
                return False
    return True


# ---------------------------------------------------------------- 切片


def plan_batches(package: dict) -> list[dict]:
    """超长证据包按重要度切片；任何一条信号都必须落在某一片里。

    - 序列化后在字符上限与 token 预算内：原样返回单元素列表。
    - 超过：用户可见文案 / 关键页 / 高信号级别优先。
    - 每片复制全局摘要（规则级别、信号总数、变更对象清单）。
    - 每片最多 MAX_BATCHES 片；超限时合并余下各片并留下 batch_limit 痕迹。
    """
    signals = package.get("signals")
    if not isinstance(signals, list) or not signals:
        # 没有信号可切；宁可整包返回，也不凭空造一个空片。
        return [package]
    # 只按「提示词实际会带上的内容」判断是否超限：sensitive_text 不进提示词，
    # 不能因为它把本来能一次判完的包硬切成多片（多一次付费调用）。
    if _fits(_prompt_payload(_prompt_safe(package))):
        return [package]

    units = [_unit_for(index, signal) for index, signal in enumerate(signals)]
    units.sort(key=_unit_sort_key)
    groups = _pack_units(package, units)

    extra_last: list[dict] = []
    if len(groups) > MAX_BATCHES:
        overflow = groups[MAX_BATCHES - 1:]
        merged = [unit for group in overflow for unit in group]
        groups = groups[:MAX_BATCHES - 1] + [merged]
        extra_last.append({
            "kind": "batch_limit",
            "limit": MAX_BATCHES,
            "merged_slices": len(overflow),
            "detail": "切片超过上限，为保证所有信号都在包内，已把后 "
                      + str(len(overflow)) + " 片合并进最后一片（可能超长）",
        })

    total = len(groups)
    return [
        _build_batch(package, group, index=index + 1, total=total,
                     extra_truncated=extra_last if index == total - 1 else ())
        for index, group in enumerate(groups)
    ]


def _unit_for(index: int, signal: dict) -> dict:
    # locator 里必须保留全局信号序号，切片后才能对回原包。
    texts, truncated = _collect_texts([(index, signal)])
    return {"index": index, "signal": signal, "texts": texts, "truncated": truncated}


def _unit_sort_key(unit: dict) -> tuple:
    """重要度排序：级别高 -> 用户可见 -> 关键页 -> 原始顺序稳定。"""
    signal = unit["signal"]
    level, _why = rules.signal_level(signal)
    kind = str(signal.get("kind") or "")
    page = str(signal.get("page") or signal.get("asset") or "")
    visible = 1 if kind in _VISIBLE_KINDS else 0
    key_page = 1 if rules.page_class(page) == "key" else 0
    return (-level, -visible, -key_page, unit["index"])


def _pack_units(package: dict, units: list[dict]) -> list[list[dict]]:
    """按顺序贪心装箱；单个信号自己就超长时也单独成片（不裁剪信号）。"""
    groups: list[list[dict]] = []
    current: list[dict] = []
    for unit in units:
        if current and not _fits(_prompt_payload(
                _build_batch(package, current + [unit], index=1, total=1))):
            groups.append(current)
            current = []
        current.append(unit)
    if current:
        groups.append(current)
    return groups


def _build_batch(package: dict, units: list[dict], *, index: int, total: int,
                 extra_truncated: Any = ()) -> dict:
    signals: list[dict] = []
    for unit in units:
        signal = copy.deepcopy(unit["signal"])
        # 提示词里不重复放全量差异：validate 用完整包做 D42 复核，
        # AI 看 texts / added_lines 已经足够。
        signal.pop("sensitive_text", None)
        signals.append(signal)
    texts: dict[str, str] = {}
    truncated: list[dict] = []
    for unit in units:
        texts.update(unit["texts"])
        truncated.extend(unit["truncated"])

    # build_package 已经记录过的截断（例如手工构造的包）在对应 locator 出现时保留。
    for item in package.get("truncated") or ():
        if isinstance(item, dict) and item.get("locator") in texts and item not in truncated:
            truncated.append(item)
    truncated.extend(extra_truncated)

    batch = {
        "task_id": str(package.get("task_id") or ""),
        "source": str(package.get("source") or ""),
        "complete": bool(package.get("complete")),
        "signals": signals,
        "texts": texts,
        "rule": copy.deepcopy(package.get("rule") or {"level": 0, "reasons": [], "by_level": {}}),
        "visible_changes": _visible_changes(signals),
        "tech_only": _tech_only(signals),
        "global_summary": _global_summary(package),
        "batch": {"index": index, "total": total},
        "truncated": truncated,
    }
    # 校验失败后的重生成提示必须跟着每一片走，否则切片后 AI 看不到打回原因。
    feedback = package.get("validation_feedback")
    if feedback:
        batch["validation_feedback"] = copy.deepcopy(feedback)
    payload = _prompt_payload(batch)
    if not _fits(payload):
        batch["truncated"].append({
            "kind": "oversized_batch",
            "chars": len(payload),
            "tokens": estimate_tokens(payload),
            "limit": PROMPT_TOKEN_BUDGET,
            "detail": "该片超过单次判读预算，但信号已整条保留（不裁剪信号）",
        })
    return batch


def _global_summary(package: dict) -> dict:
    signals = package.get("signals") if isinstance(package.get("signals"), list) else []
    rule = package.get("rule") if isinstance(package.get("rule"), dict) else {}
    return {
        "rule_level": int(rule.get("level", 0) or 0),
        "signal_count": len(signals),
        "objects": _object_list(signals),
        "complete": bool(package.get("complete")),
        "tech_only": bool(package.get("tech_only")),
        "incomplete": copy.deepcopy(package.get("incomplete") or []),
        "notes": copy.deepcopy(package.get("notes") or []),
    }


def _object_list(signals: list[dict]) -> list[str]:
    objects: list[str] = []
    for signal in signals:
        label = _object_label(signal)
        if label and label not in objects:
            objects.append(label)
    return objects


def _object_label(signal: dict) -> str:
    for key in ("page", "asset"):
        value = signal.get(key)
        if value:
            return key + ":" + str(value)
    platform = signal.get("platform")
    if platform:
        version = signal.get("version")
        return "platform:" + str(platform) + (":" + str(version) if version else "")
    kind = signal.get("kind")
    return "kind:" + str(kind or "unknown")


def estimate_tokens(text: str) -> int:
    """粗估 token 数：CJK 字符约 1 token/字，其余约 4 字符/token。"""
    cjk = 0
    for ch in text:
        code = ord(ch)
        if (0x3040 <= code <= 0x30FF or 0x3400 <= code <= 0x9FFF
                or 0xF900 <= code <= 0xFAFF or 0x3000 <= code <= 0x303F
                or 0xFF00 <= code <= 0xFFEF):
            cjk += 1
    return cjk + (len(text) - cjk + 3) // 4


def _prompt_safe(package: dict) -> dict:
    """提示词副本：去掉只给校验器看的全量差异，避免撑大 / 重复内容。

    单批路径（plan_batches 原样返回整包）和调用方手工构造的包都会经过这里，
    所以 sensitive_text 无论走哪条路都进不了提示词；D42 校验仍用原包。
    """
    signals = package.get("signals")
    if not isinstance(signals, list) or not any(
            isinstance(signal, dict) and "sensitive_text" in signal
            for signal in signals):
        return package
    safe = copy.deepcopy(package)
    for signal in safe["signals"]:
        if isinstance(signal, dict):
            signal.pop("sensitive_text", None)
    return safe


def _prompt_payload(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _fits(payload: str) -> bool:
    """序列化后的证据包是否在单次判读预算内（字符上限 + token 预算）。"""
    return len(payload) <= PACKAGE_MAX_CHARS and estimate_tokens(payload) <= PROMPT_TOKEN_BUDGET


def _serialized_length(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


# ---------------------------------------------------------------- 提示词


def render_prompt(package: dict) -> str:
    """把证据包渲染成中文提示词；关键要求直接写死，防止以后被删。"""
    rule = package.get("rule") if isinstance(package.get("rule"), dict) else {}
    level = rule.get("level", 0)
    reasons = rule.get("reasons") or []
    by_level = rule.get("by_level") or {}
    complete = package.get("complete") is True
    batch = package.get("batch") if isinstance(package.get("batch"), dict) else {}
    # 只有真正切成多片时才说「本片不是完整证据包」；超限但只装出一片时
    # （例如单个信号自身超长）它仍然包含全部信号，不能误导 AI 不敢下整轮结论。
    batch_total = batch.get("total")
    is_slice = isinstance(batch_total, int) and batch_total > 1

    lines: list[str] = [
        "你是「DeepSeek 观测站」的 AI 终审判读助手。规则已经做过初判，但规则只供参考；",
        "你是终审，也是网站上展示内容的唯一作者。你的结论会原样上站并推送，必须对用户负责。",
        "",
        "【最高原则】",
        "1. 有变化却没有说清「具体哪里、从什么变成了什么」，绝对不允许发布。",
        "2. 没有证据就写「证据不足、需要的材料是什么」，绝对不允许编造、猜测或用兜底话术。",
        "3. 事件不能消失：即使判 0 级噪音，也要照常产出内容并上站归档，只是不推送。",
        "",
        "【规则初判（只供参考）】",
        f"- 级别：{level} 级（0 噪音 / 1 轻微 / 2 值得看 / 3 重要）",
        f"- 理由：{'；'.join(str(item) for item in reasons) if reasons else '无'}",
        f"- 各级信号数：{_format_by_level(by_level)}",
        f"- 任务：{package.get('task_id', '')}；来源：{package.get('source', '')}",
        f"- 本轮比对是否完整：{'是' if complete else '否'}（complete={str(complete).lower()}）",
        "",
    ]

    if is_slice:
        lines += [
            "【切片说明】",
            f"本证据包是第 {batch.get('index')}/{batch.get('total')} 片，不是完整证据包。",
            "global_summary 给出全局的规则级别、信号总数和变更对象清单。",
            "你只对本片里的信号下结论；不要在单片里断言「整轮没有变化」——",
            "整轮结论由所有片合并后得出。整轮省流最多 20 条，本片按实际变化点写，"
            "并给其它片留出余量。",
            "",
        ]

    if not complete:
        lines += [
            "【本轮没有比完】",
            "complete=false：本轮有对象没抓到、没解析出来或被截断，禁止回答「没有变化」。",
            "没比完的对象和原因见 global_summary.incomplete / notes；"
            "没有 global_summary 时见证据包顶层的 incomplete / notes。",
            "必须在 no_change_check 里写清：缺了什么、哪些对象没比完、下一轮还要继续核对什么。",
            "",
        ]

    if package.get("truncated"):
        lines += [
            "【截断说明】",
            "证据包的 truncated 记录了哪些文本条目被截断。你只能引用实际给出的文本，",
            "不许假装看到了截断部分；需要更多原文时在 no_change_check 里写清楚。",
            "",
        ]

    lines += [
        "【必须回答的反向核对（D27）】",
        "请明确回答：这轮真的没有变化吗？依据是什么？",
        "把回答写进 no_change_check.answer，把依据的 locator 写进 no_change_check.basis。",
        "即使有变化，也要回答这个问题：有变化时说明变化在哪里；没变化时说明凭什么确认。",
        "",
        "【重大主题逐条复核（D42）】",
        "如果规则初判是 1 级或 2 级，必须逐条复核下面 7 类主题；规则初判是 3 级时也要检查是否遗漏：",
        "1. 新模型发布",
        "2. 价格",
        "3. 计费",
        "4. 额度",
        "5. 限流",
        "6. 接口契约变更",
        "7. 功能下线",
        "纯代码校验按下面的关键词做子串匹配：出现任意一个，major_topic.hit 就必须为 true。",
        "关键词：新模型、发布、价格、计费、额度、限流、rate limit、接口、契约、"
        "下线、废弃、deprecat、breaking。",
        "注意：命中关键词只表示「必须复核」，不表示一定要升级；复核后确认不涉及，"
        "维持规则初判级别，kind 写 \"none\"，why 逐条说明。",
        "把复核结果写进 major_topic：",
        "- hit 表示「已经逐条复核过重大主题」。只要本轮信号或线索出现上述主题，"
        "就必须 hit=true（即使复核结论是不涉及）。",
        "- 确认涉及：level 必须升到 3 级，kind 写涉及的主题，why 写逐条依据。",
        "- 确认不涉及：维持规则初判级别，kind 写 \"none\"，why 逐条说明为什么不涉及。",
        "",
        "【怎么判级】",
        "- 0 级噪音：已核对过的纯重建（文件名带内容哈希、文件内容逐字节一致、正文没变）"
        "或纯空白变化，没有用户可见文案（D29）。资源内容真的变了（asset_content）"
        "不属于纯重建，至少 1 级。",
        "- 1 级轻微：小的技术变化、App 版本号、措辞微调。",
        "- 2 级值得看：普通页面实质内容变化、页面下线、前端有用户可见改动。",
        "- 3 级重要：价格 / 计费 / 额度 / 限流 / 接口契约 / 功能下线 / 新模型 / 发版 / 指纹变化。",
        "- 前端资源（js / css / 图片）只是换了文件名、旧文件不再被页面引用，"
        "不等于「功能下线」：用户能打开的功能没有消失，按 1 级轻微处理"
        "（内容逐字节一致、只是重建的按 0 级）。",
        "- 只有用户能感知的功能 / 入口 / 能力真的消失，才算 3 级的「功能下线」；"
        "页面整个消失按 2 级。",
        "- 你有终审权：可以升级、降级、改到 0 级；直接给最终级别即可，"
        "不需要交代规则初判是几级、差了几级（页面上也不写）。",
        "",
        "【省流与详细分析（D34）】",
        "- summary_points：1~20 条，每条 10~30 个字；一条只写一个独立变化点，"
        "按实际变化点写，不凑数、不要封顶到 5 条。",
        "- analysis.sections：按主题分段，每段有 title 和 text；不设字数硬限，"
        "有话则长、无话则短。",
        "- impact 写影响，advice 写建议，都用普通人能看懂的话。",
        "",
        "【证据要求（D35 / D0-2）】",
        "- evidence 至少一条，每条包含 claim / quote / locator。",
        "- quote 必须是 texts[locator] 里逐字存在的原文片段；正文可以自由措辞，"
        "但引文不许改写。",
        "- locator 只能使用证据包 texts 中出现的键，不许自己编造位置。",
        "- 每条结论（省流、分析、影响、建议）都要能追溯到 evidence；说不清就不许发布。",
        "",
        "【绝对禁止的空话】",
        "- 不要用「可能 / 大概 / 也许 / 疑似 / 无法确认 / 具体位置不明 / "
        "一定程度上 / 或许是」这类模糊措辞。",
        "- 不要把「改了 N 个字 / N 行 / main.js」当成变化本身；要写用户看到的内容变了什么。",
        "- 只有「已核对过的纯重建」（文件名带内容哈希、文件内容逐字节一致、正文没变）"
        "或纯空白变化，才可以说「无可见变化」，级别必须是 0 级。",
        "- 前端资源文件内容真的变了（asset_content，哪怕只是英文文案、CSS、JS 逻辑，"
        "没抽到中文），属于内容变化，至少 1 级，不能判 0 级。",
        "- 证据里有用户可见的文案 / 价格 / 接口字段变化时，绝对不许说「无可见变化」。",
        "- 如果某个信号说明页面结构可能大改、本次正文抽取失败，必须在 analysis 里明确写出来，"
        "不许当成没变化。",
        "",
    ]

    feedback = package.get("validation_feedback")
    if isinstance(feedback, list) and feedback:
        lines += [
            "【上一次答案未通过纯代码校验，必须逐条修正后重新输出】",
            *("- " + str(item) for item in feedback),
            "不要解释、不要辩解；直接给出修正后的完整 JSON。",
            "",
        ]

    lines += [
        "【输出格式】",
        "只输出一个 JSON 对象（可以放在 ```json 代码块里），不要输出其它说明文字，"
        "不要增加字段。字段固定如下：",
        _ANSWER_TEMPLATE,
        "",
        "【证据包】",
        json.dumps(_prompt_safe(package), ensure_ascii=False, indent=2),
    ]
    return "\n".join(lines)


def _format_by_level(by_level: Any) -> str:
    if not isinstance(by_level, dict) or not by_level:
        return "无"
    try:
        items = sorted(by_level.items(), key=lambda pair: int(pair[0]))
    except (TypeError, ValueError):
        items = list(by_level.items())
    return "、".join(f"{key} 级 {value} 条" for key, value in items)


# ---------------------------------------------------------------- 解析


def parse_answer(raw: str) -> dict:
    """解析 AI 回答：允许代码块 / 前后说明文字；坏 JSON 或类型不对抛 JudgeParseError。"""
    if not isinstance(raw, str):
        raise JudgeParseError("AI 返回的不是字符串：" + type(raw).__name__)
    text = raw.strip()
    if not text:
        raise JudgeParseError("AI 返回为空，找不到 JSON 对象")
    data = _extract_object(text)
    _check_answer_shape(data)
    return data


def _extract_object(text: str) -> dict:
    try:
        data = json.loads(text)
    except RecursionError:
        # 模型偶尔会吐出极深嵌套的 JSON。json 会抛 RecursionError，
        # 它不是 ValueError，不转成 JudgeParseError 就会穿透到调用方（STEP-03 契约）。
        raise JudgeParseError("AI 返回的 JSON 嵌套过深，无法解析") from None
    except ValueError:
        pass
    else:
        if isinstance(data, dict):
            return data
        raise JudgeParseError("AI 返回的顶层必须是 JSON 对象，而不是 "
                              + type(data).__name__)

    # 允许 ```json 代码块或前后带说明文字：取第一个能解析的 JSON 对象。
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _end = decoder.raw_decode(text, index)
        except RecursionError:
            raise JudgeParseError("AI 返回的 JSON 嵌套过深，无法解析") from None
        except ValueError:
            continue
        if isinstance(candidate, dict):
            return candidate
    raise JudgeParseError("AI 返回里找不到可解析的 JSON 对象")


def _check_answer_shape(data: dict) -> None:
    missing = [name for name in ANSWER_FIELDS if name not in data]
    if missing:
        raise JudgeParseError("AI 返回缺少字段：" + "、".join(missing))

    level = data["level"]
    if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 3:
        raise JudgeParseError("AI 返回字段 level 必须是 0~3 的整数")
    points = data["summary_points"]
    if not isinstance(points, list):
        raise JudgeParseError("AI 返回字段 summary_points 必须是字符串列表")
    for index, point in enumerate(points):
        if not isinstance(point, str):
            raise JudgeParseError(
                f"AI 返回字段 summary_points[{index}] 必须是字符串")

    analysis = _require_mapping(data["analysis"], "analysis")
    if "sections" not in analysis:
        raise JudgeParseError("AI 返回缺少字段：analysis.sections")
    sections = analysis["sections"]
    if not isinstance(sections, list):
        raise JudgeParseError("AI 返回字段 analysis.sections 必须是列表")
    for index, section in enumerate(sections):
        _require_mapping(section, f"analysis.sections[{index}]")
        for key in ("title", "text"):
            _require_string(section, key, f"analysis.sections[{index}].{key}")

    for key in ("impact", "advice"):
        _require_string(data, key, key)

    evidence = data["evidence"]
    if not isinstance(evidence, list):
        raise JudgeParseError("AI 返回字段 evidence 必须是列表")
    for index, item in enumerate(evidence):
        _require_mapping(item, f"evidence[{index}]")
        for key in ("claim", "quote", "locator"):
            _require_string(item, key, f"evidence[{index}].{key}")

    check = _require_mapping(data["no_change_check"], "no_change_check")
    _require_string(check, "answer", "no_change_check.answer")
    if "basis" not in check:
        raise JudgeParseError("AI 返回缺少字段：no_change_check.basis")
    basis = check["basis"]
    if not isinstance(basis, list):
        raise JudgeParseError("AI 返回字段 no_change_check.basis 必须是列表")
    for index, item in enumerate(basis):
        if not isinstance(item, str):
            raise JudgeParseError(
                f"AI 返回字段 no_change_check.basis[{index}] 必须是字符串")

    major = _require_mapping(data["major_topic"], "major_topic")
    for key in ("hit", "kind", "why"):
        if key not in major:
            raise JudgeParseError(f"AI 返回缺少字段：major_topic.{key}")
    if not isinstance(major["hit"], bool):
        raise JudgeParseError("AI 返回字段 major_topic.hit 必须是 true/false")
    for key in ("kind", "why"):
        _require_string(major, key, f"major_topic.{key}")


def _require_mapping(value: Any, path: str) -> dict:
    if not isinstance(value, dict):
        raise JudgeParseError(f"AI 返回字段 {path} 必须是 JSON 对象")
    return value


def _require_string(container: dict, key: str, path: str) -> str:
    if key not in container:
        raise JudgeParseError(f"AI 返回缺少字段：{path}")
    if not isinstance(container[key], str):
        raise JudgeParseError(f"AI 返回字段 {path} 必须是字符串")
    return container[key]


# ---------------------------------------------------------------- 合并


def merge_answers(answers: list[dict]) -> dict:
    """多片回答 -> 一个固定结构答案。

    合并策略（STEP-03）：
      - level 取各片最大值；
      - summary_points / evidence 合并去重；
      - analysis.sections 按片顺序拼接；
      - major_topic 任一为真即真。
    """
    if not isinstance(answers, list) or not answers:
        raise JudgeError("没有可合并的判读结果")
    if any(not isinstance(answer, dict) for answer in answers):
        raise JudgeError("判读结果里存在非 JSON 对象，无法合并")

    levels = [answer["level"] for answer in answers]

    # 合并后必须裁到校验器允许的条数：每片各自写 10~20 条，两片合起来能到 30~40 条，
    # 而 validate 要求 1~20 条。不在这里兜底，这条事件会永远卡在「待判读」：
    # 重试还是同样的分片、同样的超限（D5 漏报）。
    summary_points = _dedup_strings(
        point for answer in answers for point in answer["summary_points"]
    )[:validate.SUMMARY_MAX_COUNT]

    sections: list[dict] = []
    for answer in answers:
        analysis = answer["analysis"]
        sections.extend(copy.deepcopy(analysis["sections"]))

    evidence: list[dict] = []
    seen_evidence: set[tuple[str, str, str]] = set()
    for answer in answers:
        for item in answer["evidence"]:
            key = (item["claim"].strip(), item["quote"], item["locator"].strip())
            if key in seen_evidence:
                continue
            seen_evidence.add(key)
            evidence.append(copy.deepcopy(item))

    impact = _join_unique([answer["impact"] for answer in answers], "\n")
    advice = _join_unique([answer["advice"] for answer in answers], "\n")

    check_answers = _join_unique(
        [answer["no_change_check"]["answer"] for answer in answers], "\n")
    basis = _dedup_strings(
        item for answer in answers for item in answer["no_change_check"]["basis"])

    hit = any(answer["major_topic"]["hit"] is True for answer in answers)
    kinds = _join_unique([answer["major_topic"]["kind"] for answer in answers], "；")
    whys = _join_unique([answer["major_topic"]["why"] for answer in answers], "；")

    return {
        "level": max(levels),
        "summary_points": summary_points,
        "analysis": {"sections": sections},
        "impact": impact,
        "advice": advice,
        "evidence": evidence,
        "no_change_check": {"answer": check_answers, "basis": basis},
        "major_topic": {"hit": hit, "kind": kinds, "why": whys},
    }


def _dedup_strings(values: Any) -> list[str]:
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


def _join_unique(values: list[str], separator: str) -> str:
    return separator.join(_dedup_strings(values))


# ---------------------------------------------------------------- 传输层
#
# AI 网关 是本机网关（默认 http://127.0.0.1:3425），不走 fetch.py：
# fetch 的边界是「公网 https + 不发凭据」，而这里必须发 x-api-key 到回环地址。
# 安全边界改为：只连 config 配的地址、token 只进请求头、错误与日志不带 token。
#
# 错误分类（STEP-04）：
#   - 连接失败 / 超时 / 429 / 5xx：可重试，最多 JUDGE_RETRIES 次，间隔递增；
#   - 400 / 401 / 403 / 其它 4xx / 坏 JSON / 没有文本：不重试，直接失败。
# 最终统一抛 JudgeGatewayError，attempts / last_error 供 run.py 写状态。

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """网关只接受直接响应；3xx 一律当失败，避免把 x-api-key 带给跳转目标。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect())


class _AttemptFailed(Exception):
    """单次调用失败。retryable 决定要不要再试。"""

    def __init__(self, reason: str, *, retryable: bool, status: int = 0) -> None:
        self.reason = reason
        self.retryable = retryable
        self.status = status
        super().__init__(reason)


def _post_once(prompt: str) -> str:
    """发一次请求；所有失败都转成 _AttemptFailed，不把原始异常文本带出去。"""
    token = (os.environ.get(config.PIPELINE_JUDGE_TOKEN_ENV) or "").strip()
    headers = {
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    if token:
        headers["x-api-key"] = token
    try:
        body = json.dumps({
            "model": config.PIPELINE_JUDGE_MODEL,
            "max_tokens": _MAX_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
        }, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            config.PIPELINE_JUDGE_URL.rstrip("/") + "/v1/messages",
            data=body, headers=headers, method="POST")
        with _OPENER.open(request, timeout=float(config.JUDGE_TIMEOUT)) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        exc.close()
        raise _AttemptFailed(
            f"HTTP {status}",
            retryable=status == 429 or 500 <= status < 600,
            status=status,
        ) from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if not isinstance(reason, BaseException):
            # urllib 把「unknown url type」这类配置错误也包成 URLError(reason=str)。
            # 这不是网络抖动，重试也一样；reason 原文可能带 URL，不能带出去。
            raise _AttemptFailed("请求不合法：URLError", retryable=False) from None
        raise _AttemptFailed(
            "连接失败：" + type(reason).__name__, retryable=True) from None
    except (ValueError, http.client.InvalidURL) as exc:
        # 地址 / 请求头 / 请求体编码不合法，或 URL 里带空格、控制字符：
        # 配置或输入问题，重试也一样。InvalidURL 在 3.12 只继承 HTTPException，
        # 必须在下面的通用 HTTPException 之前拦下。
        raise _AttemptFailed(
            "请求不合法：" + type(exc).__name__, retryable=False) from None
    except (OSError, http.client.HTTPException) as exc:
        raise _AttemptFailed(
            "连接失败：" + type(exc).__name__, retryable=True) from None
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise _AttemptFailed(
            f"响应超过 {_MAX_RESPONSE_BYTES} 字节", retryable=False)
    return _extract_text(_decode_response(raw))


def _decode_response(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        raise _AttemptFailed("响应不是合法 JSON", retryable=False) from None
    if not isinstance(data, dict):
        raise _AttemptFailed("响应顶层不是 JSON 对象", retryable=False)
    return data


def _extract_text(data: dict) -> str:
    """同时接受 Anthropic 与 OpenAI 兼容两种形状；都没有文本就算失败。"""
    content = data.get("content")
    if isinstance(content, list):
        parts = [item.get("text") for item in content
                 if isinstance(item, dict) and isinstance(item.get("text"), str)]
        text = "\n".join(part for part in parts if part.strip())
        if text.strip():
            return text

    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            text = message["content"]
            if text.strip():
                return text

    raise _AttemptFailed("响应里没有文本内容", retryable=False)


def _call_gateway(prompt: str) -> str:
    """按 JUDGE_RETRIES 重试；失败抛 JudgeGatewayError（带次数与最后错误）。"""
    attempts = 0
    while True:
        attempts += 1
        try:
            return _post_once(prompt)
        except _AttemptFailed as exc:
            if not exc.retryable or attempts > int(config.JUDGE_RETRIES):
                logger.error("判读网关调用失败：尝试 %d 次，最后错误：%s",
                             attempts, exc.reason)
                raise JudgeGatewayError(
                    exc.reason, attempts=attempts, last_error=exc.reason,
                    retryable=exc.retryable, status=exc.status) from None
            delay = _RETRY_BACKOFF_SECONDS * attempts
            logger.warning("判读网关第 %d 次调用失败（%s），%.1f 秒后重试",
                           attempts, exc.reason, delay)
            time.sleep(delay)


# ---------------------------------------------------------------- 调用


def judge_event(package: dict, *, chat: Callable[[str], str] | None = None,
                touch: Callable[[], None] | None = None) -> dict:
    """逐片调用 AI 并合并结果。

    chat 缺省时走真实 AI 网关 网关；注入时用假实现（测试）。
    touch 是运行锁刷新回调：每片调用前刷一次，避免单条事件多批判读时锁过期被抢。
    任何一片失败整条事件失败：绝不用部分结果凑答案（D0-2 / D5）。
    """
    if chat is None:
        chat = _call_gateway
    elif not callable(chat):
        raise JudgeError("chat 必须是可调用对象")

    answers: list[dict] = []
    for batch in plan_batches(package):
        if touch is not None:
            touch()
        prompt = render_prompt(batch)
        try:
            raw = chat(prompt)
        except JudgeError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网关异常统一转成 JudgeError
            # 只带异常类型：异常文本里可能混有凭据，不能原样进日志 / 状态页。
            raise JudgeError("判读网关调用失败：" + type(exc).__name__) from None
        if not isinstance(raw, str):
            raise JudgeParseError("chat 返回的不是字符串：" + type(raw).__name__)
        answers.append(parse_answer(raw))
    return merge_answers(answers)


# ---------------------------------------------------------------- 终审落库


def _is_fingerprint_package(package: dict) -> bool:
    """模型指纹变化不交给 AI：换模型是最重要的 3 级事件，不能有被判 0 的可能。"""
    if str(package.get("source") or "") != "fingerprint":
        return False
    signals = package.get("signals")
    if not isinstance(signals, list):
        return False
    return any(isinstance(signal, dict)
               and str(signal.get("kind") or "") == "fingerprint_change"
               for signal in signals)


def _fingerprint_answer(package: dict, rule_level: int) -> dict:
    """指纹事件的确定性终审：不调用模型，直接按规则级别生成可发布文案。

    级别沿用 rules 的初判（fingerprint_change 固定 3 级）；只有规则异常给出 0 级时
    才兜底到 3 级，确保「换模型」不会被静默成噪音。
    """
    signals = [signal for signal in package.get("signals") or []
               if isinstance(signal, dict)
               and str(signal.get("kind") or "") == "fingerprint_change"]
    points: list[str] = []
    evidence: list[dict[str, str]] = []
    lines: list[str] = []
    for signal in signals:
        detail = str(signal.get("detail") or "").strip()
        if not detail:
            before = str(signal.get("before") or "").strip()
            after = str(signal.get("after") or "").strip()
            detail = "模型指纹发生变化"
            if before or after:
                detail += "：" + before[:16] + "… → " + after[:16] + "…"
        points.append("模型指纹变化：" + detail)
        lines.append("- " + detail)
        evidence.append({
            "claim": "模型指纹发生变化",
            "quote": detail,
            "locator": "fingerprint.fp",
        })
    if not points:
        points = ["模型指纹发生变化（详见证据）"]
        evidence = [{"claim": "模型指纹发生变化",
                     "quote": points[0], "locator": "fingerprint.fp"}]
    level = rule_level if rule_level > levels.LEVEL_NOISE else levels.LEVEL_IMPORTANT
    section_text = ("检测到以下模型指纹变化：\n\n" + "\n".join(lines)
                    + "\n\n指纹变化通常意味着后端模型或推理配置发生了切换。")
    return {
        "level": level,
        "summary_points": points,
        "analysis": {"sections": [{"title": "模型指纹变化", "text": section_text}]},
        "impact": "后端可能已切换模型或推理配置，输出表现、能力或计费口径可能随之变化。",
        "advice": "无需操作；如正在使用相关模型，可留意输出表现是否变化。",
        "evidence": evidence,
        "no_change_check": {"answer": "检测到模型指纹变化，不是无变化。",
                            "basis": ["fingerprint.fp"]},
        "major_topic": {"hit": True, "kind": "新模型",
                        "why": "模型指纹发生变化，可能意味着后端换了模型"},
    }


def finalize(conn: Any, outcome: Any, decision: Any, *,
             chat: Callable[[str], str] | None = None,
             touch: Callable[[], None] | None = None) -> dict | None:
    """一条事件的终审：指纹变化直接确定性终审，其余走 AI 判读 → 校验 → 落库。

    - 模型指纹变化不调用模型：按规则级别生成文案，避免最重要的 3 级事件被判 0。
    - 其余事件：AI 判读；校验不合格先带着 reasons 重生成一次；仍不合格返回 None（D35）。
    - 失败时事件保持 `judged_at IS NULL`，不上站、不推送，等下一轮重试（D5）。
    - `outcome` 可以是 compare.Outcome，也可以是含 `event_id / task_id / source /
      complete / signals / results / notes` 的 dict；带 `event_id` 且 conn 可用时才写库，
      这样纯判读单元测试可以传 conn=None。
    """
    event_id = str(_get(outcome, "event_id") or "")
    rule_level = _rule_level(decision)
    package = build_package(outcome, decision)
    if _is_fingerprint_package(package):
        logger.info("事件 %s 为模型指纹变化，跳过 AI 判读，按规则级别直接终审",
                    event_id or "(未落库)")
        answer = _fingerprint_answer(package, rule_level)
    else:
        answer = _judge_and_validate(package, rule_level, chat=chat, conn=conn,
                                     event_id=event_id, touch=touch)
    if answer is None:
        return None

    if conn is not None and event_id:
        points = [str(point).strip() for point in answer.get("summary_points") or []
                  if str(point).strip()]
        store.set_analysis(
            conn, event_id, answer, int(answer["level"]),
            title=points[0] if points else None,
            summary="；".join(points) if points else None,
        )
        store.state_delete(conn, _judge_error_key(event_id))
    return answer


def _judge_and_validate(package: dict, rule_level: int, *,
                        chat: Callable[[str], str] | None,
                        conn: Any, event_id: str,
                        touch: Callable[[], None] | None = None) -> dict | None:
    answer = _call_judge(package, chat=chat, conn=conn, event_id=event_id, touch=touch)
    if answer is None:
        return None
    reasons = validate.validate(answer, package=package, rule_level=rule_level)
    if not reasons:
        return answer

    logger.warning("判读结果未通过校验，重生成一次：事件 %s；原因：%s",
                   event_id or "(未落库)", "；".join(reasons))
    retry_package = copy.deepcopy(package)
    retry_package["validation_feedback"] = list(reasons)
    retry = _call_judge(retry_package, chat=chat, conn=conn, event_id=event_id,
                        touch=touch)
    if retry is None:
        return None
    retry_reasons = validate.validate(retry, package=package, rule_level=rule_level)
    if retry_reasons:
        _record_error(conn, event_id, "连续两次未通过校验：" + "；".join(retry_reasons))
        return None
    return retry


def _call_judge(package: dict, *, chat: Callable[[str], str] | None,
                conn: Any, event_id: str,
                touch: Callable[[], None] | None = None) -> dict | None:
    try:
        return judge_event(package, chat=chat, touch=touch)
    except JudgeError as exc:
        _record_error(conn, event_id, str(exc) or type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 - 判读异常不能带崩整轮
        # 异常文本可能混有凭据，只记类型；详细信息看网关日志。
        _record_error(conn, event_id, "判读异常：" + type(exc).__name__)
    return None


def _rule_level(decision: Any) -> int:
    raw = _get(decision, "level", 0)
    if isinstance(raw, bool):
        return 0
    try:
        level = int(raw)
    except (TypeError, ValueError):
        return 0
    return level if 0 <= level <= 3 else 0


def _judge_error_key(event_id: str) -> str:
    return "judge_error:" + event_id


def _record_error(conn: Any, event_id: str, message: str) -> None:
    """把失败原因写进状态，供 run.py 告警与人工排查（D5 / D30）。"""
    logger.error("AI 终审失败：事件 %s：%s", event_id or "(未落库)", message)
    if conn is not None and event_id:
        store.state_set(conn, _judge_error_key(event_id), message[:1000])
