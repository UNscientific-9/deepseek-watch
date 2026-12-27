"""在真实录像上做定点改动，制造「这一轮真的变了」的场景。

为什么不用编造的假页面：编的页面只走得到解析器最顺的那条路，真实页面的空白、实体
转义、注释、脚本才是抽取口径真正要面对的东西。改动真实正文里的几个字、其余字节
原样保留，抽出来的差异才可信。

allowed 限定「这条任务这一轮真的请求过的 URL」：不限定就会改到别的任务的资源上，
跑出来零差异，看着像通过，其实什么都没测到。
"""
from __future__ import annotations

import base64
import json as jsonlib
import re
from typing import Any, Callable

from . import tape

MUTATORS = ("text", "asset", "json", "version", "gone", "new", "fail", "truncate")
PROBE_TOKEN = "等价探针"
_CJK = re.compile(r"[\u4e00-\u9fff]{6,}")
_URL_BLOCK = re.compile(r"<url>.*?</url>", re.DOTALL)
_VERSION = re.compile(r"^(v?)(\d+)\.(\d+)(?:\.(\d+))?")
_ANY_VERSION = re.compile(r"\b(\d+\.\d+\.\d+)\b")
_LOC = re.compile(r"<loc>(.*?)</loc>", re.DOTALL)


def _header(entry: tape.Entry, name: str) -> str:
    return str(entry.headers.get(name, ""))


def _is_html(entry: tape.Entry) -> bool:
    return "text/html" in _header(entry, "content-type").lower()


def _is_js(entry: tape.Entry) -> bool:
    ctype = _header(entry, "content-type").lower()
    return "javascript" in ctype or entry.url.endswith(".js")


def _is_json(entry: tape.Entry) -> bool:
    return "json" in _header(entry, "content-type").lower()


# 变化观测站真正会比对的那些字段：改它们才走得到「变了」那条路，
# 改别的字段等于什么都没改，跑出来零差异只会让人误以为测过了。
WATCHED_KEYS = ("tag_name", "latest", "version", "name", "sha", "title", "message")


def _mutate_string(value: str) -> str:
    match = _VERSION.match(value)
    if match:
        prefix = match.group(1)
        parts = [int(group) for group in match.groups()[1:] if group is not None]
        parts[-1] += 1
        return prefix + ".".join(str(part) for part in parts) + value[match.end():]
    return value + "-equiv-probe"


def _watched(value: Any, keys: tuple[str, ...]) -> tuple[Any, str]:
    if isinstance(value, dict):
        for wanted in keys:
            if isinstance(value.get(wanted), str) and len(value[wanted]) >= 3:
                return {**value, wanted: _mutate_string(value[wanted])}, wanted
        for key in sorted(value):
            changed, note = _watched(value[key], keys)
            if note:
                return {**value, key: changed}, note
        return value, ""
    if isinstance(value, list):
        for index, item in enumerate(value):
            changed, note = _watched(item, keys)
            if note:
                return [*value[:index], changed, *value[index + 1:]], note
        return value, ""
    return value, ""


def _first_string(value: Any) -> tuple[Any, str]:
    if isinstance(value, dict):
        for key in sorted(value):
            changed, note = _first_string(value[key])
            if note:
                return {**value, key: changed}, note
        return value, ""
    if isinstance(value, list):
        for index, item in enumerate(value):
            changed, note = _first_string(item)
            if note:
                return [*value[:index], changed, *value[index + 1:]], note
        return value, ""
    if isinstance(value, str) and len(value) >= 4:
        return _mutate_string(value), "首个字符串"
    return value, ""


def json(entries: list[tape.Entry], allowed: set[str] | None = None,
         *, limit: int = 2) -> tuple[list[tape.Entry], str]:
    """改一个真实 JSON 接口里的版本号 / 字符串：走「接口返回值变了」那条路。"""
    bodies: dict[str, bytes] = {}
    notes: list[str] = []
    for url in _urls(entries, _is_json, limit, allowed):
        entry = next(item for item in entries if item.url == url and not item.error)
        try:
            data = jsonlib.loads(entry.body().decode("utf-8", "replace"))
        except ValueError:
            continue
        bumped, note = _watched(data, WATCHED_KEYS)
        if not note:
            bumped, note = _first_string(data)
        if not note:
            continue
        bodies[url] = jsonlib.dumps(bumped, ensure_ascii=False).encode("utf-8")
        notes.append(url.rsplit("/", 1)[-1] + ":" + note)
    return _patch(entries, bodies), ("改了 " + str(len(bodies)) + " 个 JSON 接口（"
                                     + "；".join(notes[:2]) + "）" if bodies else "没有 JSON 接口，跳过")


