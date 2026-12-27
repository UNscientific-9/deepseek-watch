"""证据包与展示层 locator：一轮比对结果 -> AI 看到的完整证据包 -> 读者能看懂的位置。

两块职责都在「证据」上：
  1. build_package 组装证据包（signals 一条不删、texts 提供可逐字核对的原文片段、
     可见变化 / 纯技术变化判定），D0-1 / D0-2 / D29 的口径落在这里；
  2. human_locator 只在校验通过之后把机器 locator（signal:N …）
     换成人话位置，供落库 / 上站 / 邮件展示（2026-12-03 审计 P1#16）。

为什么要回读 judge 的常量：TEXT_ENTRY_MAX_CHARS 是测试用 mock.patch.object(judge, ...)
改的模块级常量。这里一律在调用时读 judge.TEXT_ENTRY_MAX_CHARS（见 _judge()，late-bind），
不在本模块复制一份，否则 patch 会静默失效、测试仍绿但测的是旧值。
"""

from __future__ import annotations

import copy
import logging
import re
from typing import Any, Iterable

from . import compare, validate
from .normalize import as_text as _as_text
from .judge_base import _clip, get_field, judge_module as _judge

logger = logging.getLogger("pipeline.judge")


# ---------------------------------------------------------------- 证据包


def build_package(outcome: Any, decision: dict, *, include_texts: bool = True) -> dict:
    """把一轮比对结果组装成 AI 看到的完整证据包。

    outcome 可以是 compare.Outcome，也可以是同名字段的 dict（测试用）。
    保留每条信号。入库和原件判读无需临时逐行引文表；直出文案及独立查询仍保留它。
    """
    signals = copy.deepcopy(list(get_field(outcome, "signals") or []))
    # 差异材料已经逐行给出「变化前 / 变化后」，语义片段和标识符明细是同一份
    # 内容的低分辨率副本。材料成功生成时把它们从提示词副本里剥掉，避免同一件
    # 事说两遍：省下的上下文正好让材料自己占的那部分回本。
    # 站点展示读的是 outcome.signals（原始信号），不受这里影响。
    for signal in signals:
        semantic = signal.get("semantic")
        if not isinstance(semantic, dict):
            continue
        material = semantic.get("diff_material")
        if not (isinstance(material, dict) and material.get("ok")):
            continue
        semantic.pop("snippets", None)
        semantic.pop("snippets_skipped", None)
        technical = semantic.get("technical")
        if isinstance(technical, dict):
            # 只留一句话摘要，逐项标识符明细交给材料里的完整 diff。
            semantic["technical"] = {"summary": technical.get("summary")}
    package = {
        "task_id": str(get_field(outcome, "task_id") or ""),
        "source": str(get_field(outcome, "source") or ""),
        "complete": bool(get_field(outcome, "complete", False)),
        "signals": signals,
        "rule": _normalize_rule(decision),
        "tech_only": _tech_only(signals),
        "incomplete": _incomplete_results(outcome),
        "notes": _outcome_notes(outcome),
    }
    if include_texts:
        texts, truncated = _judge()._collect_texts(enumerate(signals))
        notes_text = "\n".join(package["notes"])
        if notes_text:
            texts["notes"] = notes_text
        package.update(texts=texts, truncated=truncated, visible_changes=_visible_changes(signals))
    return package


def _incomplete_results(outcome: Any) -> list[dict]:
    results = get_field(outcome, "results", []) or []
    out: list[dict] = []
    for result in results:
        status = str(get_field(result, "status", ""))
        if status not in compare.INCOMPLETE_STATUSES:
            continue
        out.append({
            "key": str(get_field(result, "key", "")),
            "status": status,
            "detail": str(get_field(result, "detail", "")),
        })
    return out


def _outcome_notes(outcome: Any) -> list[str]:
    return [str(item) for item in (get_field(outcome, "notes", []) or [])]


