"""前端资源运行时映射与文本提取的公共 API。

webwatch.frontend_evidence（生产巡检）与 tools/frontend_bundle_mirror（离线工具）
共用这里的实现，避免两套解析逻辑慢慢漂移。本模块只做纯文本解析：
不发起网络请求、不执行下载到的 JS、不读任何凭据。
"""

from __future__ import annotations

import re
import urllib.parse

__all__ = [
    "chunk_urls",
    "css_chunk_url",
    "logical_name",
    "filename_hash",
    "cjk_strings",
    "api_paths",
    "string_literals",
    "class_tokens",
    "dom_attrs",
    "i18n_keys",
    "i18n_values",
    "css_rules",
    "code_diff_pieces",
    "code_diff_snippets",
    "runtime_map",
]

_CJK_RE = re.compile(r'"([^"\n]{0,200}[\u4e00-\u9fff][^"\n]{0,200})"')
_CJK_SEARCH_RE = re.compile(r"[\u4e00-\u9fff]")
_API_RE = re.compile(r'"(/api/[^"\n]{1,150})"')
_KEY_RE = re.compile(r'([A-Za-z][A-Za-z0-9_]{1,60}):\s*"([^"\n]{0,300})"')
_HASH_SUFFIX_RE = re.compile(r"^(.*?)[.-]([0-9a-f]{8,})$")
_CODE_SPLIT_RE = re.compile(r"[;,{}]")
_HEX_ONLY_RE = re.compile(r"^[0-9a-f]{6,40}$", re.I)
# 运行时的 chunk 哈希表（如 2653:"59fba56615"）只是构建清单，不是业务代码。
# 一条片段里出现多组这种键值时直接过滤，避免把重新打包当成代码变化。
_RUNTIME_MAP_PAIR_RE = re.compile(r'["\']?[0-9A-Za-z_-]+["\']?\s*:\s*"[0-9a-f]{8,}"')

# 同一轮 build_evidence 会对同一对 main.js 调多次 code_diff_pieces（
# _file_diff / 语义分类 / 片段提取），缓存完整 diff 避免重复归一化大文件。
_DIFF_CACHE: dict[tuple[int, int, int, int], dict] = {}

# 字符串字面量：双引号、单引号、模板字符串（含反引号）。用命名反向引用
# 保证引号配对；模板里的插值表达式原样保留在正文里，由调用方过滤。
_STRING_LITERAL_RE = re.compile(
    r'(?P<quote>["\'\x60])(?P<body>(?:\\.|(?!(?P=quote))[^\\])*?)(?P=quote)',
    re.S,
)
_JS_ESCAPE_RE = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", re.S)
_JS_SIMPLE_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
    "\\": "\\",
    '"': '"',
    "'": "'",
    "/": "/",
}

_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_FUNC_SIG_RE = re.compile(r"function\s*[A-Za-z_$0-9]*\s*\([^)]*\)")
# 压缩器会改名的语言关键字/内置常量；归一化时保留，避免把语法差异抹平。
_JS_KEYWORDS = frozenset(
    """var let const function return if else for while do switch case break continue
    new typeof instanceof in of this null true false undefined void delete try catch
    finally throw class extends super yield await async import export default from as
    static get set""".split()
)
# BEM / CSS Modules 风格类名：至少带 - 或 _，避免把普通英文单词当类名。
_CLASS_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*(?:__[A-Za-z0-9_-]+)*(?:--[A-Za-z0-9_-]+)?$")
# className/class 属性值里的类名不受「必须带 -/_」限制：class="btn active" 也要能取到。
_CLASS_ATTR_RE = re.compile(
    r"""(?:\bclass(?:Name)?)\s*[:=]\s*(?P<q>["'\x60])(?P<body>(?:\\.|(?!(?P=q))[^\\])*?)(?P=q)"""
)
_DOM_ATTR_NAMES = frozenset(
    {
        "className", "class", "aria-label", "aria-labelledby", "aria-describedby",
        "aria-hidden", "aria-expanded", "aria-checked", "aria-disabled", "aria-live",
        "placeholder", "onClick", "onChange", "onInput", "onSubmit", "onBlur", "onFocus",
        "role", "title", "alt", "href", "src", "id", "type", "name", "value",
        "disabled", "htmlFor", "style", "target", "rel", "tabIndex", "data-testid",
        "data-id", "data-state", "data-value", "children", "key", "ref",
    }
)
_DOM_ATTR_RE = re.compile(
    r"""(?:^|[<{;,\s])(?:"(?P<quoted>[A-Za-z][A-Za-z0-9-]*)"|'(?P<squoted>[A-Za-z][A-Za-z0-9-]*)'|(?P<bare>[A-Za-z_$][A-Za-z0-9_$-]*))\s*[=:]"""
)
_DOM_ATTR_PREFIX_RE = re.compile(r"^(?:aria|data)-[a-z0-9-]+$")


