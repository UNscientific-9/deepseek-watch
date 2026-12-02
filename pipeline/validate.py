"""AI 终审答案的纯代码校验器（口径 D34 / D35）。

只做十项可机械判定的检查，不调用第二个 AI、不联网、不读写数据库。
`validate()` 永远返回原因列表，不抛异常：答案再烂，也要让上层拿到「哪里不合格」，
而不是让流水线在解析阶段崩掉。

检查项（与 STEP-01 一一对应）：
    1. 省流条数 1~20，重复条目不合格
    2. 省流每条 10~30 字（去掉首尾空白后）
    3. 省流 / 影响 / 建议不得出现模糊措辞
    4. 省流不得把字数、行数、构建文件名当变化（有逐字证据支撑的除外）
    5. 证据必须非空，claim / quote / locator 齐全，quote 逐字存在于 locator 处
    6. 证据包有用户可见变化时，不能判 0 级还说「无可见变化」
    7. 仅有技术变化（tech_only）时说「无可见变化」，级别必须是 0（D29）
    8. level 必须是 0~3
    9. 规则初判 1/2 级且信号涉及重大主题时，major_topic.hit 必须为 true（D42）
    10. no_change_check.answer 非空；本轮不完整时不能回答「没有变化」（D27 / D24）
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------- 规则常量

# 展示给用户的字段里不许出现的模糊措辞（D35）。evidence.quote 是逐字原文，
# 允许出现这些词，所以本模块只扫省流 / 影响 / 建议，不扫证据。
FUZZY_WORDS = (
    "可能",
    "大概",
    "也许",
    "疑似",
    "无法确认",
    "具体位置不明",
    "一定程度上",
    "或许是",
)

# 「改了 N 个字 / N 行 / main.abc123.js」这类纯技术描述。命中后还要看有没有
# 证据支撑；只有在「既含技术量词、又找不到任何 evidence 支撑」时才判不合格。
# 数字 / 构建产物两个分支前的负向后顾是性能护栏：AI 输出异常时省流条目可能很长，
# 没有锚点会在长字母、长数字串上逐位回溯成 O(n²)（实测 4 万字符耗时 36 秒），
# 加上后只从词元边界开始尝试，正常文本的匹配结果不变。
TECH_QUANTIFIER_RE = re.compile(
    # 改了 12 个字 / 删除了 30 行 / 新增 5 个字符
    r"(?:改|修改|新增|删除|删掉|变更|变动|调整|更新)[了过]?\s*\d+\s*"
    r"(?:个)?(?:字|字符|行|字节)"
    # 12 个字的变化 / 30 行的差异
    r"|(?<![0-9])\d+\s*(?:个)?(?:字|字符|行|字节)\s*(?:的)?(?:改动|变化|修改|差异|变更)"
    # 任何「N 个字 / N 行 / N 字节」的量词
    r"|(?<![0-9])\d+\s*(?:个)?(?:字|字符|行|字节)"
    # main.js / main.abc123.js / chunk-vendor.css / index-4f2a.mjs
    r"|(?:main|index|app|chunk|vendor|runtime|polyfills)"
    r"(?:[.\-_][A-Za-z0-9_-]+)*\.(?:js|css|mjs)"
    # 任意带哈希的构建产物：vendor.abc123.js
    r"|(?<![A-Za-z0-9_.-])[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.[0-9a-f]{6,}\.(?:js|css|mjs)",
    re.I,
)

# 结论里出现这些写法，表示「没有用户可见变化」。用正则而不是固定子串：
# - 允许「任何 / 明显 / 用户可见的」等修饰；
# - 用负向后顾避开「有没有变化」「有无变化」「是否没有变化」「并不是没有变化」；
# - 不匹配「价格没有变化」这类只描述某个方面的句子（中间隔了内容词）。
NO_VISIBLE_CHANGE_RE = re.compile(
    r"(?<![有否])(?<!不是)(?<!并非)(?<!绝非)(?<!不算)"
    r"(?:"
    r"(?:没有|没|无)(?:发生|出现|检测到|发现)?(?:任何)?"
    r"(?:明显|显著|实质)?(?:用户可见的?|可见的?)?变化"
    r"|未(?:发现|检测到|见|发生)(?:任何)?(?:明显|显著|实质)?"
    r"(?:用户可见的?|可见的?)?变化"
    r")"
    r"(?!吗)"
)

# no_change_check.answer 里出现这些写法，表示 AI 在回答「这轮没有变化」。
# 同样用负向后顾避开「有没有变化 / 有无变化 / 是否没有变化」这类反问或否定。
NO_CHANGE_ANSWER_RE = re.compile(
    r"(?<![有否])(?<!不是)(?<!并非)(?<!绝非)(?<!不算)"
    r"(?:"
    r"(?:没有|没|无)(?:发生|出现|检测到|发现)?(?:任何)?"
    r"(?:明显|显著|实质)?(?:的)?变化"
    r"|未(?:发现|检测到|见|发生)(?:任何)?(?:明显|显著|实质)?(?:的)?变化"
    r"|(?:与|和)(?:上|前)一?轮(?:完全)?(?:一致|相同|一样)"
    r")"
    r"(?!吗)"
)

# D42 重大主题关键词。命中任何一个，规则初判为 1/2 级时 AI 必须把
# major_topic.hit 置为 true（逐条复核过）。
MAJOR_TOPIC_KEYWORDS = (
    "新模型",
    "发布",
    "价格",
    "计费",
    "额度",
    "限流",
    "rate limit",
    "接口",
    "契约",
    "下线",
    "废弃",
    "deprecat",
    "breaking",
)

SUMMARY_MIN_COUNT = 1
SUMMARY_MAX_COUNT = 20
SUMMARY_MIN_CHARS = 10
SUMMARY_MAX_CHARS = 30


# ---------------------------------------------------------------- 入口


def validate(answer: dict, *, package: dict, rule_level: int) -> list[str]:
    """返回不合格原因列表；空列表表示合格。

    答案或证据包无论是什么形状都不抛异常，只把问题变成原因返回。
    """
    data = _as_dict(answer)
    pkg = _as_dict(package)
    reasons: list[str] = []

    _check_summary_count(data, reasons)
    _check_summary_length(data, reasons)
    _check_fuzzy_words(data, reasons)
    _check_tech_quantifier(data, reasons)
    _check_evidence(data, pkg, reasons)
    _check_reverse_consistency(data, pkg, reasons)
    _check_tech_only_level(data, pkg, reasons)
    _check_level(data, reasons)
    _check_major_topic(data, pkg, rule_level, reasons)
    _check_no_change(data, pkg, reasons)

    return reasons


# ---------------------------------------------------------------- 通用小工具


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def _brief(value: object, limit: int = 60) -> str:
    """把任意值压成一句短的可读文本，避免原因里带出整段正文。"""
    if isinstance(value, str):
        text = value.strip().replace("\n", " ")
    else:
        try:
            text = repr(value)
        except Exception:
            text = type(value).__name__
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _add(reasons: list[str], message: str) -> None:
    if message not in reasons:
        reasons.append(message)


def _compact(text: str) -> str:
    """去掉所有空白，用于短语匹配（不改变原文，只用于判断）。"""
    return re.sub(r"\s+", "", text)


def _summary_points(answer: dict) -> list:
    value = answer.get("summary_points")
    return value if isinstance(value, list) else []


def _is_level(value: object, expected: int | None = None) -> bool:
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    if expected is None:
        return 0 <= value <= 3
    return value == expected


# ---------------------------------------------------------------- 1. 省流条数


def _check_summary_count(answer: dict, reasons: list[str]) -> None:
    value = answer.get("summary_points")
    if not isinstance(value, list):
        _add(reasons, "省流 summary_points 必须是列表")
        return

    count = len(value)
    if not (SUMMARY_MIN_COUNT <= count <= SUMMARY_MAX_COUNT):
        _add(
            reasons,
            f"省流条数必须是 {SUMMARY_MIN_COUNT}~{SUMMARY_MAX_COUNT} 条（当前 {count} 条）",
        )

    seen: set[str] = set()
    for index, point in enumerate(value, 1):
        if not isinstance(point, str):
            _add(reasons, f"省流第 {index} 条必须是字符串")
            continue
        key = point.strip()
        if key in seen:
            _add(reasons, f"省流条目重复：{_brief(key)}")
        else:
            seen.add(key)


# ---------------------------------------------------------------- 2. 省流字数


def _check_summary_length(answer: dict, reasons: list[str]) -> None:
    for index, point in enumerate(_summary_points(answer), 1):
        if not isinstance(point, str):
            continue
        length = len(point.strip())
        if not (SUMMARY_MIN_CHARS <= length <= SUMMARY_MAX_CHARS):
            _add(
                reasons,
                f"省流第 {index} 条字数 {length}，要求 "
                f"{SUMMARY_MIN_CHARS}~{SUMMARY_MAX_CHARS} 字",
            )


# ---------------------------------------------------------------- 3. 空话词


def _check_fuzzy_words(answer: dict, reasons: list[str]) -> None:
    for index, point in enumerate(_summary_points(answer), 1):
        if not isinstance(point, str):
            continue
        for word in FUZZY_WORDS:
            if word in point:
                _add(reasons, f"省流第 {index} 条含模糊措辞「{word}」")

    for key, label in (("impact", "影响"), ("advice", "建议")):
        value = answer.get(key)
        if not isinstance(value, str):
            continue
        for word in FUZZY_WORDS:
            if word in value:
                _add(reasons, f"{label}含模糊措辞「{word}」")


# ---------------------------------------------------------------- 4. 技术量词


def _check_tech_quantifier(answer: dict, reasons: list[str]) -> None:
    evidence = answer.get("evidence")
    for index, point in enumerate(_summary_points(answer), 1):
        if not isinstance(point, str):
            continue
        if not _tech_quantifiers(point):
            continue
        if _evidence_supports(point, evidence):
            continue
        _add(reasons, f"省流第 {index} 条把技术量词当变化且无证据支撑：{_brief(point)}")


def _tech_quantifiers(text: str) -> list[str]:
    """省流里的技术量词，排除「第 12 行」这种位置引用。"""
    found: list[str] = []
    for match in TECH_QUANTIFIER_RE.finditer(text):
        if _is_line_locator(text, match.start()):
            continue
        found.append(match.group(0).strip())
    return found


def _is_line_locator(text: str, start: int) -> bool:
    """「第 12 行」是位置，不是「改了 12 行」这种变化量。"""
    index = start - 1
    while index >= 0 and text[index].isspace():
        index -= 1
    return index >= 0 and text[index] == "第"


def _evidence_supports(point: str, evidence: object) -> bool:
    """省流里的技术描述有没有对应的证据条目。

    保守做法：只有证据的 claim / quote 与省流条目（或其中的技术片段）存在
    字面重合，才算「有支撑」。宁可漏放一条技术描述，也不误伤有证据的结论。
    「本次」这种过短的 claim 不算支撑，必须至少 4 个字或包含技术片段。
    """
    text = point.strip()
    if not text or not isinstance(evidence, list):
        return False

    tokens = _tech_quantifiers(text)
    if not tokens:
        return False

    for item in evidence:
        if not isinstance(item, dict):
            continue
        for key in ("claim", "quote"):
            candidate = item.get(key)
            if not isinstance(candidate, str):
                continue
            candidate = candidate.strip()
            if not candidate:
                continue
            if text in candidate:
                return True
            if len(candidate) >= 4 and candidate in text:
                return True
            if any(token in candidate for token in tokens):
                return True
    return False


# ---------------------------------------------------------------- 5. 证据可追溯


def _check_evidence(answer: dict, package: dict, reasons: list[str]) -> None:
    evidence = answer.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        _add(reasons, "证据不能为空：至少需要一条 claim / quote / locator")
        return

    texts = package.get("texts")
    if not isinstance(texts, dict):
        texts = {}
        _add(reasons, "证据包 texts 必须是 {locator: 原文} 字典")

    for index, item in enumerate(evidence, 1):
        if not isinstance(item, dict):
            _add(reasons, f"证据第 {index} 条必须是对象")
            continue

        claim = item.get("claim")
        quote = item.get("quote")
        locator = item.get("locator")

        missing = [
            name
            for name, value in (("claim", claim), ("quote", quote), ("locator", locator))
            if not isinstance(value, str) or not value.strip()
        ]
        if missing:
            _add(reasons, f"证据第 {index} 条缺少 {' / '.join(missing)}")
            continue

        if locator not in texts:
            _add(reasons, f"证据第 {index} 条 locator 不在证据包 texts 中：{_brief(locator)}")
            continue

        source = texts[locator]
        if not isinstance(source, str):
            _add(reasons, f"证据第 {index} 条 locator 对应原文不是字符串：{_brief(locator)}")
            continue

        # 只放宽首尾空白；中间必须逐字一致，不做模糊匹配。
        if quote.strip() not in source:
            _add(reasons, f"证据第 {index} 条 quote 不是 locator 处的逐字原文：{_brief(locator)}")


# ---------------------------------------------------------------- 6/7. 反向一致性


def _check_reverse_consistency(answer: dict, package: dict, reasons: list[str]) -> None:
    visible = package.get("visible_changes")
    if not isinstance(visible, list):
        return
    visible_texts = [item.strip() for item in visible if isinstance(item, str) and item.strip()]
    if not visible_texts:
        return
    if not _is_level(answer.get("level"), 0):
        return

    label, phrase = _find_no_visible_change(answer)
    if phrase:
        _add(
            reasons,
            f"证据包有 {len(visible_texts)} 项用户可见变化，"
            f"结论（{label}）却说「{phrase}」并判 0 级",
        )


def _check_tech_only_level(answer: dict, package: dict, reasons: list[str]) -> None:
    if package.get("tech_only") is not True:
        return

    label, phrase = _find_no_visible_change(answer)
    if not phrase:
        return
    if _is_level(answer.get("level"), 0):
        return

    _add(
        reasons,
        f"证据包只有技术变化（tech_only），结论（{label}）说「{phrase}」时"
        f"级别必须是 0（当前 {_brief(answer.get('level'))}）",
    )


def _conclusion_texts(answer: dict) -> list[tuple[str, str]]:
    """会展示给用户的结论性文本：省流、影响、建议、详细分析、D27 回答。"""
    out: list[tuple[str, str]] = []
    for index, point in enumerate(_summary_points(answer), 1):
        if isinstance(point, str):
            out.append((f"省流第 {index} 条", point))

    for key, label in (("impact", "影响"), ("advice", "建议")):
        value = answer.get(key)
        if isinstance(value, str):
            out.append((label, value))

    analysis = _as_dict(answer.get("analysis"))
    for index, section in enumerate(_as_list(analysis.get("sections")), 1):
        if not isinstance(section, dict):
            continue
        title = section.get("title")
        if isinstance(title, str):
            out.append((f"分析第 {index} 节标题", title))
        text = section.get("text")
        if isinstance(text, str):
            out.append((f"分析第 {index} 节正文", text))

    check = _as_dict(answer.get("no_change_check"))
    check_answer = check.get("answer")
    if isinstance(check_answer, str):
        out.append(("反向核对", check_answer))
    return out


def _find_no_visible_change(answer: dict) -> tuple[str, str]:
    for label, text in _conclusion_texts(answer):
        phrase = _regex_hit(text, NO_VISIBLE_CHANGE_RE)
        if phrase:
            return label, phrase
    return "", ""


def _regex_hit(text: str, pattern: re.Pattern[str]) -> str:
    """去掉空白后做正则匹配；返回命中的原文片段。"""
    match = pattern.search(_compact(text))
    return match.group(0) if match else ""


# ---------------------------------------------------------------- 8. 级别


def _check_level(answer: dict, reasons: list[str]) -> None:
    level = answer.get("level")
    if not _is_level(level):
        _add(reasons, f"level 必须是 0~3 的整数（当前 {_brief(level)}）")


# ---------------------------------------------------------------- 9. D42 重大主题


def _check_major_topic(
    answer: dict, package: dict, rule_level: int, reasons: list[str]
) -> None:
    if rule_level not in (1, 2):
        return

    hits = _major_topic_hits(_signal_text(package.get("signals")))
    if not hits:
        return

    major = answer.get("major_topic")
    hit = major.get("hit") if isinstance(major, dict) else None
    if hit is True:
        return

    _add(
        reasons,
        f"规则初判为 {rule_level} 级且信号出现重大主题关键词（{'、'.join(hits)}），"
        "major_topic.hit 必须为 true",
    )


# 信号里真正承载「变化内容」的字段，按优先级排列。
_CONTENT_FIELD_GROUPS = (
    # sensitive_text 是比对层给出的全量差异；只用 added_lines / removed_lines
    # （前 20 行）会让第 25 行才出现的「新模型 / 价格 / 限流」绕过 D42 复核闸门。
    ("sensitive_text",),
    ("added_lines", "removed_lines"),
    ("added", "removed"),
    ("before", "after"),
)


def _signal_text(signals: object) -> str:
    if not isinstance(signals, list):
        return ""
    parts: list[str] = []
    for signal in signals:
        parts.extend(_signal_strings(signal))
    return " ".join(parts)


def _signal_strings(signal: object) -> list[str]:
    """优先看真正变化的内容；没有内容字段时才看 detail 等元数据。

    compare 的 banner / frontend_visible 信号里，detail 是「新增 N 条、下线 0 条」
    这类统计文案；直接扫会把「下线 0 条」误当成重大主题。
    """
    if not isinstance(signal, dict):
        return _strings_in(signal)

    for keys in _CONTENT_FIELD_GROUPS:
        if any(key in signal for key in keys):
            content: list[str] = []
            for key in keys:
                content.extend(_strings_in(signal.get(key)))
            # 空字符串不算「有内容」：否则 sensitive_text="" 会短路，让后面的
            # added_lines / before/after 永远轮不到。
            content = [item for item in content if item.strip()]
            if content:
                return content
    return _strings_in(signal)


def _strings_in(value: object, depth: int = 0) -> list[str]:
    """递归取出信号里的所有字符串，避免漏掉 added_lines 这类嵌套字段。"""
    if depth > 6:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(_strings_in(item, depth + 1))
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out.extend(_strings_in(item, depth + 1))
        return out
    return []


def _major_topic_hits(text: str) -> list[str]:
    # rate_limit / rate-limit 和 rate limit 视为同一个词。
    normalized = re.sub(r"[\s_\-]+", " ", text.lower())
    return [keyword for keyword in MAJOR_TOPIC_KEYWORDS if keyword.lower() in normalized]


# ---------------------------------------------------------------- 10. D27 反向核对


def _check_no_change(answer: dict, package: dict, reasons: list[str]) -> None:
    check = answer.get("no_change_check")
    if not isinstance(check, dict):
        _add(reasons, "no_change_check 必须是对象，且 answer 不能为空")
        return

    text = check.get("answer")
    if not isinstance(text, str) or not text.strip():
        _add(reasons, "no_change_check.answer 不能为空")
        return

    # 只有全部比完且全部成功时才允许说「这轮没有变化」（D24）。
    if package.get("complete") is True:
        return

    phrase = _regex_hit(text, NO_CHANGE_ANSWER_RE)
    if phrase:
        _add(reasons, f"本轮没有比完（complete=false），不能回答「{phrase}」")
