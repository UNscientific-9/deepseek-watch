"""前端资源运行时清单与镜像（新流水线的「镜像方案」）。

旧 webwatch 靠解析主脚本里的 rspack 运行时映射，把页面没有直接引用的
按需加载 chunk 也纳入比对。新流水线原来只跟 HTML 里直接出现的 script/style，
平台控制台这类「页面空壳、文案在 chunk 里」的站会漏掉。本模块只做纯文本
解析，不联网、不执行下载到的 JS，供 compare.py 抓取后组装完整资源清单。

本模块同时提供按旧 webwatch.bundle_mirror 口径补齐的资源发现 API：
page_assets（页面资源）、css_refs（CSS 内引用展开）、kind_for_url（按扩展名
判类型）、css_chunk_url（platform .k 常量式 CSS 分片）与 runtime_maps_usable。
"""

from __future__ import annotations

import re
import urllib.parse
from html.parser import HTMLParser

from . import net

# 主脚本入口：main / index / app / runtime / framework / polyfills（可带哈希）。
_ENTRY_CANDIDATE_RE = re.compile(
    r"/(?:main|index|app|runtime|framework|polyfills)(?:[.-]|$)", re.I)

# 资源扩展名分组（与旧 webwatch.bundle_mirror 的镜像口径一致）。
_JS_EXTS = frozenset({".js", ".mjs", ".cjs"})
_CSS_EXTS = frozenset({".css"})
FONT_EXTS = (".woff", ".woff2", ".ttf", ".otf", ".eot")
_IMAGE_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".avif", ".bmp"})
_MANIFEST_EXTS = frozenset({".json", ".webmanifest", ".manifest"})
_NON_SCRIPT_KINDS = frozenset({"css", "font", "image", "manifest"})
_SKIP_URL_PREFIXES = ("data:", "blob:", "javascript:", "mailto:", "#")


def kind_for_url(url: str) -> str:
    """按 URL 扩展名判断资源类型：js / css / font / image / manifest / other。"""
    try:
        path = urllib.parse.urlsplit(str(url or "").strip()).path
    except ValueError:
        return "other"
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return "other"
    ext = "." + name.rsplit(".", 1)[-1].lower()
    if ext in _JS_EXTS:
        return "js"
    if ext in _CSS_EXTS:
        return "css"
    if ext in FONT_EXTS:
        return "font"
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _MANIFEST_EXTS:
        return "manifest"
    return "other"


def _host_allowed(url: str, hosts: frozenset[str]) -> bool:
    """host 等于白名单项或是它的子域才算允许；空集合表示不过滤。

    hosts 必须是 net.normalize_hosts 归一化过的集合：page_assets / css_refs
    在入口只算一次，不给每个引用重建一遍。
    """
    if not hosts:
        return True
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    return net.host_in_allowlist(host, hosts)


def _normalize_url(url: str) -> str:
    """去掉 fragment，保留 query；其他部分原样。"""
    parts = urllib.parse.urlsplit(str(url or "").strip())
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _absolute_url(raw: str, base_url: str,
                  hosts: frozenset[str] = frozenset()) -> str:
    """把页面 / CSS 里的引用转成受白名单约束的绝对 http(s) URL。"""
    value = str(raw or "").strip().strip("\"'")
    if not value or value.lower().startswith(_SKIP_URL_PREFIXES):
        return ""
    if value.startswith("//"):
        value = "https:" + value
    try:
        absolute = _normalize_url(urllib.parse.urljoin(base_url, value))
        scheme = urllib.parse.urlsplit(absolute).scheme.lower()
    except ValueError:
        return ""
    if scheme not in ("http", "https"):
        return ""
    if not _host_allowed(absolute, hosts):
        return ""
    return absolute


_HASH_SUFFIX_RE = re.compile(r"^(.*?)[.-]([0-9a-f]{8,})$", re.I)


