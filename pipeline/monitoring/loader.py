"""监控清单的读取、校验与应用。

清单是「要监控哪些页面 / 商店 / 桌面更新渠道」的唯一数据源；这里只做数据校验和
结构转换，不导入 pipeline.config，避免循环导入。
"""
from __future__ import annotations

import copy
import ipaddress
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .pages import normalize_page_url

CATALOG_FILENAME = "catalog.json"
DEFAULT_CATALOG_PATH = Path(__file__).with_name(CATALOG_FILENAME)
TASK_IDS = ("docs.pages", "app.versions", "harness.desktop")
APP_PLATFORMS = ("ios", "android")
DESKTOP_PLATFORMS = ("win-x64", "mac-arm64")
HTTP_METHODS = ("GET", "HEAD")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


class CatalogError(ValueError):
    """监控清单不合法；启动期直接报错，避免静默少监控一个对象。"""


def _fail(where: str, message: str) -> None:
    raise CatalogError(f"{where}：{message}")


def _expect_dict(value: object, where: str) -> dict:
    if not isinstance(value, dict):
        _fail(where, "必须是对象")
    return value


def _expect_list(value: object, where: str) -> list:
    if not isinstance(value, list):
        _fail(where, "必须是数组")
    return value


def _expect_str(value: object, where: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str):
        _fail(where, "必须是字符串")
    text = value.strip()
    if nonempty and not text:
        _fail(where, "不能为空")
    return text


def _expect_bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        _fail(where, "必须是 true / false")
    return value


