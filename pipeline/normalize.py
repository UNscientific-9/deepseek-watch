"""归一化：只剔除三类「每次访问都可能变、但用户看不到」的值。

口径（用户 2026-12-03 拍板，见 task-24）：
    2026-12-02 竞品报出一条 chat 事件，唯一差异是访客 IP 从 IPv4 变成 IPv6；
    我们的链路当天什么都没出，等于**静默丢弃**。所以比对层要先剔除这类噪声，
    再把「原始哈希变了、归一化后没变」这件事明确留痕（raw_only_change，0 级）。

铁律：**宁可漏归一化，也不能把真实变化洗掉**（写在这里是给后来的人看的）：
    多留一条假变化，只是多看两眼；少留一条真变化，就是永久漏报（D0-1）。
    因此本模块刻意做得很窄：
      - 只认「明确键名 + 明确值形态」的键值对，绝不按值的形态满篇乱剔；
      - 时间戳只认请求 / 服务端时间这类键，正文里出现的日期一律不动
        （文档站的「最后更新于 2026-12-03」是内容，不是噪声）；
      - 只有 `client_ip` 一类键后面跟着的、形如 IP 字面量的值才会被替换；
      - 非 UTF-8 内容原样返回，一个字节都不改。

除这三类之外，`normalize_html` 对输入是恒等变换（空文本、纯正文、二进制都一样）。
"""

from __future__ import annotations

import hashlib
import re

PLACEHOLDER_CLIENT_IP = "<CLIENT_IP>"
PLACEHOLDER_CSRF = "<CSRF_TOKEN>"
PLACEHOLDER_TIMESTAMP = "<REQUEST_TS>"


def as_text(value: object) -> str:
    """只有真正的字符串才算文本；None / 数字 / 列表一律当空串。"""
    return value if isinstance(value, str) else ""


def squash_ws(value: object) -> str:
    """把任意值压成单空格分隔的一行：空白折叠、首尾去掉。"""
    return " ".join(str(value or "").split())


def brief(value: object, limit: int) -> str:
    """squash 后超长截断补 …；limit 必填，各通道的上限不同。"""
    text = squash_ws(value)
    return text if len(text) <= limit else text[:limit] + "…"


def text_list(value: object) -> list[str]:
    """只保留列表里的非空字符串，不把数字或对象转成文案。"""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def analysis_sections(answer: dict) -> list[tuple[str, str]]:
    """终审正文。站点保留只有标题的节，邮件在渲染前略过它们。"""
    block = answer.get("analysis")
    raw = block.get("sections") if isinstance(block, dict) else None
    sections = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            title = as_text(item.get("title")).strip()
            text = as_text(item.get("text")).strip()
            if title or text:
                sections.append((title or "详细分析", text))
    return sections


def evidence_items(answer: dict) -> list[dict[str, str]]:
    """上站、邮件共用的终审引文，不丢只有定位或原文的条目。"""
    raw = answer.get("evidence")
    items = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            row = {key: as_text(item.get(key)).strip() for key in ("claim", "quote", "locator")}
            if any(row.values()):
                items.append(row)
    return items


def paragraphs(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]

# IPv4 / IPv6 字面量。IPv6 用分段写法，宁可多写几行也不要用宽松的
# 「含冒号的十六进制串」——那会把正文里的时间 12:30:45 也吃进来。
_IPV4 = r"(?:\d{1,3}\.){3}\d{1,3}"
_IPV6 = (
    r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,5}(?::[0-9A-Fa-f]{1,4}){1,2}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,4}(?::[0-9A-Fa-f]{1,4}){1,3}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,3}(?::[0-9A-Fa-f]{1,4}){1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,2}(?::[0-9A-Fa-f]{1,4}){1,5}"
    r"|[0-9A-Fa-f]{1,4}:(?::[0-9A-Fa-f]{1,4}){1,6}"
    r"|::(?:[0-9A-Fa-f]{1,4}:){0,6}[0-9A-Fa-f]{1,4}"
)
_IP = r"(?:" + _IPV4 + r"|" + _IPV6 + r")"

# 1) 访客 IP：键名限定在「客户端 / 访客 / 远端 / 用户 IP」与两个代理头名上。
#    值必须是 IP 字面量（可以有逗号分隔的一串），所以哪怕正文里出现
#    "client_ip" 这几个字，只要后面不是 IP 也不会被改。
# 三类键都从实际键名的词边界开始匹配：前导引号原本也逐字保留，
# 让 re.sub 将它作为未匹配的前缀复制即可，无须在每个字符先尝试一个可选引号。
_CLIENT_IP_RE = re.compile(
    r"(?P<key>\b(?:client[_-]?ip|visitor[_-]?ip|remote[_-]?ip|user[_-]?ip"
    r"|x[_-]?forwarded[_-]?for|x[_-]?real[_-]?ip)\b[\"']?\s*[:=]\s*[\"']?)"
    # 边界只看 ASCII 字母数字：中文紧跟在 IP 后面（如「1.2.3.4足够长」）也要认，
    # 但 IP 是更长 token 的一部分（如 10.1.2.3.4）时绝不碰。
    r"(?P<value>(?<![0-9A-Za-z_.:])" + _IP + r"(?:\s*,\s*" + _IP + r")*"
    r"(?![0-9A-Za-z_.:]))"
    r"(?P<suffix>[\"']?)",
    re.I,
)

