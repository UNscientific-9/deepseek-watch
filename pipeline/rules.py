"""统一规则引擎：所有来源共用一套 0/1/2/3 判级。

设计（2026-12-01 口径 D7）：
    - 全项目只有这一套规则，不再分「文档站一套、前端一套」。
    - 纯函数、不联网、不调模型，可以单独跑测试。
    - 规则给的是「初判」，AI 是终审；终审（含升降级）见 judge.py。

四个级别：
    3 重要   —— 价格 / 计费 / 限流 / 错误码 / 接口契约 / 发版 / 新页面 / 指纹变化
    2 值得看 —— 普通页面实质内容变化（>=30 字）、页面下线、前端有用户可见改动
    1 轻微   —— 纯措辞、仅技术变化（未提取到用户可见文案）、App 版本号变化
    0 噪音   —— 纯重建 / 缓存抖动（文件名哈希变了但正文没动）
"""

from __future__ import annotations

import difflib
import re

from .levels import (LEVEL_IMPORTANT, LEVEL_MINOR, LEVEL_NOISE,
                     LEVEL_NOTABLE)

# ---------------------------------------------------------------- 判定要素

# 关键页面：改一个字都可能影响接入或成本
KEY_PAGE_MARKERS = (
    "/quick_start/pricing",
    "/quick_start/rate_limit",
    "/quick_start/error_codes",
    "/quick_start/token_usage",
    "/updates",
    "/api/",
)

# 普通页面里出现这些，同样升级为「重要」
SENSITIVE_PATTERNS = (
    (re.compile(r"元\s*/\s*百万|/百万\s*tokens|美元|USD\s*\$?\s*\d", re.I), "金额"),
    (re.compile(r"deepseek-(flash|v4|chat|reasoner|v\d)", re.I), "模型名"),
    (re.compile(r"下线|停用|废弃|不再支持|deprecat|sunset|end of life", re.I), "功能下线"),
    (re.compile(r"限流|速率限制|rate\s*limit|\bRPM\b|\bTPM\b|\b429\b", re.I), "限流"),
    (re.compile(r"错误码|error\s*code|状态码|status\s*(?:code)?\s*[45]\d\d|\bHTTP\s*[45]\d\d", re.I),
     "错误码"),
)

# 正文改动小于这个字数、又不涉及敏感主题 → 视为措辞微调
TRIVIAL_TEXT_CHARS = 30

_NUM_UNIT_RE = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:元|美元|万|亿|K|M|G|KB|MB|GB|tokens?|次|秒|毫秒|ms|分钟|小时|%|RPM|TPM|QPS)"
    r"(?![0-9A-Za-z])",
    re.I,
)
_CONTEXT_RE = re.compile(r"(?:上下文|context|最大输出|max\s*output)[^\n。]{0,40}?\d", re.I)
_DIGITS_RE = re.compile(r"\d+(?:\.\d+)?")

# 固定级别的来源类型
_KIND_LEVEL = {
    "new_page": (LEVEL_IMPORTANT, "出现新页面"),
    "gone_page": (LEVEL_NOTABLE, "页面消失"),
    "fingerprint_change": (LEVEL_IMPORTANT, "模型指纹变化（后端换了模型）"),
    "model_version_change": (LEVEL_IMPORTANT, "价格页模型版本变化"),
    "catalog_change": (LEVEL_IMPORTANT, "模型目录增减"),
    "release": (LEVEL_IMPORTANT, "官方发版"),
    "app_version": (LEVEL_MINOR, "手机 App 版本更新"),
    "commits": (LEVEL_MINOR, "DSH 仓库有新的提交"),
    "commits_release": (LEVEL_NOTABLE, "DSH 发版提交"),
    "desktop_release": (LEVEL_NOTABLE, "DSH 桌面客户端发布"),
    "banner": (LEVEL_NOTABLE, "Platform 公告变化"),
    "frontend_visible": (LEVEL_NOTABLE, "前端有用户可见改动"),
    "frontend_tech": (LEVEL_MINOR, "仅技术变化，未提取到用户可见文案"),
    # 旧 CONTRACT 里的合法 kind。现在抓取失败走的是状态（D15），这个映射留着
    # 是因为丢掉它会让「抓取失败」静默掉进兜底分支变成 1 级轻微、还照样推送。
    "fetch_error": (LEVEL_NOTABLE, "抓取失败，监控可能变瞎"),
}


def page_class(url: str) -> str:
    """页面类别：key / regular / marketing。"""
    u = (url or "").lower()
    if "www.deepseek.com" in u:
        return "marketing"
    for marker in KEY_PAGE_MARKERS:
        if marker in u:
            return "key"
    return "regular"


def changed_blob(sig: dict) -> str:
    """敏感主题只看「这次变了的那几行」，不扫整页正文。

    整页里本来就写着「限流」「错误码」「429」的页面，改一个标点就被升成 3 级——
    那是假警报。用户真正在意的是新增/删掉的内容里有没有涉及这些主题。
    优先用比对层给出的全量差异文本（sensitive_text）：added_lines / removed_lines
    只保留前 20 行给展示用，拿它们做主题判定会漏掉后面几十行里的「价格」「限流」。
    """
    full = str(sig.get("sensitive_text") or "")
    if full:
        return full
    lines = [str(x) for x in (sig.get("added_lines") or ())]
    lines += [str(x) for x in (sig.get("removed_lines") or ())]
    if lines:
        return " ".join(lines)
    return " ".join(str(sig.get(k) or "") for k in ("detail", "before", "after"))


def has_sensitive(text: str) -> list[str]:
    """命中的敏感主题（人话），用于升级级别与写理由。"""
    hits: list[str] = []
    for pattern, label in SENSITIVE_PATTERNS:
        if pattern.search(text or ""):
            hits.append(label)
    return hits


