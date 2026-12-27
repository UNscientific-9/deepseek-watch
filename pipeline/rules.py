"""事实工具：拼「这次变了什么」的文本、扫敏感串。

判级已经不在代码里（2026-12-10 用户拍板）：级别由判读的模型看着原文 diff 定，
代码只负责把原文摆到它面前。这里剩下的两件事都是事实，不替模型做决定：

    - `changed_blob`：把一次变化里「真正变了的那几行」拼成一段文本；
    - `has_sensitive`：这段文本命中了哪些敏感主题（金额 / 模型名 / 下线 / 限流 / 错误码）。

命中敏感主题只说明「值得看一眼」，不是升级理由——判读任务卡里写着「命中关键词
只表示必须复核，不表示必须升级」。纯函数、不联网、不调模型，可以单独跑测试。
"""

from __future__ import annotations

import re

SENSITIVE_PATTERNS = (
    (re.compile(r"元\s*/\s*百万|/百万\s*tokens|美元|USD\s*\$?\s*\d", re.I), "金额"),
    (re.compile(r"deepseek-(flash|v4|chat|reasoner|v\d)", re.I), "模型名"),
    # 「停用」不能按裸词匹配：账号被 API 停用、停用解除这类状态说明不是功能下线。
    # 只认「功能 / 服务 / 入口等主体 + 停用」或「停用 + 主体」的下线语境。
    (re.compile(
        r"下线|废弃|不再支持|deprecat|sunset|end of life"
        r"|(?:功能|服务|产品|接口|能力|入口|页面|站点|应用|模型)[^。；\n]{0,12}停用"
        r"|停用[^。；\n]{0,8}(?:功能|服务|产品|接口|能力|入口|页面|站点|应用|模型)",
        re.I,
    ), "功能下线"),
    (re.compile(r"限流|速率限制|rate\s*limit|\bRPM\b|\bTPM\b|\b429\b", re.I), "限流"),
    (re.compile(r"错误码|error\s*code|状态码|status\s*(?:code)?\s*[45]\d\d|\bHTTP\s*[45]\d\d", re.I),
     "错误码"),
)


def changed_blob(sig: dict) -> str:
    """敏感主题只看「这次变了的那几行」，不扫整页正文。

    整页里本来就写着「限流」「错误码」「429」的页面，改一个标点也会命中——那是假
    警报。要判断的是新增/删掉的内容里有没有涉及这些主题。优先用比对层给出的全量
    差异文本（sensitive_text）：added_lines / removed_lines 只保留前 20 行给展示用，
    拿它们做主题判定会漏掉后面几十行里的「价格」「限流」。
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
    """命中的敏感主题（人话），作为事实交给判读，不参与定级。"""
    hits: list[str] = []
    for pattern, label in SENSITIVE_PATTERNS:
        if pattern.search(text or ""):
            hits.append(label)
    return hits