def _balanced_object(text: str, start: int) -> tuple[str, int]:
    begin = text.find("{", start)
    if begin < 0:
        raise ValueError("找不到对象")
    depth = 0
    for pos in range(begin, len(text)):
        char = text[pos]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[begin : pos + 1], pos + 1
    raise ValueError("对象没有闭合")


def _parse_pairs(obj: str) -> dict[str, str]:
    """解析 `{100:"hash", "name":"hash"}`；数字键和带引号的键都接受。"""
    return {
        match.group(1): match.group(2)
        for match in re.finditer(r'["\']?([0-9A-Za-z_-]+)["\']?\s*:\s*"([^"]+)"', obj)
    }


def _object_assignment_map(text: str, key: str) -> dict | None:
    """解析对象式运行时映射（如 Chat 的 `.k={5:"cccc3333"}`）。

    `runtime_map` 原先只认 `.k=e=>"..."` 箭头函数，Chat 改成对象表后
    CSS 分片就再也拿不到；这里两种形态都支持。
    """
    pattern = re.compile(rf"\.{re.escape(key)}\s*=\s*")
    for match in pattern.finditer(text):
        cursor = match.end()
        while cursor < len(text) and text[cursor] in " \t\r\n":
            cursor += 1
        if cursor >= len(text) or text[cursor] != "{":
            continue
        try:
            obj, _ = _balanced_object(text, cursor)
        except ValueError:
            continue
        hashes = _parse_pairs(obj)
        if hashes:
            return {"prefix": "", "names": {}, "hashes": hashes, "constant": "", "object": True}
    return None


def runtime_map(text: str, marker: str, suffix: str, key: str = "") -> dict | None:
    """解析 rspack 运行时里的 `.u`（JS）/ `.k`（CSS）资源映射。

    chat 是「名字表 + 哈希表」两个对象，platform 只有哈希表一个对象；
    chat 也可能给 `.k` 直接挂对象表。解析失败返回 None，不把整轮采集判失败。
    """
    match = re.search(marker, text)
    if not match:
        return _object_assignment_map(text, key) if key else None
    start = match.start()
    end = text.find(suffix, start)
    if end < 0:
        return _object_assignment_map(text, key) if key else None
    segment = text[start : end + len(suffix)]
    prefix_match = re.search(r'\.\w+\s*=\s*e\s*=>\s*"([^"]*)"', segment)
    prefix = prefix_match.group(1) if prefix_match else "static/"
    objects: list[str] = []
    cursor = 0
    while True:
        index = segment.find("{", cursor)
        if index < 0:
            break
        try:
            obj, cursor = _balanced_object(segment, index)
        except ValueError:
            break
        objects.append(obj)
    if not objects:
        constant = re.search(
            r'\.\w+\s*=\s*e\s*=>\s*"[^"]*"\s*\+\s*e\s*\+\s*"\.([^"]+)"', segment
        )
        return {
            "prefix": prefix,
            "names": {},
            "hashes": {},
            "constant": constant.group(1) if constant else "",
        }
    if len(objects) >= 2:
        names = _parse_pairs(objects[0])
        hashes = _parse_pairs(objects[-1])
    else:
        names = {}
        hashes = _parse_pairs(objects[0])
    return {"prefix": prefix, "names": names, "hashes": hashes, "constant": ""}


def filename_hash(url: str) -> str:
    name = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    match = _HASH_SUFFIX_RE.match(stem)
    return match.group(2) if match else ""


