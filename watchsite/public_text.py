"""公共文案门禁：拦截会展示给读者的模糊措辞。

只做文本判断，不访问网络、不读写生产数据。调用方可以是：
- watchsite.recheck_verdict（verdict 的 title/summary/impact/action/reason/basis 等）
- watchsite.recheck_apply（写回事件前的旧文案/新文案检查）
- 后续 watchsite.push / collect 的发布前检查

明确豁免（允许出现“无法确认”）的字段：
- payload.analysis.evidence_gaps
- payload.recheck.limitations
- payload.recheck.checks
- payload.analysis.model_note
"""

from __future__ import annotations

import re
import unicodedata

# 公共字段路径清单（scan_event 会按这些路径扫描；[] 表示逐项扫描）
PUBLIC_FIELDS = (
    "title",
    "summary",
    "impact",
    "action",
    "payload.what_changed",
    "payload.analysis.headline",
    "payload.analysis.tldr",
    "payload.analysis.tldr_points[]",
    "payload.analysis.overview",
    "payload.analysis.sections[].title",
    "payload.analysis.sections[].paragraphs[]",
    "payload.analysis.visible_changes[]",
    "payload.analysis.impact",
    "payload.analysis.action",
    "payload.recheck.basis",
    "payload.recheck.reason",
    "payload.recheck.level_suggestion.reason",
    "payload.recheck.evidence[].finding",
    "payload.changes[].preview",
    "changes_detail[].bullets[]",
    "changes_detail[].note",
)

# 精确词表（匹配前先做 NFKC、去零宽、CJK 间空白压缩）
EXACT_VAGUE_TERMS = (
    "具体可见效果尚待核对",
    "尚待核对",
    "尚待核实",
    "尚待确认",
    "尚待核對",
    "尚待核實",
    "尚待確認",
    "尚待进一步核实",
    "尚待进一步确认",
    "尚待进一步核对",
    "待核对",
    "待核实",
    "待核實",
    "待确认",
    "待確認",
    "有待核对",
    "有待核实",
    "有待确认",
    "有待進一步核實",
    "有待进一步观察",
    "有待后续观察",
    "尚待观察",
    "仍待观察",
    "仍需核对",
    "仍需核实",
    "还需核对",
    "还需核实",
    "需要进一步核实",
    "需进一步核实",
    "需要进一步确认",
    "需进一步确认",
    "无法确认",
    "无法核实",
    "无法验证",
    "无法判断",
    "无法判定",
    "无法确定",
    "无法定位",
    "无法查证",
    "未能确认",
    "未能核实",
    "未能验证",
    "未能判断",
    "未能确定",
    "未能定位",
    "無法確認",
    "無法核實",
    "無法驗證",
    "無法判斷",
    "無法判定",
    "無法確定",
    "無法定位",
    "無法查證",
    "未能確認",
    "未能核實",
    "未能判斷",
    "未能確定",
    "不能确认",
    "不能核实",
    "不能判断",
    "不能确定",
    "不能定位",
    "难以确认",
    "难以判断",
    "难以确定",
    "难以定位",
    "尚未确认",
    "尚未核实",
    "暂未确认",
    "暂未核实",
    "未确认",
    "未核实",
    "不确定",
    "不明确",
    "不清楚",
    "存疑",
    "待定",
    "尚无定论",
    "未有定论",
    "没有定论",
    "尚未有结论",
    "未有结论",
    "没有结论",
    "未得出结论",
    "尚不明确",
    "尚不清楚",
    "暂不明确",
    "暂不清楚",
    "无法看出",
    "无法看清",
    "看不出具体变化",
    "具体细节未知",
    "具体以实际页面为准",
    "无法给出结论",
    "不能下结论",
    "无法下结论",
    "结论待定",
    # 英文按短语匹配；不拦 confirm/unknown 等单词，避免误伤“confirm password”“unknown device”
    "to be confirmed",
    "tbd",
    "pending confirmation",
    "pending verification",
    "unable to confirm",
    "unable to verify",
    "unable to determine",
    "cannot confirm",
    "cannot verify",
    "cannot determine",
    "cannot be confirmed",
    "cannot be verified",
    "cannot be determined",
    "could not confirm",
    "could not be confirmed",
    "could not be verified",
    "could not be determined",
    "can't confirm",
    "can't verify",
    "can't determine",
    "not yet confirmed",
    "not confirmed",
    "remains uncertain",
    "remains unconfirmed",
    "still unconfirmed",
    "is uncertain",
    "unclear whether",
    "unclear what",
    "unclear which",
    "to be verified",
    "to be determined",
    "pending review",
    "needs verification",
    "needs confirmation",
    "awaiting confirmation",
    "awaiting verification",
)

