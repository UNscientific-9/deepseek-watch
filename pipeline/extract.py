"""HTML 指纹与引用清单：比对层唯一的内容解析。

2026-12-10 起这个模块只做**能算准的机器活**，一共四件：
1. 算哈希（sha256_hex）；
2. 抽出页面引用的资源地址（脚本 / 样式 / 图片），供前端文件比对；
3. 结构指纹 html_skeleton：识别「注释 / 属性顺序 / 空白 / 行内脚本」这类纯格式变化；
4. 正文节点指纹 text_skeleton_sha：证明正文一个字都没变；
5. 判断「文件名里带内容哈希」（纯重建识别，D29）。

正文抽取、锚文本分类、页面属性解析、价格表解析、UI 文案识别、压缩摘要这些
「把变化翻译成人话」的中间层全部下线了：模型直接读 full.diff 和 old/ new/
原文自己判断，工具不再替它下结论。所以这里只剩指纹，没有语义。

不联网、不读库、不调模型。
"""

from __future__ import annotations

import hashlib
import re
from html import unescape as _html_unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from . import frontend, normalize


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- 资源引用清单

_REF_ATTRS = {
    "script": ("src",),
    "link": ("href",),
    "img": ("src", "srcset"),
    "source": ("src", "srcset"),
    "iframe": ("src",),
    "video": ("src", "poster"),
    "audio": ("src",),
}


class _RefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[tuple[str, str, str]] = []  # (tag, attr, raw_url)

    def handle_starttag(self, tag, attrs):
        wanted = _REF_ATTRS.get(tag)
        if not wanted:
            return
        mapping = dict(attrs)
        for attr in wanted:
            value = (mapping.get(attr) or "").strip()
            if value:
                self.refs.append((tag, attr, value))


def _ref_kind(tag: str, attr: str, url: str) -> str:
    low = url.lower()
    if tag == "script":
        return "script"
    if tag == "link":
        if low.endswith(".css") or "stylesheet" in low:
            return "style"
        if any(low.endswith(ext) for ext in frontend.FONT_EXTS):
            return "font"
        if low.endswith(".js") or low.endswith(".mjs"):
            return "script"
        return "other"
    if tag in ("img", "source", "video"):
        return "img"
    return "other"


def references(html: str, base_url: str) -> list[dict]:
    """页面引用的资源清单（已解析成绝对地址、去重）。"""
    parser = _RefParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001
        pass
    seen: dict[str, dict] = {}
    for tag, attr, raw in parser.refs:
        # srcset 里是「url 描述符, url 描述符」，取所有 url。
        candidates = ([part.strip().split(" ")[0] for part in raw.split(",")]
                      if attr == "srcset" else [raw])
        for candidate in candidates:
            if not candidate or candidate.startswith(("data:", "javascript:", "#")):
                continue
            absolute = urljoin(base_url, candidate)
            parts = urlsplit(absolute)
            if parts.scheme not in ("http", "https"):
                continue
            absolute = absolute.split("#")[0]
            if absolute in seen:
                continue
            seen[absolute] = {
                "url": absolute,
                "tag": tag,
                "kind": _ref_kind(tag, attr, absolute),
            }
    return list(seen.values())


# ---------------------------------------------------------------- HTML 结构指纹（只用于分辨「看起来变了其实没变」）

_COMMENT_RE = re.compile(r"(?is)<!--.*?-->")
_SCRIPT_BODY_RE = re.compile(r"(?is)<script\b[^>]*>.*?</script>")
_STYLE_BODY_RE = re.compile(r"(?is)(<style\b[^>]*>)(.*?)(</style>)")
_TAG_RE = re.compile(r"(?is)<([a-zA-Z][a-zA-Z0-9:-]*)((?:\s+[^<>]*?)?)\s*(/?)>")
_ATTR_TOKEN_RE = re.compile(
    r"""(?is)([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'<>\x60]+)))?""")


def _normalize_inline_style(body: str) -> str:
    """内联样式只抹掉注释和空白；颜色 / 布局值变化必须继续留在骨架里。"""
    text = re.sub(r"/\*.*?\*/", "", body or "", flags=re.S)
    return normalize.squash_ws(text)


def html_skeleton(html: str) -> str:
    """把 HTML 归一化成「标签 + 排序后的属性」序列，用于识别纯格式变化。

    注释、属性顺序、标签间空白不影响结果；内联样式保留归一化后的内容，
    只改颜色 / 布局这类真实样式改动不会被当成 0 级格式噪声。行内脚本内容
    仍按历史口径忽略（脚本逻辑变化由前端资源任务覆盖）。
    """
    source = _COMMENT_RE.sub("", html or "")
    style_bodies: list[str] = []
    source = _STYLE_BODY_RE.sub(
        lambda match: (style_bodies.append(_normalize_inline_style(match.group(2)))
                       or match.group(1) + match.group(3)), source)
    source = _SCRIPT_BODY_RE.sub("", source)
    tokens: list[str] = ["style：" + body for body in style_bodies if body]
    for match in _TAG_RE.finditer(source):
        tag = (match.group(1) or "").lower()
        attrs: list[tuple[str, str]] = []
        for attr in _ATTR_TOKEN_RE.finditer(match.group(2) or ""):
            name = (attr.group(1) or "").lower()
            if name in ("nonce", "integrity", "crossorigin"):
                continue
            value = attr.group(2) if attr.group(2) is not None else (
                attr.group(3) if attr.group(3) is not None else attr.group(4) or "")
            attrs.append((name, value))
        attrs.sort()
        rendered = " ".join(name + "=" + value for name, value in attrs)
        tokens.append("<" + tag + (" " + rendered if rendered else "") + ">")
    return "\n".join(tokens)


_TAG_ONLY_RE = re.compile(r"(?is)<[^>]*>")


def text_skeleton_sha(html: str) -> str:
    """正文节点哈希：去掉注释和标签之后的文本，压空白后算 sha256。

    只用来回答一个问题：「这次 HTML 变化是不是纯格式」——注释、属性顺序、
    标签之间的空白都不影响它，正文节点（含内联脚本里的数据）改一个字就会变。
    它不是给人读的正文：抽取层已经下线，这里只要一个能证明「正文没变」的指纹。
    """
    text = _COMMENT_RE.sub("", html or "")
    text = _TAG_ONLY_RE.sub(" ", text)
    text = normalize.squash_ws(_html_unescape(text))
    return sha256_hex(text.encode("utf-8"))


# ---------------------------------------------------------------- 纯重建识别（D29）

# 剥离时只看「分隔符 + 哈希」本身，扩展名原样保留：点号 / 连字符 / 下划线 / 波浪号
# 四种写法都是构建工具常见产物，只认点号会把 main-9ab31f02.js 当成新文件（D29）。
_HASH_SUFFIX_RE = re.compile(r"[.\-_~][0-9a-f]{8,}(?=\.[A-Za-z0-9]+$)", re.I)


def strip_hash_from_url(url: str) -> str:
    """去掉文件名里的内容哈希，用于判断「是不是同一个文件换了名字」。

    必须按「分隔符 + 哈希」整段去掉，不能只截到第一个点：main-9ab31f02.js
    的第一个点在扩展名前，按点截断等于没剥，重建会被误报成新文件。
    """
    parts = urlsplit(url or "")
    path = _HASH_SUFFIX_RE.sub("", parts.path)
    return f"{parts.scheme}://{parts.netloc}{path}"