def _text_changed_chars(sig: dict) -> int:
    """按 before/after 的真实字符差异计数；拿不到原文时退回采集值。"""
    before = str(sig.get("before") or "")
    after = str(sig.get("after") or "")
    if before or after:
        changed = 0
        matcher = difflib.SequenceMatcher(None, before, after)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != "equal":
                changed += max(i2 - i1, j2 - j1)
        return changed
    return int(sig.get("text_changed_chars") or 0)


def _numeric_change(sig: dict) -> bool:
    """正文改动里是否出现数字/单位变化（关键页面的短改动专用）。"""
    before = str(sig.get("before") or "")
    after = str(sig.get("after") or "")
    text = before + " " + after
    if _NUM_UNIT_RE.search(text) or _CONTEXT_RE.search(text):
        return True
    nums_before = _DIGITS_RE.findall(before)
    nums_after = _DIGITS_RE.findall(after)
    return bool(nums_before and nums_after and nums_before != nums_after)


def signal_level(sig: dict) -> tuple[int, str]:
    """单条信号 -> (level, 人话理由)。"""
    kind = str(sig.get("kind") or "")
    page = str(sig.get("page") or sig.get("asset") or "")
    cls = page_class(page)
    blob = changed_blob(sig)

    if kind in _KIND_LEVEL:
        lvl, why = _KIND_LEVEL[kind]
        return lvl, f"{why}：{page}" if page else why

    if kind == "page_text":
        chars = _text_changed_chars(sig)
        sens = has_sensitive(blob)
        if chars < TRIVIAL_TEXT_CHARS:
            if sens:
                return LEVEL_IMPORTANT, "措辞级改动但涉及" + "、".join(sens)
            if cls == "key" and _numeric_change(sig):
                return LEVEL_IMPORTANT, f"关键页面数字/额度变化（{chars} 字）"
            return LEVEL_MINOR, f"文字微调（{chars} 字）"
        if cls == "key":
            return LEVEL_IMPORTANT, f"关键页面正文变化（{chars} 字）"
        if sens:
            return LEVEL_IMPORTANT, "正文变化且涉及" + "、".join(sens)
        return LEVEL_NOTABLE, f"正文变化 {chars} 字"

    if kind in ("asset_url", "asset_content"):
        # 纯重建：带哈希的文件名变了、而且**内容逐字节核对过**才配得上 0 级（D29）。
        # 只比文件名不给 0 级：真内容改了却被当重建，是最严重的那种漏报（D0-1）。
        if (kind == "asset_url" and sig.get("action") == "rename"
                and sig.get("ref_kind") not in ("img", "other")):
            if sig.get("content_verified"):
                return LEVEL_NOISE, "前端资源改名（内容逐字节一致，站点重新构建）"
            # 只比过文件名、没比过内容：按旧口径算 1 级，不许当噪音静默掉。
            return LEVEL_MINOR, "前端资源改名（内容未核对，不能当纯重建）"
        if kind == "asset_url" and sig.get("action") == "remove":
            # 前端文件不再被引用只是发版换了文件名，不是「功能下线」：
            # 用户口径见 D43：按 1 级处理、按 D11 正常推送（不为它单开不打扰）。
            # 不能拿 detail 里的「下线」二字去命中敏感词。
            return LEVEL_MINOR, "前端资源下线（文件不再被页面引用）"
        sens = has_sensitive(blob)
        if sens:
            return LEVEL_IMPORTANT, "前端资源涉及" + "、".join(sens)
        if cls == "key":
            return LEVEL_NOTABLE, "关键页面前端资源变化"
        return LEVEL_MINOR, "前端资源变化"

    if kind == "page_html":
        if sig.get("parse_failed"):
            # D17：抓到了但抽不出正文，就不能说「正文没变」，更不能当噪音。
            return LEVEL_NOTABLE, "页面结构可能大改，本次正文抽取失败"
        if sig.get("refs_only") and sig.get("content_verified"):
            return LEVEL_NOISE, "页面 HTML 变化仅资源文件名（内容逐字节一致，站点重新构建）"
        if sig.get("refs_only"):
            # 只比过文件名、没比过内容：按旧口径算轻微，不许当噪音静默掉。
            return LEVEL_MINOR, "页面 HTML 变化仅资源文件名（内容未核对）"
        if cls == "key":
            return LEVEL_NOTABLE, "关键页面 HTML 变化（正文未变）"
        return LEVEL_MINOR, "页面 HTML 变化（正文未变）"

    return LEVEL_MINOR, f"其它信号 {kind}"


def decide(signals: list[dict]) -> dict:
    """输入一组信号，输出 {"level", "reasons", "by_level"}。取最高级别。"""
    if not signals:
        return {"level": LEVEL_NOISE, "reasons": ["没有检测到变化"], "by_level": {}}

    best = LEVEL_NOISE
    reasons: list[str] = []
    by_level: dict[int, int] = {}
    pages_with_text = {s.get("page") for s in signals if s.get("kind") == "page_text"}

    for sig in signals:
        # 同一页已有正文信号时，HTML 哈希信号不再单独算一遍
        if sig.get("kind") == "page_html" and sig.get("page") in pages_with_text:
            continue
        lvl, why = signal_level(sig)
        by_level[lvl] = by_level.get(lvl, 0) + 1
        best = max(best, lvl)
        if why not in reasons:
            reasons.append(why)

    return {"level": best, "reasons": reasons[:5], "by_level": by_level}


def should_push(level: int) -> bool:
    """是否推送（邮件 / QQ）。0 级不推送，但照常上站归档。"""
    from .levels import PUSH_MIN_LEVEL
    return int(level) >= PUSH_MIN_LEVEL
