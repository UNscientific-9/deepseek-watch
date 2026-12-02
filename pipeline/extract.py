"""HTML 抽取与哈希：比对层唯一的内容解析。

只做三件纯函数的事，便于单测：
1. 把 HTML 变成「人看得见的正文」（去脚本 / 样式 / 隐藏内容，压空白）；
2. 抽出页面引用的资源（脚本 / 样式 / 图片），供前端包比对；
3. 算哈希、判断「文件名里带内容哈希」（纯重建识别，D29）。

不联网、不读库、不调模型。
"""

from __future__ import annotations

import hashlib
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

# 这些标签里的文字不算正文。nav / footer / aside 是站点框架，旧链路
# docwatch/collect/text.py 的 _DROP_RE 一直排除它们；重构时丢掉这层，页脚年份
# 一改会让 70 个文档页同时报「正文变了」（第 2 条复核）。
# header 不在这里：Docusaurus 的文章标题在 <header> 里，全局跳过会漏标题变化，
# 改由 _drop_chrome_headers 只删「不含 h1 的站点头部」。
_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "head",
              "nav", "footer", "aside", "iframe", "form"}
_BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "section", "article",
    "h1", "h2", "h3", "h4", "h5", "h6", "table", "pre", "blockquote", "hr",
}
_WS_RE = re.compile(r"[ \t\u00a0\u3000]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{2,}")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


# 归一化阶段直接丢掉的行（页脚 / 时间戳 / 导航噪音）。与旧链路
# docwatch/collect/text.py 的 NOISE_PATTERNS 保持一致；这些文字每个页面都有，
# 不排除就会把站点级改动放大成 70 条正文变化。
_NOISE_PATTERNS = (
    re.compile(r"^最后更新(于)?\s*[:：]?\s*\d"),
    re.compile(r"^last updated", re.I),
    re.compile(r"^(©|\(c\)|copyright)", re.I),
    re.compile(r"^(版权所有|版权)", re.I),
    re.compile(r"^(上一页|下一页|编辑此页|edit this page|previous|next)\s*$", re.I),
    re.compile(r"^(本页目录|on this page|目录)\s*$", re.I),
    re.compile(r"^(搜索|search|登录|log ?in|sign ?up|注册)\s*$", re.I),
    # 文档站自身的 UI 按钮 / 提示条，稳定但无意义
    re.compile(r"^复制 ?(markdown|代码|链接)?"),
    re.compile(r"^打开 ?(markdown|代码)"),
    re.compile(r"^(跳到主要内容|skip to main content|回到顶部)$", re.I),
    re.compile(r"^(本页总览|table of contents)$", re.I),
    re.compile(r"\|\s*deepseek api docs\s*$", re.I),
)

_HEADER_RE = re.compile(r"(?is)<header\b[^>]*>.*?</header>")
_H1_RE = re.compile(r"(?is)<h1\b")


def _drop_chrome_headers(html: str) -> str:
    """删掉不含 h1 的 <header>（站点头部）；含 h1 的文章头部保留。"""
    def repl(match: re.Match[str]) -> str:
        block = match.group(0)
        return block if _H1_RE.search(block) else ""
    return _HEADER_RE.sub(repl, html or "")


