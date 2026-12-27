"""页面 URL 的归一化口径。

清单里的页面、sitemap 里的页面、排除列表必须用同一个 key 比较；否则
「英文路径 / 中文镜像 / 结尾斜杠」的差异会让排除静默失效。
"""
from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit

DOCS_HOST = "api-docs.deepseek.com"


def normalize_page_url(url: str) -> str:
    text = str(url).strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return text
    path = parts.path or "/"
    if host == DOCS_HOST:
        low = path.lower()
        if low.endswith(".xml") or "/sitemap" in low:
            return ""
        if not path.endswith("/"):
            path += "/"
        if not (path.startswith("/zh-cn/") or path == "/zh-cn"):
            path = "/zh-cn" + path
        return "https://" + DOCS_HOST + path
    last = path.rsplit("/", 1)[-1]
    if not path.endswith("/") and "." not in last:
        path += "/"
    return urlunsplit((parts.scheme, host, path, parts.query, parts.fragment))


def normalize_page_urls(urls: Iterable[str]) -> tuple[str, ...]:
    ordered: dict[str, None] = {}
    for url in urls:
        if key := normalize_page_url(url):
            ordered[key] = None
    return tuple(ordered)
