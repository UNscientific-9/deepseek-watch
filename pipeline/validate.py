"""判读答案的形状校验（2026-12-10 大幅瘦身，771 → 约 170 行）。

只做一件事：保证落库 / 上站 / 通知拿到的字段存在、类型对得上。
写得够不够具体、省流几条、结论多长、级别准不准 —— 全部交给判读提示词，
由模型自己把握，代码不再打分。

为什么砍掉质量检查（用户 2026-12-10 拍板「把 diff 交给模型，不再替它兜底」）：
质量检查误杀的代价是「一条真实变化永远不上站」，放过的代价只是「措辞一般」。
两者不对称；而检查器自己出问题（规则和提示词不同步、字数卡太死、白名单漏了新
类型）的频率，比模型写坏答案高得多——防模型出问题的装置比模型更容易出问题。

保留的理由只有一条：publish / notify / 站点直接按下标取这些字段，缺一个就是线上
500 或空卡片，所以形状必须挡在落库之前。
"""

from __future__ import annotations

import re

# 展示给用户的字段里不想要的模糊措辞（D35）。现在只用于 judge_answers 生成
# 免模型的直接答案时避开这些词，不再作为校验项。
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

# 省流单条的最短字数：judge_answers 生成直接答案时用它决定要不要补一句，
# 不再作为校验项（上限、条数、段数对齐全部删掉）。
SUMMARY_MIN_CHARS = 5

# 空泛标题（2026-12-03 用户拍板）：标题必须含具体对象（页面名 / 接口名 / 功能名 / 版本号）。
# 现在只用于 judge_answers 生成直接答案时避开这几类写法，不再拦模型的答案。
VAGUE_TITLE_PATTERNS = (
    # 「XX 页面更新」「XX 页面有变化」：只说了对象，没说变了什么
    re.compile(r"页面(?:已|有)?(?:更新|变化|改动)[。.]?$"),
    # 「检测到 3 处变化」「检测到若干变化」「检测到变化」
    re.compile(r"检测到\s*(?:\d+\s*处?|若干处?|多处?|一些)?\s*(?:变化|改动|更新)"),
    # 「界面变化无法确认」
    re.compile(r"无法确认"),
    # 「仅有技术变化」「只有技术层面改动」「纯技术变化」
    re.compile(r"(?:仅|只|纯)(?:有|是)?(?:技术(?:变化|变更|改动)|技术层面)"),
    # 整条标题只有「更新 / 有变化 / 内容更新」这种没有对象的说法
    re.compile(r"^(?:内容|页面)?(?:有)?(?:更新|变化|改动)$"),
)

# 对外标题（省流第 1 条）里不想要的原文碎片：站点 / RSS / 邮件 / QQ 首行都用它。
# 同样只用于 judge_answers 生成直接答案时避开，不再拦模型的答案。
RAW_TITLE_PATTERNS = (
    re.compile(r"[\u3040-\u30ff\uac00-\ud7af]"),
    re.compile(r"\.(?:js|css|mjs)\b|_next/|/static/"),
    re.compile(r"\b[0-9a-f]{8,}\b"),
    re.compile(r"\d[\d,]*\s*(?:字节|KB|MB|kB)"),
)

# 省流字数按中文习惯数「字」：汉字 1 个算 1 字，连续的英文 / 数字串算 1 个字，
# 中文标点与空白不计数（2026-12-03 用户拍板，口径 D34）。直接用 len() 会把
# tool_update / addition-only / 24.4 逐字母算成十几个字，正常的短句也被判超长。
_CJK_IDEOGRAPH = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK_PUNCT = re.compile(r"[\u3000-\u303f\uff00-\uffef]")


def count_summary_chars(text: str) -> int:
    """按中文习惯数省流字数：汉字 1 个 1 字，连续英文 / 数字串 1 个字，标点空白不算。"""
    total = 0
    in_run = False
    for char in text:
        if _CJK_IDEOGRAPH.match(char):
            total += 1
            in_run = False
        elif char.isspace() or _CJK_PUNCT.match(char):
            in_run = False
        elif not in_run:
            total += 1
            in_run = True
    return total


# ---------------------------------------------------------------- 入口

# 下游直接取用的字段：publish / notify / 站点缺一个就渲染不出来。
REQUIRED_FIELDS = ("level", "title", "summary_points", "conclusion",
                   "analysis", "impacts", "evidence")