def _is_noise_line(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and any(p.search(stripped) for p in _NOISE_PATTERNS)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_text(text: str) -> str:
    """把空白压成单空格、行尾统一，去掉控制字符。"""
    text = _CONTROL_RE.sub("", str(text or ""))
    text = _WS_RE.sub(" ", text)
    lines = [line.strip() for line in text.split("\n")]
    return _MULTI_NEWLINE_RE.sub("\n", "\n".join(lines)).strip()


class _TextParser(HTMLParser):
    """收集可见文字；块级标签之间补换行，避免相邻段落粘在一起。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth and data:
            self._parts.append(data)

    def text(self) -> str:
        raw = "\n".join(
            part for part in "".join(self._parts).split("\n")
            if not _is_noise_line(part))
        return normalize_text(raw)


def visible_text(html: str) -> str:
    """HTML -> 可见正文（已归一化）。"""
    parser = _TextParser()
    try:
        parser.feed(_drop_chrome_headers(html))
        parser.close()
    except Exception:  # noqa: BLE001 - 畸形 HTML 也要尽量给出正文
        pass
    return parser.text()


# Next.js 首页这类页面，正文在 self.__next_f.push([1,"...\uXXXX..."]) 的 RSC 载荷里。
# 用 JSON 解码器逐个解析 push 参数，而不是用正则截到 </script>：
# 同一个 script 里可能有多个 push、push 后可能跟分号，正则会把整段判成解析失败，
# 首页正文被静默丢弃（第 3 条复核）。逐个 raw_decode 也天然处理转义引号（L1）。
_RSC_PUSH_MARKER = "self.__next_f.push("
_RSC_JSON_STR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"', re.S)
_RSC_CJK_RE = re.compile(r"[一-鿿]")
_RSC_INVISIBLE_RE = re.compile(
    "[" + "".join(chr(cp) for cp in (0x200B, 0x200C, 0x200D, 0xFEFF)) + "]")
# 构建 / 代码元数据不是用户能看到的正文；旧 docwatch 用同一组提示词过滤。
_RSC_CODE_HINTS = ("=>", "function(", "function (", "className", "useState",
                   "createElement", "webpack", "__next", "application/", "$@")


def _rsc_chunks(html: str) -> list[str]:
    """解出所有 self.__next_f.push([1,"..."]) 的字符串载荷（按出现顺序）。

    逐个定位 push 标记并用 JSON 解码器读一个值，而不是要求 `)</script>` 收尾：
    同一个 script 里的多个 push、`);` 分号、后面还有别的脚本代码都能正确解析。
    """
    chunks: list[str] = []
    source = html or ""
    decoder = json.JSONDecoder()
    pos = 0
    marker_len = len(_RSC_PUSH_MARKER)
    while True:
        start = source.find(_RSC_PUSH_MARKER, pos)
        if start < 0:
            break
        cursor = start + marker_len
        while cursor < len(source) and source[cursor] in " \t\r\n":
            cursor += 1
        try:
            value, end = decoder.raw_decode(source, cursor)
        except (TypeError, ValueError):
            pos = cursor
            continue
        pos = end
        if isinstance(value, list) and len(value) >= 2 and isinstance(value[1], str):
            chunks.append(value[1])
    return chunks


def _rsc_prose_lines(html: str) -> list[str]:
    """RSC 载荷里「像正文」的中文行；buildId / chunk 名 / 路由表一律过滤。

    RSC 里同时有正文和构建数据。整段拿去比对会让每次站点构建都产生假变化
    （H1）；这里只保留含中文的散文行，并去掉代码提示、路径、URL。
    """
    chunks = _rsc_chunks(html)
    if not chunks:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in _RSC_JSON_STR_RE.findall("".join(chunks)):
        try:
            value = json.loads('"' + raw + '"')
        except (TypeError, ValueError):
            value = raw
        value = _RSC_INVISIBLE_RE.sub("", value).replace("\\n", "\n")
        for piece in value.split("\n"):
            piece = _WS_RE.sub(" ", piece).strip()
            if len(piece) < 2:
                continue
            if any(hint in piece for hint in _RSC_CODE_HINTS):
                continue
            cjk = len(_RSC_CJK_RE.findall(piece))
            if cjk < 2 and not (cjk >= 1 and len(piece) >= 8):
                continue
            if piece.startswith(("/", "http", "{")):
                continue
            if piece in seen:
                continue
            seen.add(piece)
            out.append(piece)
    return out


def page_text(html: str) -> str:
    """页面正文：先按 HTML 抽；RSC 的「正文行」更长时也参与比对。

    纯 HTTP 拿不到 JS 渲染结果的页面（如官网首页），正文藏在 RSC 载荷里。
    但 RSC 里同时有 buildId / chunk 名 / 路由表，不能整段当正文；先过滤成
    中文散文行，再和可见 HTML 比长度，避免构建数据淹没正文（H1 / D28）。
    """
    text = visible_text(html)
    rsc = "\n".join(_rsc_prose_lines(html))
    if not rsc:
        return text
    # 只在 RSC 正文确实更长时采用：可见正文很短（比如「服务正常，当前无故障。」）
    # 而 RSC 只剩导航词时，不能反过来用更短的 RSC 覆盖真实正文（第 5 条复核）。
    # 也不用「2 倍」硬阈值：RSC 正文比 HTML 长就应该参与比对（L2）。
    if len(rsc) > len(text):
        return rsc
    return text


# ---------------------------------------------------------------- 引用资源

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
        if any(low.endswith(ext) for ext in (".woff", ".woff2", ".ttf", ".otf", ".eot")):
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
        candidates = [part.strip().split(" ")[0] for part in raw.split(",")] if attr == "srcset" else [raw]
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


# ---------------------------------------------------------------- 纯重建识别（D29）

_HASH_IN_NAME_RE = re.compile(r"[.\-_~][0-9a-f]{8,}\.(?:js|mjs|css|woff2?|ttf|png|jpe?g|svg|webp|avif)$", re.I)
# 剥离时只看「分隔符 + 哈希」本身，扩展名原样保留：点号 / 连字符 / 下划线 / 波浪号
# 四种写法都是构建工具常见产物，只认点号会把 main-9ab31f02.js 当成新文件（D29）。
_HASH_SUFFIX_RE = re.compile(r"[.\-_~][0-9a-f]{8,}(?=\.[A-Za-z0-9]+$)", re.I)


def has_content_hash(url: str) -> bool:
    """文件名里带内容哈希（如 main.9ab31f02.js）——纯重建时它会变、正文不变。"""
    path = urlsplit(url or "").path
    return bool(_HASH_IN_NAME_RE.search(path))


def strip_hash_from_url(url: str) -> str:
    """去掉文件名里的内容哈希，用于判断「是不是同一个文件换了名字」。

    必须按「分隔符 + 哈希」整段去掉，不能只截到第一个点：main-9ab31f02.js
    的第一个点在扩展名前，按点截断等于没剥，重建会被误报成新文件。
    """
    parts = urlsplit(url or "")
    path = _HASH_SUFFIX_RE.sub("", parts.path)
    return f"{parts.scheme}://{parts.netloc}{path}"


# ---------------------------------------------------------------- JS/CSS 里的文案

# 字符串字面量：双引号、单引号、模板字符串，命名反向引用保证引号配对。
# body 限长 200 字：压缩后的 bundle 里一旦配对错位，不加限长会把整段代码当成一条「文案」。
_JS_STRING_RE = re.compile(
    r'(?P<quote>["\'\x60])(?P<body>(?:\\.|(?!(?P=quote))[^\\]){1,200})(?P=quote)', re.S)
_JS_ESCAPE_RE = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", re.S)
_JS_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v",
               "0": "\0", "\\": "\\", '"': '"', "'": "'", "/": "/"}
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _unescape_js(value: str) -> str:
    r"""还原 JS 字符串里的 \uXXXX / \xXX / \n 这类转义，不执行任何代码。"""

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("u") and len(token) == 5:
            return chr(int(token[1:], 16))
        if token.startswith("x") and len(token) == 3:
            return chr(int(token[1:], 16))
        return _JS_ESCAPES.get(token, token)

    decoded = _JS_ESCAPE_RE.sub(replace, value)
    # 处理 \uD83D\uDE00 这类代理对，避免留下孤立代理字符。
    return decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def visible_strings(text: str) -> list[str]:
    """JS/CSS 里含中文的字符串字面量 = 用户可能看到的文案。

    压缩过的 bundle 给不出「从什么变成什么」的正文，但里面的中文文案本身就是逐字证据：
    前后两版一对比就能说清用户到底看到什么变了（D0-2）。
    返回排序去重后的列表，便于稳定落盘、逐条比对。
    """
    values = set()
    for match in _JS_STRING_RE.finditer(text or ""):
        value = _unescape_js(match.group("body")).strip()
        if value and _CJK_RE.search(value):
            values.add(value)
    return sorted(values)


# ---------------------------------------------------------------- 文本差异

def text_diff(before: str, after: str) -> dict:
    """给 AI 和规则用的差异摘要：改了多少字、加了哪些行、删了哪些行。"""
    import difflib

    before_lines = [line for line in (before or "").split("\n") if line.strip()]
    after_lines = [line for line in (after or "").split("\n") if line.strip()]
    added: list[str] = []
    removed: list[str] = []
    changed = 0
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        removed.extend(before_lines[i1:i2])
        added.extend(after_lines[j1:j2])
        changed += max(sum(len(x) for x in before_lines[i1:i2]),
                       sum(len(x) for x in after_lines[j1:j2]))
    return {
        "chars": changed,
        "added": added[:40],
        "removed": removed[:40],
        "added_count": len(added),
        "removed_count": len(removed),
        # 敏感主题判定必须看全量差异：added/removed 只留前 40 行是给展示用的，
        # 一次改 100 行、价格在第 25 行时，只看截断后的行会漏掉升级依据（D42）。
        # 两侧各留 4000 字符：先 added 后 removed 的单一截断会在「删掉整段价格表 +
        # 新增大量正文」时把 removed 整段切掉。
        "sensitive_text": ("\n".join(added)[:4000] + "\n" + "\n".join(removed)[:4000]).strip(),
    }