_SORTED_TERMS = tuple(sorted(EXACT_VAGUE_TERMS, key=len, reverse=True))

_CJK_JOIN_RE = re.compile(
    r"(?<=[\u4e00-\u9fff])[\s·•・\-—_/（）()【】\[\]「」『』:：、，,]+(?=[\u4e00-\u9fff])"
)
_EN_JOIN_RE = re.compile(r"(?<=[a-z])[_-](?=[a-z])")
_ZERO_WIDTH_RE = re.compile(
    r"[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]"
)

# 同义改写模式：对象（变化/效果/位置…）+ 含糊动作（尚待核对/无法判断…）。
_OBJECT = r"(?:变化|改动|更新|效果|影响|位置|内容|细节|界面|情况|范围|结果|表现)"
_VERB = (
    r"(?:核对|核對|核实|核實|确认|確認|判断|判斷|定位|确定|確定|查证|查證|验证|驗證|"
    r"观察|觀察|看清|看出)"
)
_WEAK = (
    r"(?:尚待|有待|仍待|待|仍需|还需|需要进一步|需进一步|尚未|暂未|暫未|"
    r"无法|無法|不能|难以|難以|未能|未予|未做|未完成)"
)
_MOD = r"(?:进一步|進一步|后续|後續|逐一|再次|深入|重新)?"
_SYNONYM_PATTERNS = (
    re.compile(_OBJECT + r"[^。；;]{0,16}" + _WEAK + _MOD + _VERB),
    re.compile(_WEAK + _MOD + _VERB + r"[^。；;]{0,16}" + _OBJECT),
    re.compile(r"(?:暂时|暫時|目前|当前|當前|仍|尚)[^。；;]{0,10}(?:无法|無法|不能|难以|難以|未能)(?:看出|看清|确认|確認|判断|判斷|说明|說明)"),
    re.compile(r"(?:暂时|暫時|目前|当前|當前|仍|尚)[^。；;]{0,10}(?:看不出|看不清|说不清)"),
    re.compile(r"(?:具体|具體|实际|實際)?(?:细节|細節|情况|情況|内容|內容|效果|位置|影响|影響|范围|範圍|结果|結果)[^。；;]{0,6}(?:未知|不清楚|不明确|不明確|待定)"),
    re.compile(r"(?:有待|需要)(?:进一步|進一步)?(?:观察|觀察|核实|核實|确认|確認|查证|查證)"),
    # “无法逐一确认 / 不能准确判断”这类中间插了状语的写法
    re.compile(r"(?:无法|無法|不能|难以|難以)[^。；;]{0,6}" + _VERB),
    re.compile(r"(?:尚无|尚無|未有|没有|沒有|未得出)(?:明确|明確)?(?:定论|定論|结论|結論)"),
)


def normalize_text(text: object) -> str:
    """NFKC、去零宽/方向控制符、全角转半角、英文小写、拆字分隔符压缩。"""
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = _ZERO_WIDTH_RE.sub("", value)
    value = value.replace("\u3000", " ")
    value = re.sub(r"[ \t\r\n]+", " ", value).strip().lower()
    value = _CJK_JOIN_RE.sub("", value)  # “尚 待-核_对” → “尚待核对”
    value = _EN_JOIN_RE.sub(" ", value)  # “unable_to_confirm” → “unable to confirm”
    return value