def logical_name(url: str) -> str:
    path = urllib.parse.urlsplit(url).path
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return name or path
    stem, ext = name.rsplit(".", 1)
    match = _HASH_SUFFIX_RE.match(stem)
    if match:
        stem = match.group(1)
    folder = "/".join(path.split("/")[1:-1])
    return f"{folder}/{stem}.{ext}" if folder else f"{stem}.{ext}"


def _asset_base(main_js_url: str, prefix: str) -> str:
    if "/static/" in main_js_url:
        return main_js_url.split("/static/", 1)[0] + "/" + prefix
    return main_js_url.rsplit("/", 1)[0] + "/" + prefix


def chunk_urls(
    main_js_url: str, maps: dict | None, ext: str, fallback_names: dict | None = None
) -> list[dict]:
    if not maps or not maps.get("hashes"):
        return []
    base = _asset_base(main_js_url, str(maps.get("prefix") or "static/"))
    names = maps.get("names") or fallback_names or {}
    entries = []
    for chunk_id, digest in maps["hashes"].items():
        name = names.get(chunk_id, chunk_id)
        entries.append(
            {
                "key": f"chunk:{ext}:{chunk_id}",
                "url": f"{base}{name}.{digest}.{ext}",
                "hash": digest,
                "kind": ext,
                "role": "chunk",
                "name": str(name),
            }
        )
    return entries


def css_chunk_url(main_js_url: str, name: str, constant: str, prefix: str = "") -> str:
    """按 rspack 的 `.k` 常量拼 CSS 分片 URL；不适用时返回空串。"""
    if not main_js_url or not name or not constant:
        return ""
    value = constant.strip()
    if value.endswith(".css"):
        value = value[:-4]
    return f"{_asset_base(main_js_url, prefix or 'static/')}{name}.{value}.css"


def _unescape_js(value: str) -> str:
    """还原 JS 字符串里的 unicode / hex 转义，不执行代码。"""

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("u") and len(token) == 5:
            return chr(int(token[1:], 16))
        if token.startswith("x") and len(token) == 3:
            return chr(int(token[1:], 16))
        return _JS_SIMPLE_ESCAPES.get(token, token)

    decoded = _JS_ESCAPE_RE.sub(replace, value)
    # 处理 \uD83D\uDE00 这类代理对，避免留下孤立代理字符。
    return decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def string_literals(text: str) -> set[str]:
    """提取 JS/CSS 文本里的全部字符串字面量（含单引号、模板字符串、转义）。

    只做文本解析：不执行代码、不解析模板插值，返回解码后的值本身。
    空串和纯空白不返回，避免把占位空值当文案。
    """
    values: set[str] = set()
    for match in _STRING_LITERAL_RE.finditer(text or ""):
        value = _unescape_js(match.group("body"))
        if value.strip():
            values.add(value)
    return values


def class_tokens(text: str) -> set[str]:
    """从字符串字面量里提取 CSS 类名（BEM / CSS Modules 风格）。

    要求至少含一个 - 或 _，避免把普通英文单词（chat、primary）当成类名。
    """
    tokens: set[str] = set()
    for match in _CLASS_ATTR_RE.finditer(text or ""):
        value = _unescape_js(match.group("body"))
        for token in re.split(r"\s+", value):
            token = token.strip()
            if len(token) >= 2 and _CLASS_TOKEN_RE.fullmatch(token):
                tokens.add(token)
    for value in string_literals(text):
        for token in re.split(r"\s+", value):
            token = token.strip()
            if (
                len(token) >= 4
                and ("-" in token or "_" in token)
                and _CLASS_TOKEN_RE.fullmatch(token)
            ):
                tokens.add(token)
    return tokens


def dom_attrs(text: str) -> set[str]:
    """提取 JSX/对象字面量里的 DOM 属性名（aria-*/data-*/className/onClick 等）。"""
    attrs: set[str] = set()
    for match in _DOM_ATTR_RE.finditer(text or ""):
        name = match.group("quoted") or match.group("squoted") or match.group("bare") or ""
        if name in _DOM_ATTR_NAMES or _DOM_ATTR_PREFIX_RE.match(name):
            attrs.add(name)
    return attrs