def version(entries: list[tape.Entry], allowed: set[str] | None = None,
            *, limit: int = 2) -> tuple[list[tape.Entry], str]:
    """把正文里出现的版本号逐个 +1：走「版本号变了」那条路。

    应用商店页 / 桌面更新源这类任务，正文里中文怎么写都不影响结论，能影响的只有
    版本号本身。改前几个版本号（而不是只改第一个），是因为页面上往往还混着浏览器
    / 系统版本号，只改第一个经常打不中。
    """
    bodies: dict[str, bytes] = {}
    for url in _urls(entries, lambda item: bool(_ANY_VERSION.search(
            item.body().decode("utf-8", "replace"))), limit, allowed):
        entry = next(item for item in entries if item.url == url and not item.error)
        text = entry.body().decode("utf-8", "replace")
        seen: set[str] = set()
        for match in list(_ANY_VERSION.finditer(text))[:40]:
            if len(seen) >= 5:
                break
            token = match.group(1)
            if token in seen:
                continue
            seen.add(token)
            parts = [int(part) for part in token.split(".")]
            parts[-1] += 1
            text = text.replace(token, ".".join(str(part) for part in parts))
        bodies[url] = text.encode("utf-8")
    return _patch(entries, bodies), "改了 " + str(len(bodies)) + " 个页面里的版本号"


def _is_sitemap(entry: tape.Entry) -> bool:
    return "sitemap" in entry.url.lower() and "<urlset" in entry.body().decode("utf-8", "replace")


def _rebuild(entry: tape.Entry, body: bytes) -> tape.Entry:
    headers = {k: v for k, v in entry.headers.items() if k not in ("etag", "last-modified")}
    headers["content-length"] = str(len(body))
    return tape.Entry(
        seq=entry.seq, method=entry.method, url=entry.url, accept=entry.accept,
        referer=entry.referer, conditional=entry.conditional,
        other_names=entry.other_names, channel=entry.channel, task=entry.task,
        status=200, final_url=entry.final_url or entry.url, redirects=entry.redirects,
        headers=headers, body_b64=base64.b64encode(body).decode("ascii"))


def _urls(entries: list[tape.Entry], predicate: Callable[[tape.Entry], bool],
          limit: int, allowed: set[str] | None) -> list[str]:
    picked: list[str] = []
    for entry in entries:
        if entry.error or not predicate(entry) or entry.url in picked:
            continue
        if allowed is not None and entry.url not in allowed:
            continue
        picked.append(entry.url)
        if len(picked) >= limit:
            break
    return picked


def _patch(entries: list[tape.Entry], bodies: dict[str, bytes],
           errors: dict[str, dict] | None = None) -> list[tape.Entry]:
    errors = errors or {}
    out: list[tape.Entry] = []
    for entry in entries:
        if entry.url in errors:
            out.append(tape.Entry(
                seq=entry.seq, method=entry.method, url=entry.url, accept=entry.accept,
                referer=entry.referer, conditional=entry.conditional,
                other_names=entry.other_names, channel=entry.channel, task=entry.task,
                error=errors[entry.url]))
        elif entry.url in bodies:
            out.append(_rebuild(entry, bodies[entry.url]))
        else:
            out.append(entry)
    return out