def _match_term(text: object) -> str:
    """返回命中的第一个模糊词；没有命中返回空串。"""
    value = normalize_text(text)
    if not value:
        return ""
    for term in _SORTED_TERMS:
        if term.lower() in value:
            return term
    for pattern in _SYNONYM_PATTERNS:
        match = pattern.search(value)
        if match:
            return match.group(0)
    return ""


def text_problem(text: object) -> str:
    """公共文案问题描述；空串表示通过。"""
    term = _match_term(text)
    return f"含模糊措辞「{term}」" if term else ""


def _scan_text(out: list[dict], path: str, value: object) -> None:
    if not isinstance(value, str):
        return
    term = _match_term(value)
    if not term:
        return
    out.append(
        {
            "path": path,
            "term": term,
            "message": f"{path} 含模糊措辞「{term}」",
            "text": value[:300],
        }
    )


def _scan_list(out: list[dict], path: str, value: object) -> None:
    if isinstance(value, str):
        _scan_text(out, path, value)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, str):
                _scan_text(out, f"{path}[{index}]", item)


def _scan_analysis(out: list[dict], analysis: object) -> None:
    if not isinstance(analysis, dict):
        return
    base = "payload.analysis"
    for key in ("headline", "tldr", "overview", "action"):
        _scan_text(out, f"{base}.{key}", analysis.get(key))
    _scan_list(out, f"{base}.tldr_points", analysis.get("tldr_points"))
    _scan_list(out, f"{base}.visible_changes", analysis.get("visible_changes"))
    impact = analysis.get("impact")
    if isinstance(impact, list):
        _scan_list(out, f"{base}.impact", impact)
    else:
        _scan_text(out, f"{base}.impact", impact)
    sections = analysis.get("sections")
    if isinstance(sections, list):
        for index, section in enumerate(sections):
            if not isinstance(section, dict):
                continue
            _scan_text(out, f"{base}.sections[{index}].title", section.get("title"))
            _scan_list(out, f"{base}.sections[{index}].paragraphs", section.get("paragraphs"))


def _scan_recheck(out: list[dict], recheck: object) -> None:
    if not isinstance(recheck, dict):
        return
    base = "payload.recheck"
    _scan_text(out, f"{base}.basis", recheck.get("basis"))
    _scan_text(out, f"{base}.reason", recheck.get("reason"))
    suggestion = recheck.get("level_suggestion")
    if isinstance(suggestion, dict):
        _scan_text(out, f"{base}.level_suggestion.reason", suggestion.get("reason"))
    evidence = recheck.get("evidence")
    if isinstance(evidence, list):
        for index, item in enumerate(evidence):
            if isinstance(item, dict):
                _scan_text(out, f"{base}.evidence[{index}].finding", item.get("finding"))


def scan_event(event: object, evidence: object = None) -> list[dict]:
    """扫描事件里所有公共文案字段，返回问题列表。

    evidence 参数保留给调用方（例如原始证据包）用于后续扩展；当前不改变判断。
    """
    del evidence
    if not isinstance(event, dict):
        return []
    out: list[dict] = []
    for key in ("title", "summary", "impact", "action"):
        _scan_text(out, key, event.get(key))
    payload = event.get("payload")
    if isinstance(payload, dict):
        _scan_text(out, "payload.what_changed", payload.get("what_changed"))
        _scan_analysis(out, payload.get("analysis"))
        _scan_recheck(out, payload.get("recheck"))
        changes = payload.get("changes")
        if isinstance(changes, list):
            for index, item in enumerate(changes):
                if isinstance(item, dict):
                    _scan_text(out, f"payload.changes[{index}].preview", item.get("preview"))
    changes_detail = event.get("changes_detail")
    if isinstance(changes_detail, list):
        for index, item in enumerate(changes_detail):
            if not isinstance(item, dict):
                continue
            _scan_list(out, f"changes_detail[{index}].bullets", item.get("bullets"))
            _scan_text(out, f"changes_detail[{index}].note", item.get("note"))
    return out