# 2) CSRF token：键名 + 一段 token 形态的值（8 位以上的 URL-safe 字符）。
_CSRF_KEY_RE = re.compile(
    r"(?P<key>\b(?:csrf[_-]?token|xsrf[_-]?token|csrfmiddlewaretoken|_csrf)\b"
    r"[\"']?\s*[:=]\s*[\"']?)"
    r"(?P<value>[A-Za-z0-9._~+/=-]{8,})"
    r"(?P<suffix>[\"']?)",
    re.I,
)

# CSRF 还有 <meta name="csrf-token" content="..."> 这种写法，属性顺序不固定，
# 所以先按整条 meta 标签匹配、再只替换它自己的 content 值。
_META_TAG_RE = re.compile(r"(?is)<meta\b[^>]*>")
_META_CSRF_NAME_RE = re.compile(
    r"""(?is)\bname\s*=\s*["'](?:csrf[-_]?token|xsrf[-_]?token)["']""")
_META_CONTENT_RE = re.compile(r"""(?is)(\bcontent\s*=\s*["'])[^"']*(["'])""")

# 3) 请求时间戳：只认请求 / 服务端时间这类键，值是 10~13 位纪元秒 / 毫秒，
#    或 ISO 8601 时间。刻意不认 ts / _t / t 这类短键：它们在脚本里常被当作
#    普通变量，剔掉就等于把真实代码改动洗掉。
_TS_KEY_RE = re.compile(
    r"(?P<key>\b(?:request[_-]?time(?:stamp)?|server[_-]?time(?:stamp)?"
    r"|timestamp)\b[\"']?\s*[:=]\s*[\"']?)"
    r"(?P<value>\d{10,13}(?!\d)"
    r"|[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?"
    r"(?:\.\d+)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)"
    r"(?P<suffix>[\"']?)",
    re.I,
)


def _replace_value(match: "re.Match[str]", placeholder: str) -> str:
    """保留键名与引号，只把值换成固定占位符。"""
    return match.group("key") + placeholder + match.group("suffix")


def _normalize_meta_csrf(match: "re.Match[str]") -> str:
    """一条 <meta> 标签：只有它是 CSRF token 声明时才替换 content 值。"""
    tag = match.group(0)
    if not _META_CSRF_NAME_RE.search(tag):
        return tag
    return _META_CONTENT_RE.sub(
        lambda inner: inner.group(1) + PLACEHOLDER_CSRF + inner.group(2), tag)


def normalize_html(text: str) -> str:
    """把三类易变值换成固定占位符；除此之外一个字符都不改。

    同一份 HTML 里出现多次也能全部处理（re.sub 默认替换所有匹配）。
    对已经是归一化结果的文本再跑一次，结果不变（幂等）。
    """
    if not text:
        return text
    out = _CLIENT_IP_RE.sub(
        lambda m: _replace_value(m, PLACEHOLDER_CLIENT_IP), text)
    out = _CSRF_KEY_RE.sub(lambda m: _replace_value(m, PLACEHOLDER_CSRF), out)
    out = _META_TAG_RE.sub(_normalize_meta_csrf, out)
    out = _TS_KEY_RE.sub(
        lambda m: _replace_value(m, PLACEHOLDER_TIMESTAMP), out)
    return out


def normalize_bytes(data: bytes) -> bytes:
    """字节级归一化：能按 UTF-8 解出来才处理，否则原样返回（图片 / 字体 / 压缩包）。"""
    raw = bytes(data)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    return normalize_html(text).encode("utf-8")


def dual_sha(data: bytes) -> tuple[str, str]:
    """(原始哈希, 归一化哈希)。基线两个都存，判定以归一化哈希为准。"""
    raw = bytes(data)
    return (hashlib.sha256(raw).hexdigest(),
            hashlib.sha256(normalize_bytes(raw)).hexdigest())


# 双哈希判定的三态。判定口径**只有 hash_state 一个入口**：四个哈希全部显式
# 传入，刻意不接基线 dict —— dict 入参会把「哪个键对应哪个哈希」藏进调用方，
# 键名写错时取到空串，于是静默判成「变了」，每轮误报一条假事件。
HASH_SAME = "same"
HASH_RAW_ONLY = "raw_only"
HASH_CHANGED = "changed"


def hash_state(old_sha: object, new_sha: object,
               old_norm: object, new_norm: object) -> str:
    """原始 / 归一化双哈希的三态：same / raw_only / changed。

    - same：原始哈希相同，什么都没变（调用点只判 `== HASH_RAW_ONLY`，所以对它们
      来说 same 与 changed 没有区别；分出三态是为了真值表能逐格断言）；
    - raw_only：原始哈希变了、归一化后与上一版一致，即只变了易变值（访客 IP /
      CSRF / 请求时间戳）；
    - changed：其余全部情况，**包括上一版没记过归一化哈希的老基线**——没有归一化
      哈希就没有资格声称「只是易变值变化」，宁可报成变化（D46 旧语义）。

    不做 sha 形态校验（与改前一致）：需要时由调用方自己守卫（例如页面资源那条
    路径的 _sha_like）。页面正文、页面外壳、页面资源、重建核对、前端包资源这五条
    路径共 8 个调用点共用这一个判定，调用方不许再手写 old_norm == new_norm。
    """
    if str(old_sha or "") == str(new_sha or ""):
        return HASH_SAME
    if not old_norm or old_norm != new_norm:
        return HASH_CHANGED
    return HASH_RAW_ONLY