def _expect_int(value: object, where: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(where, "必须是整数")
    if value < minimum:
        _fail(where, f"不能小于 {minimum}")
    return value


def _expect_number(value: object, where: str, *, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(where, "必须是数字")
    if float(value) < minimum:
        _fail(where, f"不能小于 {minimum}")
    return float(value)


def _check_keys(value: dict, allowed: set[str], where: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        _fail(where, "未知字段 " + ", ".join(unknown))


def _check_name(value: object, where: str) -> str:
    name = _expect_str(value, where)
    if not _NAME_RE.fullmatch(name):
        _fail(where, "只能用小写字母、数字和短横线")
    return name


def _check_url(value: object, where: str, allowed_hosts: tuple[str, ...]) -> tuple[str, str]:
    text = _expect_str(value, where)
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        _fail(where, f"URL 无法解析：{exc}")
    if parts.scheme != "https":
        _fail(where, "必须是 https URL")
    if not parts.hostname:
        _fail(where, "缺少域名")
    if parts.username or parts.password:
        _fail(where, "不允许带用户名或密码")
    host = parts.hostname.lower()
    if host not in allowed_hosts:
        _fail(where, f"域名 {host!r} 不在 allowed_hosts 内")
    try:
        port = parts.port
    except ValueError as exc:
        _fail(where, f"端口不合法：{exc}")
    if port is not None and port != 443:
        _fail(where, "只允许 443 端口")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        _fail(where, "不允许使用 IP 字面量")
    return text, host


def _check_extra_hosts(value: object, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    items = _expect_list(value, where)
    out: list[str] = []
    for index, item in enumerate(items):
        host = _expect_str(item, f"{where}[{index}]").lower()
        if host != str(item).strip():
            _fail(f"{where}[{index}]", "必须小写")
        if "://" in host or "/" in host or ":" in host or "*" in host or ".." in host:
            _fail(f"{where}[{index}]", "只能是裸域名（无协议、端口、路径或通配符）")
        if not _HOST_RE.fullmatch(host):
            _fail(f"{where}[{index}]", "域名格式不合法")
        if host in out:
            _fail(f"{where}[{index}]", "域名重复")
        out.append(host)
    return tuple(out)


def _allowed_hosts(task: dict, extra_hosts: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(tuple(task.get("allowed_hosts") or ()) + extra_hosts))


def _check_pattern(value: object, where: str, *, require_group: bool = False) -> str:
    pattern = _expect_str(value, where)
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        _fail(where, f"正则无法编译：{exc}")
    if require_group and compiled.groups < 1:
        _fail(where, "必须至少包含一个捕获组（第 1 组为结果）")
    return pattern


def load_catalog(path: str | Path | None = None) -> dict[str, Any]:
    """读取 JSON 清单并做顶层结构校验；具体任务的校验在 apply_catalog()。"""
    target = Path(path) if path is not None else DEFAULT_CATALOG_PATH
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise CatalogError(f"读取监控清单失败 {target}：{exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CatalogError(f"监控清单 JSON 解析失败 {target}：{exc}") from exc
    _validate_top(data)
    return data


def _validate_top(catalog: object) -> None:
    data = _expect_dict(catalog, "监控清单")
    _check_keys(data, {"version", "tasks"}, "监控清单")
    version = data.get("version")
    if isinstance(version, bool) or version != 1:
        _fail("监控清单.version", "只允许 1")
    tasks = _expect_dict(data.get("tasks"), "监控清单.tasks")
    unknown = sorted(set(tasks) - set(TASK_IDS))
    if unknown:
        _fail("监控清单.tasks", "未知任务 " + ", ".join(unknown))
    missing = [task_id for task_id in TASK_IDS if task_id not in tasks]
    if missing:
        _fail("监控清单.tasks", "缺少任务 " + ", ".join(missing))


def _task_map(sources: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for source in sources.values():
        for task in source.get("tasks") or ():
            out[str(task["id"])] = task
    return out


def apply_catalog(sources: dict, catalog: dict) -> dict:
    """把清单应用到静态任务定义上，返回新的 sources（不修改传入对象）。"""
    _validate_top(catalog)
    out = copy.deepcopy(sources)
    tasks = _task_map(out)
    entries = catalog["tasks"]
    _apply_docs(tasks["docs.pages"], entries["docs.pages"])
    _apply_app(tasks["app.versions"], entries["app.versions"])
    _apply_desktop(tasks["harness.desktop"], entries["harness.desktop"])
    return out


def _apply_docs(task: dict, data: object) -> None:
    where = "监控清单.tasks.docs.pages"
    entry = _expect_dict(data, where)
    _check_keys(entry, {"extra_pages", "exclude_pages", "extra_hosts"}, where)
    extra_raw = _expect_list(entry.get("extra_pages"), where + ".extra_pages")
    exclude_raw = _expect_list(entry.get("exclude_pages"), where + ".exclude_pages")
    extra_hosts = _check_extra_hosts(entry.get("extra_hosts"), where + ".extra_hosts")
    allowed = _allowed_hosts(task, extra_hosts)

    all_extra_urls: list[str] = []
    active_extra_urls: list[str] = []
    for index, item in enumerate(extra_raw):
        item_where = f"{where}.extra_pages[{index}]"
        page = _expect_dict(item, item_where)
        _check_keys(page, {"url", "label", "enabled"}, item_where)
        url, _host = _check_url(page.get("url"), item_where + ".url", allowed)
        key = normalize_page_url(url)
        if not key:
            _fail(item_where + ".url", "不能是 sitemap 或 .xml 地址")
        if key in all_extra_urls:
            _fail(item_where + ".url", "页面 URL 重复")
        all_extra_urls.append(key)
        if "label" in page:
            _expect_str(page["label"], item_where + ".label")
        enabled = _expect_bool(page.get("enabled", True), item_where + ".enabled")
        if enabled:
            active_extra_urls.append(key)

    exclude_urls: list[str] = []
    for index, item in enumerate(exclude_raw):
        item_where = f"{where}.exclude_pages[{index}]"
        url, _host = _check_url(item, item_where, allowed)
        key = normalize_page_url(url)
        if not key:
            _fail(item_where, "不能是 sitemap 或 .xml 地址")
        if key in exclude_urls:
            _fail(item_where, "页面 URL 重复")
        exclude_urls.append(key)

    conflict = sorted(set(active_extra_urls) & set(exclude_urls))
    if conflict:
        _fail(where, "同一页面不能同时出现在 extra_pages 和 exclude_pages：" + ", ".join(conflict))

    task["allowed_hosts"] = allowed
    task["extra_pages"] = tuple(active_extra_urls)
    task["exclude_pages"] = tuple(exclude_urls)
    task["catalog_managed"] = True


def _apply_app(task: dict, data: object) -> None:
    where = "监控清单.tasks.app.versions"
    entry = _expect_dict(data, where)
    _check_keys(entry, {"channels", "extra_hosts"}, where)
    channels_raw = _expect_list(entry.get("channels"), where + ".channels")
    extra_hosts = _check_extra_hosts(entry.get("extra_hosts"), where + ".extra_hosts")
    allowed = _allowed_hosts(task, extra_hosts)

    channels: list[dict] = []
    seen: set[str] = set()
    gives_version_count = 0
    for index, item in enumerate(channels_raw):
        item_where = f"{where}.channels[{index}]"
        channel = _expect_dict(item, item_where)
        _check_keys(
            channel,
            {"platform", "channel", "label", "url", "method", "gives_version",
             "version_pattern", "date_pattern", "enabled", "retries", "backoff"},
            item_where,
        )
        platform = _expect_str(channel.get("platform"), item_where + ".platform").lower()
        if platform not in APP_PLATFORMS:
            _fail(item_where + ".platform", "只允许 ios / android")
        name = _check_name(channel.get("channel"), item_where + ".channel")
        key = platform + "/" + name
        if key in seen:
            _fail(item_where, "渠道重复：" + key)
        seen.add(key)
        url, _host = _check_url(channel.get("url"), item_where + ".url", allowed)
        method = _expect_str(channel.get("method", "GET"), item_where + ".method").upper()
        if method not in HTTP_METHODS:
            _fail(item_where + ".method", "只允许 GET / HEAD")
        gives_version = _expect_bool(channel.get("gives_version"), item_where + ".gives_version")
        if method == "HEAD" and gives_version:
            _fail(item_where, "HEAD 渠道不能出独立版本事件（gives_version 必须为 false）")
        version_pattern = ""
        if "version_pattern" in channel:
            version_pattern = _check_pattern(
                channel["version_pattern"], item_where + ".version_pattern",
                require_group=True)
        elif gives_version:
            _fail(item_where + ".version_pattern", "gives_version=true 时必须填写")
        date_pattern = ""
        if "date_pattern" in channel:
            date_pattern = _check_pattern(channel["date_pattern"], item_where + ".date_pattern",
                                          require_group=True)
        enabled = _expect_bool(channel.get("enabled", True), item_where + ".enabled")
        built: dict[str, Any] = {
            "platform": platform,
            "channel": name,
            "url": url,
            "method": method,
            "gives_version": gives_version,
        }
        if version_pattern:
            built["version_pattern"] = version_pattern
        if "label" in channel:
            built["label"] = _expect_str(channel["label"], item_where + ".label")
        if "retries" in channel:
            built["retries"] = _expect_int(channel["retries"], item_where + ".retries")
        if "backoff" in channel:
            built["backoff"] = _expect_number(channel["backoff"], item_where + ".backoff")
        # 商店发布日期（D31）：清单里给了正则就用它，没给才走 compare 的内置分支。
        # 新增一个商店不必再改 Python。
        if date_pattern:
            built["date_pattern"] = date_pattern
        if enabled:
            channels.append(built)
            if gives_version:
                gives_version_count += 1
    if not channels or gives_version_count == 0:
        _fail(where + ".channels", "至少需要一个启用且 gives_version=true 的渠道")
    task["allowed_hosts"] = allowed
    task["channels"] = tuple(channels)
    task["catalog_managed"] = True


def _apply_desktop(task: dict, data: object) -> None:
    where = "监控清单.tasks.harness.desktop"
    entry = _expect_dict(data, where)
    _check_keys(entry, {"feeds", "extra_hosts"}, where)
    feeds_raw = _expect_list(entry.get("feeds"), where + ".feeds")
    extra_hosts = _check_extra_hosts(entry.get("extra_hosts"), where + ".extra_hosts")
    allowed = _allowed_hosts(task, extra_hosts)

    feeds: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(feeds_raw):
        item_where = f"{where}.feeds[{index}]"
        feed = _expect_dict(item, item_where)
        _check_keys(feed, {"platform", "channel", "url", "enabled"}, item_where)
        platform = _expect_str(feed.get("platform"), item_where + ".platform")
        if platform not in DESKTOP_PLATFORMS:
            _fail(item_where + ".platform", "只允许 win-x64 / mac-arm64")
        channel = _check_name(feed.get("channel"), item_where + ".channel")
        key = platform + "/" + channel
        if key in seen:
            _fail(item_where, "feed 重复：" + key)
        seen.add(key)
        url, _host = _check_url(feed.get("url"), item_where + ".url", allowed)
        enabled = _expect_bool(feed.get("enabled", True), item_where + ".enabled")
        if enabled:
            feeds.append((platform, channel, url))
    if not feeds:
        _fail(where + ".feeds", "至少需要一个启用的 feed")
    task["allowed_hosts"] = allowed
    task["feeds"] = tuple(feeds)
    task["catalog_managed"] = True