def _normalize_rule(decision: Any) -> dict:
    reasons = get_field(decision, "reasons", []) or []
    by_level = get_field(decision, "by_level", {}) or {}
    try:
        normalized_by_level = {int(k): int(v) for k, v in dict(by_level).items()}
    except (TypeError, ValueError):
        # by_level 的键一定是 int；手工构造的异常输入不在这里猜。
        normalized_by_level = {}
    return {
        "level": int(get_field(decision, "level", 0) or 0),
        "reasons": [str(item) for item in reasons],
        "by_level": normalized_by_level,
    }


def _collect_texts(
        items: Iterable[tuple[int, dict]]) -> tuple[dict[str, str], list[dict]]:
    """按 (全局信号序号, 信号) 生成 texts；单条超长只截 texts 引文副本。

    signals 本身一条不删、原文不截断，模型仍能在提示词里看到完整 before/after；
    texts 只是供 validate 逐字核对引文的副本，单条超长时截断并记进 truncated。
    """
    limit = _judge().TEXT_ENTRY_MAX_CHARS
    texts: dict[str, str] = {}
    truncated: list[dict] = []
    for index, signal in items:
        for locator, value in _signal_texts(signal, index).items():
            text = str(value)
            if len(text) > limit:
                # 被裁过的条目不能说「signals 里有全文」——那是假话，
                # 模型会去引用自己看不到的内容。
                in_signals = "完整差异" not in locator
                truncated.append({
                    "kind": "text_entry_truncated",
                    "locator": locator,
                    "kept_chars": limit,
                    "original_chars": len(text),
                    # 非材料条目：signals 是提示词里的完整原文，texts 只是逐字引文副本，
                    # 截断不影响模型看到这段文本，只影响能否引用截断后的部分。
                    "full_text_in_signals": in_signals,
                    "detail": ("texts 单条只保留前 " + str(limit)
                               + " 字；signals 里保留完整原文，逐字引文只能用 "
                               + "texts 给出的片段或行") if in_signals else (
                               "texts 单条只保留前 " + str(limit)
                               + " 字；材料正文不进 signals，超出部分模型看不到"),
                })
                text = text[:limit]
            texts[locator] = text
    return texts, truncated