def cjk_strings(text: str) -> set[str]:
    """所有含中文的字符串字面量（单引号/模板/unicode 转义同样覆盖）。

    额外保留旧的双引号正则结果：历史样本里有「{"captcha:"人机验证失败"」这种
    字段名缺引号的畸形片段，严格字面量解析会漏掉，旧行为必须兼容。
    """
    values = {value for value in string_literals(text) if _CJK_SEARCH_RE.search(value)}
    values.update(_CJK_RE.findall(text))
    return values


def api_paths(text: str) -> set[str]:
    return set(_API_RE.findall(text))


def i18n_keys(text: str) -> set[str]:
    """只认「值里带中文」的 key: "..." 对，避免把 isDark / provider 这类代码属性当文案 key。"""
    return {
        match.group(1)
        for match in _KEY_RE.finditer(text)
        if re.search(r"[\u4e00-\u9fff]", match.group(2))
    }


def i18n_values(text: str) -> dict[str, list[str]]:
    """返回「值里带中文」的 key → 所有出现值（含同 key 的英文词条）。

    一个 key 在语言包里可能出现多次（中文/英文各一条），这里保留全部值，
    供删除引用时还原出用户实际看到的提示文案。
    """
    values: dict[str, list[str]] = {}
    cjk_keys: set[str] = set()
    for match in _KEY_RE.finditer(text):
        key, value = match.group(1), match.group(2)
        bucket = values.setdefault(key, [])
        if value not in bucket:
            bucket.append(value)
        if re.search(r"[\u4e00-\u9fff]", value):
            cjk_keys.add(key)
    return {key: values[key] for key in cjk_keys}


def _useful_code_piece(piece: str) -> bool:
    """过滤 commit / 哈希清单这类纯构建片段，只留代码里有意义的改动。"""
    value = piece.strip()
    if len(value) < 2 or _HEX_ONLY_RE.fullmatch(value):
        return False
    if value.startswith("commitId:") or value.startswith("commit_id:"):
        return False
    # rspack 的 `.u` / `.k` 哈希表长这样：2653:"59fba56615",2679:"f5ad16022e"...
    # 它只说明构建产物换了名字，不是业务代码；不排掉会制造假“代码变化”。
    if _RUNTIME_MAP_PAIR_RE.fullmatch(value):
        return False
    # 先用廉价条件挡掉绝大多数普通代码片段，避免对每一段都跑 findall。
    if len(value) > 20 and value.count(":") >= 3 and '"' in value:
        if len(_RUNTIME_MAP_PAIR_RE.findall(value)) >= 3:
            return False
    return True


def _normalize_identifiers(segment: str) -> str:
    """把代码段里的局部变量名替换成占位符，保留属性名和对象键。"""
    out: list[str] = []
    last = 0
    for match in _IDENT_RE.finditer(segment):
        name = match.group(0)
        if name in _JS_KEYWORDS:
            continue
        before = segment[max(0, match.start() - 2) : match.start()]
        after = segment[match.end() : match.end() + 1]
        if before.endswith(".") or before.endswith("?."):
            continue
        if after == ":":
            continue
        out.append(segment[last : match.start()])
        out.append("$")
        last = match.end()
    out.append(segment[last:])
    return "".join(out)


def _normalize_code_piece(piece: str) -> str:
    """minifier 归一化：变量改名/函数签名变化后仍视为同一段代码。

    只用于语义分类，不改变 raw added/removed 正文字段；字符串字面量原样
    保留（类名/文案差异不能被抹掉），关键字和属性名也保留。
    """
    value = re.sub(r"\s+", "", piece or "")
    if not value:
        return ""
    value = _FUNC_SIG_RE.sub("function()", value)
    parts: list[str] = []
    last = 0
    for match in _STRING_LITERAL_RE.finditer(value):
        parts.append(_normalize_identifiers(value[last : match.start()]))
        parts.append(match.group(0))
        last = match.end()
    parts.append(_normalize_identifiers(value[last:]))
    return "".join(parts)