def _logical_name(url: str) -> str:
    """URL 的逻辑名：去掉文件名里的内容哈希，保留目录（与旧链路同口径）。"""
    path = urllib.parse.urlsplit(str(url or "")).path
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return name or path
    stem, ext = name.rsplit(".", 1)
    match = _HASH_SUFFIX_RE.match(stem)
    if match:
        stem = match.group(1)
    folder = "/".join(path.split("/")[1:-1])
    return f"{folder}/{stem}.{ext}" if folder else f"{stem}.{ext}"


# ---------------------------------------------------------------------------
# 页面资源解析
# ---------------------------------------------------------------------------

_CSS_URL_RE = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s]*))\s*\)""", re.I)
_CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\(\s*)?["']?([^"'\s);]+)""", re.I)


class _PageAssetParser(HTMLParser):
    """收集页面里的脚本 / 样式 / modulepreload / preload / 图片 / 字体 / manifest。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base_href = ""
        self.refs: list[tuple[str, str, str]] = []  # (raw_url, kind, role)
        self.style_blocks: list[str] = []
        self._in_style = False
        self._style_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): (value or "") for key, value in attrs}
        tag = tag.lower()
        if tag == "base":
            if not self.base_href and values.get("href"):
                self.base_href = values["href"].strip()
        elif tag == "script":
            src = values.get("src", "").strip()
            if src:
                self.refs.append((src, "js", "entry"))
        elif tag == "link":
            href = values.get("href", "").strip()
            if not href:
                return
            rel = set(values.get("rel", "").lower().split())
            as_value = values.get("as", "").lower().strip()
            if "stylesheet" in rel:
                self.refs.append((href, "css", "entry"))
            elif "modulepreload" in rel:
                self.refs.append((href, "js", "entry"))
            elif "preload" in rel:
                kind = {"script": "js", "style": "css",
                        "font": "font", "image": "image"}.get(as_value)
                self.refs.append(
                    (href, kind or kind_for_url(href),
                     "asset" if as_value in ("font", "image") else "entry"))
            elif "manifest" in rel:
                self.refs.append((href, "manifest", "asset"))
            elif "icon" in rel or "apple-touch-icon" in rel or "shortcut" in rel:
                self.refs.append((href, "image", "asset"))
        elif tag == "img":
            self._append_media(values, "src", "image")
            self._append_srcset(values.get("srcset", ""))
        elif tag == "source":
            self._append_media(values, "src", "")
            self._append_srcset(values.get("srcset", ""))
        elif tag == "video":
            poster = values.get("poster", "").strip()
            if poster:
                self.refs.append((poster, "image", "asset"))
            self._append_media(values, "src", "")
        elif tag == "audio":
            self._append_media(values, "src", "")
        elif tag == "style":
            self._in_style = True
            self._style_parts = []

    def _append_media(self, values: dict, attr: str, forced_kind: str) -> None:
        src = values.get(attr, "").strip()
        if src:
            self.refs.append((src, forced_kind or kind_for_url(src), "asset"))

    def _append_srcset(self, srcset: str) -> None:
        for candidate in _srcset_urls(srcset):
            self.refs.append((candidate, kind_for_url(candidate), "asset"))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "style" and self._in_style:
            self._in_style = False
            text = "".join(self._style_parts).strip()
            if text:
                self.style_blocks.append(text)
            self._style_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._style_parts.append(data)


def _srcset_urls(srcset: str) -> list[str]:
    """拆 srcset："url 1x, url 2x" -> ["url", "url"]（data: 交给上层过滤）。

    data: URL 内部本身带逗号，不能按逗号硬切；遇到 data: 时整段读到空白为止，
    后面再跳过该候选的描述符。
    """
    text = str(srcset or "")
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        while pos < length and (text[pos].isspace() or text[pos] == ","):
            pos += 1
        if pos >= length:
            break
        start = pos
        if text[start:start + 5].lower() == "data:":
            while pos < length and not text[pos].isspace():
                pos += 1
        else:
            while pos < length and not text[pos].isspace() and text[pos] != ",":
                pos += 1
        candidate = text[start:pos].strip()
        if candidate:
            out.append(candidate)
        while pos < length and text[pos] != ",":
            pos += 1
        pos += 1
    return out


def css_refs(css_text: str, css_url: str, allowed_hosts=()) -> list[str]:
    """提取 CSS 里的 url(...) 与 @import 引用，转绝对 URL 并去重。

    排除 data: / blob: / javascript: / mailto: / #fragment；只保留 http(s)
    且通过 allowed_hosts 的地址（空白名单不过滤）。返回顺序与旧
    webwatch.bundle_mirror 一致：先全部 url(...)，再全部 @import。
    """
    return _css_refs(css_text, css_url, net.normalize_hosts(allowed_hosts))


def _css_refs(css_text: str, css_url: str, hosts: frozenset[str]) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        absolute = _absolute_url(raw, css_url, hosts)
        if absolute and absolute not in seen:
            seen.add(absolute)
            refs.append(absolute)

    for match in _CSS_URL_RE.finditer(str(css_text or "")):
        add(next((group for group in match.groups() if group is not None), ""))
    for match in _CSS_IMPORT_RE.finditer(str(css_text or "")):
        add(match.group(1))
    return refs


def page_assets(html: str, page_url: str, allowed_hosts=()) -> list[dict]:
    """解析页面直接引用的资源；返回 [{"url","kind","role","name"}]。

    覆盖 script / stylesheet / modulepreload / preload / manifest / icon /
    img(src,srcset) / source / video(poster,src) / audio 与内联 style 里的
    CSS 引用。URL 已按 <base href> 与页面地址转绝对、去 fragment、过白名单；
    同一 URL 只保留一条（先 asset 后 entry 时升级为 entry）。
    """
    hosts = net.normalize_hosts(allowed_hosts)
    parser = _PageAssetParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001 - 畸形 HTML 不应让整轮采集失败
        pass
    base = urllib.parse.urljoin(page_url, parser.base_href or page_url)
    by_url: dict[str, dict] = {}

    def add(raw: str, kind: str, role: str) -> None:
        absolute = _absolute_url(raw, base, hosts)
        if not absolute:
            return
        existing = by_url.get(absolute)
        if existing:
            # preload 先出现、script 后出现时，以真正的 entry 身份为准。
            if existing["role"] == "asset" and role == "entry":
                existing["role"] = "entry"
                existing["kind"] = kind if kind != "other" else existing["kind"]
            return
        by_url[absolute] = {
            "url": absolute,
            "kind": kind or "other",
            "role": role,
            "name": _logical_name(absolute),
        }

    for raw, kind, role in parser.refs:
        add(raw, kind, role)
    inline_css = "\n".join(parser.style_blocks)
    for ref in _css_refs(inline_css, base, hosts):
        add(ref, kind_for_url(ref), "asset")
    return list(by_url.values())


# ---------------------------------------------------------------------------
# rspack 运行时映射
# ---------------------------------------------------------------------------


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
                return text[begin:pos + 1], pos + 1
    raise ValueError("对象没有闭合")


def _parse_pairs(obj: str) -> dict[str, str]:
    """解析 `{100:"hash", "name":"hash"}`；数字键和带引号的键都接受。"""
    return {
        match.group(1): match.group(2)
        for match in re.finditer(r'["\']?([0-9A-Za-z_-]+)["\']?\s*:\s*"([^"]+)"', obj)
    }


def _object_assignment_map(text: str, key: str) -> dict | None:
    """解析对象式运行时映射（如 Chat 的 `.k={5:"cccc3333"}`）。"""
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
            return {"prefix": "", "names": {}, "hashes": hashes,
                    "constant": "", "object": True}
    return None


def runtime_map(text: str, marker: str, suffix: str, key: str = "") -> dict | None:
    """解析 rspack 运行时里的 `.u`（JS）/ `.k`（CSS）资源映射。

    与旧 webwatch.frontend_runtime.runtime_map 同口径：chat 是「名字表 + 哈希表」
    两个对象，platform 只有哈希表一个对象；解析失败返回 None，不把整轮采集判失败。
    """
    match = re.search(marker, text)
    if not match:
        return _object_assignment_map(text, key) if key else None
    start = match.start()
    end = text.find(suffix, start)
    if end < 0:
        return _object_assignment_map(text, key) if key else None
    segment = text[start:end + len(suffix)]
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
            r'\.\w+\s*=\s*e\s*=>\s*"[^"]*"\s*\+\s*e\s*\+\s*"\.([^"]+)"', segment)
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


# rspack 压缩后的对象键会把 1000 写成 1e3；直接按字符串解析会拼出
# `1e3.<hash>.js` 这种 404 地址（旧 bundle_mirror 已有同样的归一化补丁）。
_EXPONENT_KEY_RE = re.compile(r"(?<=[{,])(\d+)e(\d+)(?=\s*:)", re.I)


def _normalize_exponent_keys(text: str) -> str:
    return _EXPONENT_KEY_RE.sub(
        lambda match: str(int(match.group(1)) * (10 ** int(match.group(2)))), text)


def parse_runtime_maps(text: str) -> dict:
    """返回 {"js": map|None, "css": map|None}；解析失败时对应项为 None。"""
    text = _normalize_exponent_keys(text or "")
    return {
        "js": runtime_map(text, r"\.u\s*=\s*e\s*=>", '.js"', key="u"),
        "css": runtime_map(text, r"\.k\s*=\s*e\s*=>", '.css"', key="k"),
    }


def merge_runtime_maps(base: dict | None, extra: dict | None) -> dict | None:
    """合并多个主脚本解析出的映射；同一 chunk id 以先解析到的为准。"""
    if not base:
        return extra
    if not extra:
        return base
    merged = {
        "prefix": base.get("prefix") or extra.get("prefix") or "",
        "names": dict(base.get("names") or {}),
        "hashes": dict(base.get("hashes") or {}),
        "constant": str(base.get("constant") or extra.get("constant") or ""),
        "object": bool(base.get("object") or extra.get("object")),
    }
    for chunk_id, name in (extra.get("names") or {}).items():
        merged["names"].setdefault(chunk_id, name)
    for chunk_id, digest in (extra.get("hashes") or {}).items():
        merged["hashes"].setdefault(chunk_id, digest)
    return merged


def _asset_base(main_js_url: str, prefix: str) -> str:
    if "/static/" in main_js_url:
        return main_js_url.split("/static/", 1)[0] + "/" + prefix
    return main_js_url.rsplit("/", 1)[0] + "/" + prefix


def css_chunk_url(main_js_url: str, name: str, constant: str,
                  prefix: str = "") -> str:
    """按 rspack 的 `.k` 常量拼 CSS 分片 URL；不适用时返回空串。

    与旧 webwatch.frontend_runtime.css_chunk_url 同口径；constant 允许带
    `.css` 后缀（platform 的 `.k=e=>"static/"+e+".cccc3333.css"`）。
    """
    if not main_js_url or not name or not constant:
        return ""
    value = str(constant).strip()
    if value.endswith(".css"):
        value = value[:-4]
    if not value:
        return ""
    return f"{_asset_base(main_js_url, prefix or 'static/')}{name}.{value}.css"


def _has_hashes(mapping: dict | None) -> bool:
    if not isinstance(mapping, dict):
        return False
    hashes = mapping.get("hashes")
    if not isinstance(hashes, dict):
        return False
    return any(str(digest or "").strip() for digest in hashes.values())


def runtime_maps_usable(maps: dict | None) -> bool:
    """映射是否真的能生成 chunk。

    只有 JS / CSS 哈希表，或 platform 的 CSS 常量配合 JS 哈希表才可用；
    None / 空 dict / 空哈希表 / 只有 names 或只有 constant 的残缺映射都是 False。
    """
    if not isinstance(maps, dict):
        return False
    return _has_hashes(maps.get("js")) or _has_hashes(maps.get("css"))


def chunk_urls(main_js_url: str, maps: dict | None, ext: str,
               fallback_names: dict | None = None) -> list[dict]:
    """按 rspack 运行时映射生成全部 chunk 的 URL（旧镜像方案的核心）。"""
    if not maps or not maps.get("hashes"):
        return []
    base = _asset_base(main_js_url, str(maps.get("prefix") or "static/"))
    names = maps.get("names") or fallback_names or {}
    entries = []
    for chunk_id, digest in maps["hashes"].items():
        name = names.get(chunk_id, chunk_id)
        entries.append({
            "url": f"{base}{name}.{digest}.{ext}",
            "kind": ext,
            "role": "chunk",
            "runtime_hash": str(digest),
            "name": str(name),
        })
    return entries


def is_main_script_url(url: str) -> bool:
    """这个 URL 像不像 rspack 的主脚本入口（main/index/app/runtime…）。

    CSS / 字体 / 图片 / manifest 即使文件名带 main 也不算主脚本。
    """
    text = str(url or "")
    if not text or kind_for_url(text) in _NON_SCRIPT_KINDS:
        return False
    return bool(_ENTRY_CANDIDATE_RE.search(text))


def main_script_urls(html: str, page_url: str, allowed_hosts=()) -> list[str]:
    """页面里像主脚本的 URL（最多 10 个，和旧 _load_main_js 口径一致）。"""
    urls: list[str] = []
    for item in page_assets(html, page_url, allowed_hosts=allowed_hosts):
        if item.get("kind") not in ("js", "script"):
            continue
        url = str(item.get("url") or "")
        if is_main_script_url(url):
            urls.append(url)
    return urls[:10]


def mirror_assets(main_js_url: str, maps: dict | None,
                  direct_assets: list[dict] | None = None) -> list[dict]:
    """直接引用资源 + 运行时清单里的全部 chunk，按 URL 去重。

    - direct_assets 原样保留 role（asset / entry）；
    - JS / CSS 哈希 chunk 输出 kind js/css、role chunk、runtime_hash、name；
    - platform 的 CSS 常量模式按每个 JS chunk 的 name 生成 CSS 候选，
      标 optional=True（404 属于正常候选落空，不能当缺文件）。
    """
    by_url: dict[str, dict] = {}

    def add(item: dict) -> None:
        url = str(item.get("url") or "")
        if url:
            by_url.setdefault(url, item)

    for item in direct_assets or ():
        if not isinstance(item, dict) or not item.get("url"):
            continue
        entry = {
            "url": str(item["url"]),
            "kind": str(item.get("kind") or "script"),
            "role": str(item.get("role") or "entry"),
        }
        if item.get("name"):
            entry["name"] = str(item["name"])
        add(entry)
    if not runtime_maps_usable(maps):
        return list(by_url.values())
    js_map = maps.get("js") if isinstance(maps.get("js"), dict) else None
    css_map = maps.get("css") if isinstance(maps.get("css"), dict) else None
    if css_map and not css_map.get("names") and js_map:
        css_map = {
            **css_map,
            "names": js_map.get("names") or {},
            "prefix": css_map.get("prefix") or js_map.get("prefix") or "",
        }
    js_chunks: list[dict] = []
    if _has_hashes(js_map):
        js_chunks = chunk_urls(main_js_url, js_map, "js")
        for item in js_chunks:
            add(item)
    if _has_hashes(css_map):
        for item in chunk_urls(main_js_url, css_map, "css",
                               fallback_names=(js_map or {}).get("names")):
            add(item)
    elif css_map and str(css_map.get("constant") or "").strip():
        # platform 的 `.k=e=>"static/"+e+".<常量>.css"`：每个 JS chunk 都可能带 CSS，
        # 按 name + 常量拼 URL；404 属于正常情况，由调用方记入缺失候选。
        constant = str(css_map.get("constant") or "").strip()
        prefix = str(css_map.get("prefix") or "")
        for js_item in js_chunks:
            name = str(js_item.get("name") or "")
            url = css_chunk_url(main_js_url, name, constant, prefix)
            if not url:
                continue
            add({
                "url": url,
                "kind": "css",
                "role": "chunk",
                "name": name,
                "optional": True,
            })
    return list(by_url.values())