def _signal_texts(signal: dict, index: int) -> dict[str, str]:
    """一条信号 -> {locator: 原文片段}。

    locator 里带 signal 序号，保证不同信号即使指向同一个页面也不会互相覆盖；
    页面正文同时给「整段」和「按行」两种粒度：
      - signal:0 page:<url>             整段新正文（可引多行）
      - signal:0 page:<url> 第 12 行    第 12 行原文（可引行级证据）
      - signal:0 page:<url> 旧 第 12 行 改动前第 12 行原文
      - new_page 另有 signal:N page:<url> 标题 / 正文 / 正文说明
    """
    out: dict[str, str] = {}
    prefix = f"signal:{index}"
    kind = str(signal.get("kind") or "")
    page = str(signal.get("page") or "")
    asset = str(signal.get("asset") or "")

    if kind == "new_page":
        # 新增页面只报 URL 等于「有变化但说不出是什么」：标题和正文都要能被 AI
        # 逐字引用。正文过长时 compare 已按 _MAX_NEW_PAGE_TEXT_CHARS 留了前段，
        # 这里把「总字数 / 只带前 N 字」也登记成可引用说明，避免 AI 把前段当全文。
        title = _as_text(signal.get("title"))
        body = _as_text(signal.get("text"))
        if title:
            out[f"{prefix} page:{page} 标题"] = title
        if body:
            _add_block(out, f"{prefix} page:{page}", body)
            _add_numbered_lines(out, f"{prefix} page:{page}", body, old=False)
        if signal.get("text_truncated"):
            total = signal.get("text_chars")
            out[f"{prefix} page:{page} 正文说明"] = (
                "页面正文共 " + str(total or "") + " 字，证据包只带前 "
                + str(len(body)) + " 字；完整正文见证据文件")
    elif kind == "page_text":
        before = _as_text(signal.get("before"))
        after = _as_text(signal.get("after"))
        if after:
            _add_block(out, f"{prefix} page:{page}", after)
        if before:
            _add_block(out, f"{prefix} page:{page} 旧", before)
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
    # 语言包的改值项（旧值 → 新值）：既不是新增也不是移除，单独列一行。
    _add_list_lines(out, f"{prefix} 改值", signal.get("changed"), unit="条")
    # 下面这几类字段信号里一直有、但没登记进 texts，模型一旦引用就被校验器打回，
    # 只好退回「CSS 变量变化 N 项」这种空话（G08）。逐项登记成可逐字引用的原文。
    # CSS 变量前后值（页面级 / 前端包级 css_change）：--x: 旧值 → 新值。
    _add_list_lines(out, f"{prefix} CSS 变量", signal.get("changed_vars"), unit="项")
    # 资源改名清单（asset_url action=rename）：detail 里只列前 3 个，完整清单在 renamed。
    _add_list_lines(out, f"{prefix} 改名", signal.get("renamed"), unit="项")
    # 同一文案出现次数变化（frontend_visible）：不是新增也不是移除。
    _add_list_lines(out, f"{prefix} 重复次数", signal.get("repeat_changed"), unit="项")
    # 发版更新日志的逐条正文（release）：站点照搬 blocks，模型也必须能引用到。
    note = signal.get("release_note")
    if isinstance(note, dict):
        for number, block in enumerate(note.get("blocks") or [], 1):
            text = block.get("text") if isinstance(block, dict) else block
            _add_text(out, f"{prefix} 更新日志 第 {number} 条", text)

    # 前端包语义线索（i18n / class / 代码片段）：登记成 texts，模型才能
    # 逐字引用；不登记的话这些内容只在 signals 里，引用会被校验器拒绝。
    semantic = signal.get("semantic")
    if isinstance(semantic, dict):
        for key, label in (("i18n_added", "i18n 新增"),
                           ("i18n_removed", "i18n 移除"),
                           ("class_added", "class 新增"),
                           ("class_removed", "class 移除")):
            _add_list_lines(out, f"{prefix} {label}", semantic.get(key), unit="条")
        snippets = semantic.get("snippets")
        if isinstance(snippets, list):
            for number, item in enumerate(snippets, 1):
                text = item.get("text") if isinstance(item, dict) else item
                _add_text(out, f"{prefix} 代码片段 第 {number} 条", text)
        if semantic.get("snippets_skipped"):
            # 变化太多没给片段：明确告诉判读「代码确实变了、只是没列出来」，
            # 避免它把空清单当成「没有代码变化」。
            _add_text(out, f"{prefix} 代码片段", "变化规模过大，本次未提取代码片段")
        # 完整差异材料：清单 + 位置索引 + 新旧逐行对比。登记成一条可逐字引用的
        # 原文，模型才能引用「第 7 处 disabled 被删掉」这种具体位置。
        material = semantic.get("diff_material")
        if isinstance(material, dict) and material.get("ok"):
            _add_text(out, f"{prefix} 完整差异", material.get("material"))
        technical = semantic.get("technical")
        if isinstance(technical, dict):
            for key, label, unit in (
                ("added_identifiers", "新增代码标识符", "个"),
                ("removed_identifiers", "移除代码标识符", "个"),
                ("added_fields", "新增对象字段", "个"),
                ("removed_fields", "移除对象字段", "个"),
                ("added_event_listeners", "新增事件监听", "个"),
                ("removed_event_listeners", "移除事件监听", "个"),
                ("added_tracker_names", "新增埋点名", "个"),
                ("removed_tracker_names", "移除埋点名", "个"),
                ("added_cjk_strings", "新增中文字符串", "条"),
                ("removed_cjk_strings", "移除中文字符串", "条"),
            ):
                _add_list_lines(out, f"{prefix} {label}", technical.get(key), unit=unit)
            _add_text(out, f"{prefix} 技术变化摘要", technical.get("summary"))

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


# B-08：整段正文与逐行副本是同一份原文的两份拷贝，超长正文上直接把证据包翻倍。
# 超过这个长度只登记逐行，并留一条「整段说明」告诉模型怎么引用；短正文两份都给
# （多行引文写起来方便，代价也小）。阈值取 2000 字：正常段落页远低于它，
# 只有整页正文 / 大段公告才会触发。
_MAX_BLOCK_LOCATOR_CHARS = 2000


