"""urllib 的共享小工具：禁止重定向的 opener + 对外发 JSON 的固定请求头。

判读网关 / 站点 ingest / QQ webhook 都要把凭据只发给配置好的地址；
3xx 一律不跟随，避免把 x-api-key / Bearer token / 消息内容带到跳转目标。
"""

from __future__ import annotations

import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """3xx 不跟随，直接交给调用方按失败处理。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), NoRedirect())


def is_loopback(host: str) -> bool:
    """URL 里常见的本机回环主机名。"""
    return host.lower() in ("localhost", "127.0.0.1", "::1")


def host_in_allowlist(host: str, allowed_hosts) -> bool:
    """host 等于白名单项或是它的子域（按标签边界，防 evil-deepseek.com）。

    只做匹配：host 与白名单项的大小写 / 末尾点归一化由调用方负责。
    """
    return any(host == allowed or host.endswith("." + allowed)
               for allowed in allowed_hosts)


def normalize_hosts(allowed_hosts) -> frozenset[str]:
    """白名单归一化成小写、去末尾点的 host 集合；空 / None 返回空集合。"""
    if isinstance(allowed_hosts, str):
        allowed_hosts = (allowed_hosts,)
    return frozenset(
        str(host).strip().lower().rstrip(".")
        for host in (allowed_hosts or ())
        if str(host).strip())


def host_matches(host: str, allowed_hosts) -> bool:
    """host 是否等于白名单项或它的子域（两边都先归一化，再按标签边界匹配）。"""
    normalized = str(host or "").strip().lower().rstrip(".")
    if not normalized:
        return False
    return host_in_allowlist(normalized, normalize_hosts(allowed_hosts))


# 对外 POST JSON 的固定请求头：站点 ingest / QQ 接口 / webhook 共用一份，
# UA 版本号与 Accept 只在这里改一次。Authorization 这类逐请求变化的值走 extra。
JSON_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "Accept": "application/json",
    "User-Agent": "deepseek-watch-pipeline/2.0",
}


def json_headers(**extra: str) -> dict[str, str]:
    """固定 JSON 请求头 + 调用方补充的头（同名覆盖，不动模块级常量）。"""
    headers = dict(JSON_HEADERS)
    headers.update(extra)
    return headers