# 判读结果落库 / 上站前的密钥模式扫描（SEC-1）：扫描所有会进入站点 / RSS / 邮件
# 的模型文本，包括 evidence.quote（引文同样上站）与旧版 analysis.impact/advice。
_SECRET_PATTERNS = (
    ("私钥", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("API key", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}")),
    ("Bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{20,}=*", re.I)),
    ("云访问密钥", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
)

# 「疑似密钥赋值」按「字段名 + 值形态」逐条判断，不再用一条全局正则硬扫：
#  - 字段名兼容 camelCase / snake_case / 前缀（clientSecret、dbPassword、myApiKey）；
#  - 值允许 base64 `=` 填充；太短（<20）不当密钥，避免把文档占位符和路由名误杀；
#  - 排除 JS 成员表达式（i.projectsDshKeyNotAllowed2）、路径/URL 和常见占位词。
_ASSIGN_RE = re.compile(
    r"(?P<name>[A-Za-z_$][A-Za-z0-9_$.-]*)\s*[:=]\s*"
    r"(?P<value>\"[^\"\n]{1,500}\"|'[^'\n]{1,500}'|[^\s,;)}\]]+)")
_ASSIGN_KEYWORDS = ("apikey", "accesstoken", "secret", "password", "passwd")
_SECRET_VALUE_RE = re.compile(r"[A-Za-z0-9._~+/=-]{20,}$")
_MEMBER_EXPR_RE = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+$")
_PLACEHOLDER_HINTS = (
    "your", "example", "placeholder", "changeme", "change_me", "dummy",
    "sample", "xxxx", "here", "todo", "redacted", "***",
)


def _looks_secret_assignment(text: str) -> bool:
    for match in _ASSIGN_RE.finditer(text):
        name = re.sub(r"[^a-z0-9]", "", match.group("name").lower())
        if not name.endswith(_ASSIGN_KEYWORDS):
            continue
        raw = match.group("value")
        quoted = len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'"
        value = raw[1:-1] if quoted else raw
        if len(value) < 20 or not _SECRET_VALUE_RE.fullmatch(value):
            continue
        if value.startswith(("/", "./", "../", "http://", "https://")):
            continue
        low = value.lower()
        if any(hint in low for hint in _PLACEHOLDER_HINTS):
            continue
        if _MEMBER_EXPR_RE.fullmatch(value) and len(value) < 120:
            continue
        return True
    return False


def secret_leaks(answer: dict) -> list[str]:
    """返回疑似密钥泄露的位置与类型（不返回密钥原文）；空列表表示未命中。"""
    data = _as_dict(answer)
    fields: list[tuple[str, str]] = []

    def add(path: str, value: object) -> None:
        if isinstance(value, str) and value:
            fields.append((path, value))

    add("title", data.get("title"))
    add("conclusion", data.get("conclusion"))
    for key in ("summary_points", "impacts", "impact", "advice"):
        value = data.get(key)
        if isinstance(value, list):
            for index, item in enumerate(value, 1):
                add(f"{key}[{index}]", item)
        else:
            add(key, value)
    analysis = data.get("analysis")
    if isinstance(analysis, dict):
        for key in ("impact", "advice"):
            add("analysis." + key, analysis.get(key))
    sections = analysis.get("sections") if isinstance(analysis, dict) else None
    if isinstance(sections, list):
        for index, section in enumerate(sections, 1):
            if isinstance(section, dict):
                add(f"analysis.sections[{index}].title", section.get("title"))
                add(f"analysis.sections[{index}].text", section.get("text"))
    evidence = data.get("evidence")
    if isinstance(evidence, list):
        for index, item in enumerate(evidence, 1):
            if isinstance(item, dict):
                add(f"evidence[{index}].claim", item.get("claim"))
                add(f"evidence[{index}].quote", item.get("quote"))
    no_change = data.get("no_change_check")
    if isinstance(no_change, dict):
        add("no_change_check.answer", no_change.get("answer"))
        basis = no_change.get("basis")
        if isinstance(basis, list):
            for index, item in enumerate(basis, 1):
                add(f"no_change_check.basis[{index}]", item)
    major = data.get("major_topic")
    if isinstance(major, dict):
        add("major_topic.why", major.get("why"))
    hits: list[str] = []
    for path, text in fields:
        matched = False
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                hits.append(path + "（" + label + "）")
                matched = True
                break
        if not matched and _looks_secret_assignment(text):
            hits.append(path + "（疑似密钥赋值）")
    return hits


def validate(answer: dict) -> list[str]:
    """返回形状不合格的原因列表；空列表表示可以落库。"""
    data = _as_dict(answer)
    reasons: list[str] = []
    for key in REQUIRED_FIELDS:
        if key not in data:
            _add(reasons, "缺少字段 " + key)
    if not _is_level(data.get("level")):
        _add(reasons, "level 必须是 0~3 的整数（当前 %r）" % (data.get("level"),))
    for key in ("title", "conclusion"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            _add(reasons, key + " 必须是非空字符串")
    summary_points = data.get("summary_points")
    if not isinstance(summary_points, list) or not any(
            isinstance(item, str) and item.strip() for item in summary_points):
        _add(reasons, "summary_points 必须是非空列表，且至少有一条非空字符串")
    analysis = data.get("analysis")
    sections = analysis.get("sections") if isinstance(analysis, dict) else None
    if not isinstance(sections, list) or not sections:
        _add(reasons, "analysis.sections 必须是非空列表")
    elif any(not isinstance(item, dict) or not str(item.get("text") or "").strip()
             for item in sections):
        _add(reasons, "analysis.sections 每段都要有 text")
    for key in ("impacts", "evidence"):
        if not isinstance(data.get(key), list):
            _add(reasons, key + " 必须是列表")
    return reasons


# ---------------------------------------------------------------- 小工具


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _add(reasons: list[str], message: str) -> None:
    if message not in reasons:
        reasons.append(message)


def _is_level(value: object, expected: int | None = None) -> bool:
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    if expected is None:
        return 0 <= value <= 3
    return value == expected