def _add_block(out: dict[str, str], locator: str, text: str) -> None:
    """登记整段正文；超长时只留一条说明，正文靠逐行登记（B-08）。"""
    if not text:
        return
    if len(text) <= _MAX_BLOCK_LOCATOR_CHARS:
        out[locator] = text
        return
    lines = len([line for line in text.split("\n") if line.strip()])
    out[locator + " 整段说明"] = (
        "整段正文共 " + str(lines) + " 行、" + str(len(text))
        + " 字，已按行登记：引文请用「第 X 行」，跨行结论请分条引用")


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

# 2026-12-10 起比对层只产事实（file_change / raw_only_change / new_page /
# page_html / banner），不再产「用户可见文案新增 3 条」这类把变化翻译成人话的中间层。
# 所以这里也不再按 kind 白名单挑「哪条算可见」——挑就是替模型做判断。改成把每条
# 事实摊成一行：哪个文件变了、行数 / 字节 / 哈希怎么变。认不出的 kind 退回 detail，
# 不静默丢掉（新加一种事实时不会突然从摘要里消失）。


def _visible_changes(signals: list[dict]) -> list[str]:
    """本轮变化事实的一行摘要（按信号顺序去重）。

    名字沿用 visible_changes（站点与旧材料都按这个键取），但内容已经是纯事实：
    「哪个文件变了、行数 / 字节 / 哈希怎么变」，不再是「用户可见文案新增几条」。
    """
    return list(dict.fromkeys(line for signal in signals or () if (line := _fact_line(signal))))


# 文件动作的中文说法：只用于拼事实行，不参与任何判断。
_ACTION_WORDS = {"add": "新增文件", "remove": "移除文件"}


def _fact_line(signal: dict) -> str:
    """一条信号 -> 一行事实；认不出的 kind 退回 detail，不静默丢掉。"""
    if not isinstance(signal, dict):
        return ""
    kind = str(signal.get("kind") or "")
    page = str(signal.get("page") or "")
    detail = str(signal.get("detail") or "").strip()
    if kind == "file_change":
        return _file_change_line(signal)
    if kind == "new_page":
        return "新增页面：" + page
    if kind == "gone_page":
        return "页面从清单消失：" + page
    if kind == "page_html":
        return (page + " " + (detail or "页面正文不可用")).strip()
    if kind == "raw_only_change":
        target = str(signal.get("asset") or page)
        return (target + " " + detail).strip() if detail else target
    if kind == "banner":
        return "公告变化：" + detail if detail else "公告变化"
    return (page + " " + detail).strip() or "发生变化"


def _file_change_line(signal: dict) -> str:
    """file_change 事实 -> 一行：谁变了、怎么变。"""
    page = str(signal.get("page") or "")
    asset = str(signal.get("asset") or "")
    name = str(signal.get("path") or "").strip() or asset.rsplit("/", 1)[-1]
    action = str(signal.get("action") or "change")
    detail = str(signal.get("detail") or "").strip()
    head = (page + " ") if page else ""
    if action == "change":
        numbers = _change_numbers(signal)
        label = ("文件 " + name + " 变化") if name else "文件变化"
        if detail and name and name not in detail:
            # 语言包这类事实的 detail 是「块号 + 人话名」，比文件名有用。
            label += "（" + _clip(detail) + "）"
        return head + label + (("：" + numbers) if numbers else "")
    if action in _ACTION_WORDS:
        # detail 已经写了「新增前端资源」这类说法：拼上文件名即可，不重复一遍。
        phrase = _clip(detail) if detail else _ACTION_WORDS[action]
        if name and name not in phrase:
            phrase = phrase + " " + name
        return (head + phrase).strip()
    return (head + detail).strip() or (head + name).strip()