def text(entries: list[tape.Entry], allowed: set[str] | None = None,
         *, limit: int = 4) -> tuple[list[tape.Entry], str]:
    """把真实正文里的几段中文换掉：走「内容变了」那条路。"""
    bodies: dict[str, bytes] = {}
    for url in _urls(entries, _is_html, limit, allowed):
        entry = next(item for item in entries if item.url == url and not item.error)
        body = entry.body().decode("utf-8", "replace")
        matches = list(_CJK.finditer(body))
        if not matches:
            continue
        hit = matches[-1]
        size = max(len(PROBE_TOKEN), len(hit.group()) // len(PROBE_TOKEN) * len(PROBE_TOKEN))
        patched = body[:hit.start()] + (PROBE_TOKEN * (size // len(PROBE_TOKEN))) + body[hit.end():]
        # 换掉的那段中文可能落在脚本 / 样式里，抽取层看不见；再往正文末尾插一段
        # 可见文字，保证「内容变了」这条路上一定有东西被抽出来。
        closing = patched.lower().rfind("</body>")
        block = "<p>" + PROBE_TOKEN + "新增段落</p>"
        patched = (patched[:closing] + block + patched[closing:]) if closing >= 0 else patched + block
        bodies[url] = patched.encode("utf-8")
    return _patch(entries, bodies), "改写了 " + str(len(bodies)) + " 个页面正文"


def asset(entries: list[tape.Entry], allowed: set[str] | None = None,
          *, limit: int = 3) -> tuple[list[tape.Entry], str]:
    """在真实前端包里加一行注释：走「资源字节变了」那条路。"""
    bodies: dict[str, bytes] = {}
    for url in _urls(entries, _is_js, limit, allowed):
        entry = next(item for item in entries if item.url == url and not item.error)
        if len(entry.body()) < 4096:
            continue
        bodies[url] = entry.body() + b"\n/* equiv-probe */\n"
    return _patch(entries, bodies), "改写了 " + str(len(bodies)) + " 个前端包"


def gone(entries: list[tape.Entry], allowed: set[str] | None = None,
         **_: object) -> tuple[list[tape.Entry], str]:
    """从 sitemap 里删掉一条：走「页面消失」那条路。"""
    for url in _urls(entries, _is_sitemap, 1, allowed):
        entry = next(item for item in entries if item.url == url and not item.error)
        body = entry.body().decode("utf-8", "replace")
        blocks = list(_URL_BLOCK.finditer(body))
        if len(blocks) < 3:
            continue
        hit = blocks[-1]
        loc = _LOC.search(hit.group())
        removed = loc.group(1).strip() if loc else ""
        patched = body[:hit.start()] + body[hit.end():]
        return _patch(entries, {url: patched.encode("utf-8")}), "sitemap 删掉 " + removed
    return entries, "没有可删的 sitemap 条目，跳过"


def new(entries: list[tape.Entry], allowed: set[str] | None = None,
        **_: object) -> tuple[list[tape.Entry], str]:
    """往 sitemap 里加一条并补上它的正文：走「新页面」那条路。"""
    sitemaps = _urls(entries, _is_sitemap, 1, allowed)
    pages = _urls(entries, _is_html, 1, allowed)
    if not sitemaps or not pages:
        return entries, "没有 sitemap 或页面样本，跳过"
    entry = next(item for item in entries if item.url == sitemaps[0] and not item.error)
    body = entry.body().decode("utf-8", "replace")
    blocks = list(_URL_BLOCK.finditer(body))
    base = ""
    for block in blocks:
        loc = _LOC.search(block.group())
        if loc:
            page = loc.group(1).strip().rstrip("/")
            base = page.rsplit("/", 1)[0] if "/" in page else ""
            break
    if not base:
        return entries, "sitemap 里取不到基准地址，跳过"
    probe_url = base + "/equiv-probe-2026/"
    inserted = "<url><loc>" + probe_url + "</loc></url>"
    anchor = blocks[0].end() if blocks else body.rfind("</urlset>")
    patched = body[:anchor] + inserted + body[anchor:]
    source = next(item for item in entries if item.url == pages[0] and not item.error)
    added = tape.Entry(
        seq=max(item.seq for item in entries) + 1, method="GET", url=probe_url,
        accept=source.accept, referer=source.referer, conditional={}, other_names=[],
        channel=source.channel, task=source.task, status=200, final_url=probe_url,
        headers={k: v for k, v in source.headers.items() if k not in ("etag", "last-modified")},
        body_b64=base64.b64encode(source.body()).decode("ascii"))
    return _patch(entries, {sitemaps[0]: patched.encode("utf-8")}) + [added], "sitemap 新增 " + probe_url


def fail(entries: list[tape.Entry], allowed: set[str] | None = None,
         **_: object) -> tuple[list[tape.Entry], str]:
    """让一个真实页面抓取失败：走「这一轮没比完」那条路。"""
    urls = _urls(entries, _is_html, 1, allowed)
    if not urls:
        return entries, "没有页面样本，跳过"
    error = {"kind": "http", "type": "HTTPStatusError", "url": urls[0],
             "reason": "HTTP 403 (等价性探针)", "status": 403, "retry_after": 0.0}
    return _patch(entries, {}, {urls[0]: error}), "让 " + urls[0] + " 返回 403"


def truncate(entries: list[tape.Entry], allowed: set[str] | None = None,
             **_: object) -> tuple[list[tape.Entry], str]:
    """sitemap 只留 3 条：走「残页保护」那条路。"""
    for url in _urls(entries, _is_sitemap, 1, allowed):
        entry = next(item for item in entries if item.url == url and not item.error)
        body = entry.body().decode("utf-8", "replace")
        blocks = list(_URL_BLOCK.finditer(body))
        if len(blocks) < 6:
            continue
        patched = body[:blocks[3].start()] + body[blocks[-1].end():]
        return _patch(entries, {url: patched.encode("utf-8")}), "sitemap 只留 3 条"
    return entries, "sitemap 条数不足，跳过"


def apply(name: str, entries: list[tape.Entry],
          allowed: set[str] | None = None) -> tuple[list[tape.Entry], str]:
    handler = globals().get(name)
    if name not in MUTATORS or not callable(handler):
        raise SystemExit("未知变异：" + name + "；可选：" + "、".join(MUTATORS))
    return handler(entries, allowed)