def code_diff_pieces(old_text: str, new_text: str, *, limit: int = 60) -> dict:
    """按语句片段返回 old→new 的新增/删除片段（双向）。

    added / removed 是 raw 片段，供 _file_diff 保留真实 diff 计数；
    semantic_added / semantic_removed 排除 minifier 变量改名、函数签名
    重排这类构建噪声，只用于语义分类。raw 计数始终保留。
    """
    old_all = {piece for piece in _CODE_SPLIT_RE.split(old_text or "") if piece}
    new_all = {piece for piece in _CODE_SPLIT_RE.split(new_text or "") if piece}
    cache_key = (hash(old_text or ""), len(old_text or ""), hash(new_text or ""), len(new_text or ""))
    cached = _DIFF_CACHE.get(cache_key)
    if cached is None:
        added_all = sorted((piece for piece in new_all - old_all if _useful_code_piece(piece)), key=len, reverse=True)
        removed_all = sorted((piece for piece in old_all - new_all if _useful_code_piece(piece)), key=len, reverse=True)
        old_norm = {_normalize_code_piece(piece) for piece in old_all if _useful_code_piece(piece)}
        new_norm = {_normalize_code_piece(piece) for piece in new_all if _useful_code_piece(piece)}
        cached = {
            "added": added_all,
            "removed": removed_all,
            "semantic_added": [piece for piece in added_all if _normalize_code_piece(piece) not in old_norm],
            "semantic_removed": [piece for piece in removed_all if _normalize_code_piece(piece) not in new_norm],
            "raw_added_count": len(added_all),
            "raw_removed_count": len(removed_all),
        }
        if len(_DIFF_CACHE) >= 8:
            _DIFF_CACHE.clear()
        _DIFF_CACHE[cache_key] = cached
    return {
        "added": cached["added"][:limit],
        "removed": cached["removed"][:limit],
        "semantic_added": cached["semantic_added"][:limit],
        "semantic_removed": cached["semantic_removed"][:limit],
        "raw_added_count": cached["raw_added_count"],
        "raw_removed_count": cached["raw_removed_count"],
    }


def code_diff_snippets(old_text: str, new_text: str, *, limit: int = 3, width: int = 260) -> list[str]:
    """从变更分片的语句片段里找新增代码，并给出上下文。

    针对压缩后的单行 JS：按 ; , { } 切段做集合差，能避开整包重排的噪音，
    留下 `!o&&...`、`oE:"..."` 这类真正新增的表达式。
    """
    added = code_diff_pieces(old_text, new_text, limit=max(limit * 4, limit))["added"]
    out: list[str] = []
    for piece in added:
        index = new_text.find(piece)
        if index < 0:
            continue
        begin = max(0, index - width // 2)
        snippet = "…" + new_text[begin : index + len(piece) + width // 2] + "…"
        if snippet not in out:
            out.append(snippet)
        if len(out) >= limit:
            break
    return out


def css_rules(text: str) -> set[str]:
    r"""提取 CSS 叶子规则；@media/@supports/@keyframes 等嵌套块会被展开。

    旧实现用 [^{}]+\{[^{}]*\} 只认单层规则：@media 整块会被当成一条规则，
    内部真正的 .a{...} 反而看不到。这里按大括号配对逐层展开，只把
    不含子块的叶子规则（选择器 + 声明）作为一条规则返回。
    """
    source = text or ""
    rules: set[str] = set()
    stack: list[tuple[int, int]] = []  # (kind, selector_start)
    segment_start = 0
    for index, char in enumerate(source):
        if char == "{":
            selector = source[segment_start:index].strip()
            stack.append((1 if selector.startswith("@") else 0, segment_start))
            segment_start = index + 1
        elif char == "}":
            if not stack:
                segment_start = index + 1
                continue
            kind, selector_start = stack.pop()
            if kind == 0:
                # 找到与 selector_start 对应的最后一个 "{"：selector 就是它之前的内容
                brace = source.rfind("{", selector_start, index)
                if brace >= 0:
                    selector = source[selector_start:brace].strip()
                    block = source[brace + 1:index].strip()
                    if selector and block and "{" not in block and "}" not in block:
                        selector = re.sub(r"\s+", " ", selector)
                        block = re.sub(r"\s+", " ", block)
                        rules.add(selector + "{" + block + "}")
            segment_start = index + 1
    return rules