def _change_numbers(signal: dict) -> str:
    """行数 / 字节 / 哈希的前后对比。

    只写真的变了的维度：压缩后的语言包前后都是 1 行，「行数 1→1」只是噪音，
    会盖住真正有用的那几项。哈希永远写——它就是「这份文件换了」本身。
    """
    parts: list[str] = []
    before_lines = _int_field(signal, "before_lines")
    after_lines = _int_field(signal, "after_lines")
    if (before_lines or after_lines) and before_lines != after_lines:
        parts.append("行数 " + str(before_lines) + "→" + str(after_lines))
    before_size = _int_field(signal, "before_size")
    after_size = _int_field(signal, "after_size")
    if (before_size or after_size) and before_size != after_size:
        parts.append("字节 " + str(before_size) + "→" + str(after_size))
    before_sha = str(signal.get("before_sha") or "")
    after_sha = str(signal.get("after_sha") or "")
    if before_sha or after_sha:
        parts.append("哈希 " + _short_sha(before_sha) + "→" + _short_sha(after_sha))
    return "，".join(parts)


def _int_field(signal: dict, key: str) -> int:
    """取整数字段；坏值一律当 0（事实行不能因为一个脏字段整条消失）。"""
    try:
        return int(signal.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _short_sha(value: str) -> str:
    """哈希只显示前 8 位：64 位哈希一行放两个就读不下去了。"""
    text = str(value or "")
    if not text:
        return "（空）"
    return text[:8] + "…" if len(text) > 8 else text


def _tech_only(signals: list[dict]) -> bool:
    """全部信号都被证明「没有内容变化」时才算 tech_only（D29 / D35）。

    只认 raw_only_change：它是「原始哈希变了、归一化后与上一版一致」这条被代码
    证明过的事实。file_change / new_page / banner 一律不算——文件内容真的变了
    （哪怕只是 JS 逻辑、没抽到中文）也可能藏着用户可见改动，不能给 AI 一个
    「纯技术变化、可以判 0 级」的借口。空信号也不是 tech_only：没比过就不算证明。
    """
    if not signals:
        return False
    for signal in signals:
        if not isinstance(signal, dict):
            return False
        if str(signal.get("kind") or "") != "raw_only_change":
            return False
    return True


# ---------------------------------------------------------------- 展示层 locator
#
# 内部 locator（signal:N page:<url> 第 12 行 …）是校验器找原文的键，必须原样保留；
# 但它会随证据上站、进邮件，读者就会看到「位置：signal:0 page:https://…」这种机器前缀
# （2026-12-03 审计 P1#16）。所以只在校验通过之后、落库之前换成人话：
# 地址 + 位置，读者能照着回原文核对。

# 机器前缀：signal:<全局序号>，后面跟一个空格再跟具体位置。
_MACHINE_LOCATOR = re.compile(r"^signal:(\d+)(?:\s+(.*))?$", re.S)
# 不走 AI 终审的固定 locator（指纹事件由代码直接给结论）。
_STATIC_LOCATORS = {
    "fingerprint.fp": "模型指纹采样记录",
}
# 非页面正文的 locator 关键词 -> 读者能看懂的位置说法。
_LOCATOR_LABELS = {
    "旧值": "改动前的值",
    "新值": "改动后的值",
    "说明": "说明",
    "下载链接": "下载链接",
    "版本": "版本号",
    "平台": "平台",
    "页面": "页面地址",
    "资源": "资源地址",
    # 差异材料：读者要能在站点上认出「这是哪个包的完整差异」，不能只显示四个字。
    "完整差异": "完整代码差异",
}
# 这些 locator 的原文本身就是地址，不必再补一次对象地址。
_LOCATOR_WITH_OWN_ADDRESS = frozenset({"页面地址", "资源地址", "下载链接"})
# 「新增 第 3 行」「移除 第 2 条」这类列表项 locator。
_LIST_LOCATOR = re.compile(r"^(新增|删除|移除)\s+第\s*(\d+)\s*(行|条)$")
# 「page:<url>」后面的尾部：旧 / 第 12 行 / 旧 第 12 行。
_PAGE_LOCATOR_TAIL = re.compile(r"^(旧)?\s*(第\s*\d+\s*行)?$")
# agent 版判读的定位串：old/<证据相对路径>:<行号>。工作区里长这样，读者看不懂，
# 上站前要换成「平台页前端脚本 xxx.js 第 9203 行」。
_AGENT_LOCATOR = re.compile(r"^(old|new)/(.+?):(\d+(?:-\d+)?)$")
# 证据路径的第一段是页面名，换成读者认得的叫法。
_AGENT_PAGE_LABELS = {
    "platform.page": "平台页",
    "chat.page": "Chat 页",
    "harness.page": "Harness 页",
    "docs.pages": "文档页",
    "app.versions": "App 版本",
    "fingerprint.catalog": "模型目录",
}
# 证据路径的第二段决定这是页面的哪一部分。
_AGENT_PART_LABELS = {
    "page.html": "页面 HTML",
    "manifest.json": "资源清单",
    "bundle_facts.json": "打包事实",
}


def _agent_locator_text(side: str, path: str, line: str) -> str:
    """old/new 相对路径 + 行号 -> 读者能照着核对的位置说法。"""
    page, _, rest = path.partition("/")
    label = _AGENT_PAGE_LABELS.get(page, page or "证据")
    part = _AGENT_PART_LABELS.get(rest)
    if part is None:
        parts = rest.split("/")
        if len(parts) >= 2 and parts[0] == "assets":
            kind = {"js": "前端脚本", "css": "样式表"}.get(parts[1], "资源")
            part = kind + " " + parts[-1]
        else:
            part = rest or page
    when = "（改动前）" if side == "old" else ""
    return label + when + " " + part + " 第 " + line + " 行"


def human_locator(locator: str, signals: list[dict] | None = None) -> str:
    """内部 locator -> 读者能看懂的位置（只用于展示，不参与校验）。

    地址一律放在末尾或紧跟空格：站点 / 邮件按 locator 里的第一个 http(s) 链接取
    「来源页面」，而取链接只按空白截断——把 URL 包进括号会连括号一起吞进去。
    """
    text = str(locator or "").strip()
    if not text:
        return ""
    static = _STATIC_LOCATORS.get(text)
    if static:
        return static
    agent = _AGENT_LOCATOR.match(text)
    if agent is not None:
        return _agent_locator_text(agent.group(1), agent.group(2), agent.group(3))
    match = _MACHINE_LOCATOR.match(text)
    if match is None:
        # 已经是人话（AI 自己写的、或历史数据），原样返回。
        return text
    rest = (match.group(2) or "").strip()
    if not rest:
        # 只有测试 / 历史数据会出现裸 signal:N，没有可读位置可给。
        return "证据位置"
    if rest.startswith("page:"):
        return _page_locator_text(rest[len("page:"):])
    label = _locator_label(rest)
    if not label:
        # 不认识的形状：只剥前缀，不再猜内容。
        return rest
    if label in _LOCATOR_WITH_OWN_ADDRESS:
        return label
    address = _signal_address(_signal_at(signals, int(match.group(1))))
    return label + " " + address if address else label


def _page_locator_text(body: str) -> str:
    """「<url> [旧] [第 12 行]」-> 「页面 <url> [改动前] [第 12 行]」。"""
    url, _, tail = body.partition(" ")
    url = url.strip()
    tail = tail.strip()
    if not url:
        return "页面"
    if not tail:
        return "页面 " + url
    match = _PAGE_LOCATOR_TAIL.match(tail)
    if match is None:
        return "页面 " + url + " " + tail
    old, line = match.group(1), match.group(2)
    if old:
        return "页面 " + url + " 改动前" + (line or "")
    return "页面 " + url + (" " + line if line else "")


def _locator_label(rest: str) -> str:
    match = _LIST_LOCATOR.match(rest)
    if match:
        return f"{match.group(1)}第 {match.group(2)} {match.group(3)}"
    return _LOCATOR_LABELS.get(rest, "")


def _signal_at(signals: list[dict] | None, index: int) -> dict:
    if not isinstance(signals, list) or not 0 <= index < len(signals):
        return {}
    signal = signals[index]
    return signal if isinstance(signal, dict) else {}


def _signal_address(signal: dict) -> str:
    """信号对应的对象地址（页面优先、其次资源）；都没有时返回空串。"""
    for key, word in (("page", "页面"), ("asset", "资源")):
        value = signal.get(key)
        if isinstance(value, str) and value.strip():
            return word + " " + value.strip()
    return ""
