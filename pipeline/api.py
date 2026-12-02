"""需要密钥的 API 请求：全项目第二条、也是最后一条网络出口。

为什么不走 fetch.py：fetch 的契约是「不发任何凭据」，而模型目录 / 指纹 / 余额
必须带 Authorization。把凭据塞进 fetch 会让「唯一安全抓取层」这条边界失效。

边界（和 fetch 一样严）：
- 只允许 config.API_HOST，只走 https / 443；
- DNS 只接受公网 IP，连接钉在已校验的 IP 上（复用 fetch 的校验与钉扎实现）；
- **密钥只进请求头，不进异常、不进日志、不进状态页**；
- 没配密钥抛 ApiMissingKey，调用方按「跳过」处理（D28），不算失败。
"""

from __future__ import annotations

import http.client
import json
import os
import ssl
import urllib.parse

from . import config
from .fetch import (
    FetchError, _PinnedHTTPSConnection, _SSL_CONTEXT, _resolve_public, sanitize_text,
)

TIMEOUT = config.API_TIMEOUT


class ApiMissingKey(Exception):
    """环境里没有 API key。这是「跳过」，不是「坏了」（D28）。"""


class ApiError(Exception):
    """接口调用失败。message 里不含密钥。"""

    def __init__(self, path: str, reason: str, status: int = 0) -> None:
        self.path = sanitize_text(path, 200)
        self.reason = sanitize_text(reason)
        self.status = status
        super().__init__(f"api: {self.path} — {self.reason}")


def api_key(key_env: str | None = None) -> str:
    return (os.environ.get(key_env or config.API_KEY_ENV) or "").strip()


def request(
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    key_env: str | None = None,
    timeout: float | None = None,
) -> dict:
    """调一次官方 API，返回解析后的 JSON 对象。"""
    key = api_key(key_env)
    if not key:
        raise ApiMissingKey(f"环境变量 {key_env or config.API_KEY_ENV} 未配置")

    host = config.API_HOST
    ips = _resolve_public(host)
    url = f"https://{host}{path}"
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": config.USER_AGENT,
        "Connection": "close",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"

    last_error: Exception | None = None
    response: http.client.HTTPResponse | None = None
    for ip in ips:
        conn = _PinnedHTTPSConnection(host, ip, timeout or TIMEOUT, _SSL_CONTEXT)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            break
        except (OSError, http.client.HTTPException, UnicodeError) as exc:
            last_error = exc
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    if response is None:
        raise ApiError(path, f"连接失败：{type(last_error).__name__}")
    try:
        raw = response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise ApiError(path, f"读取响应失败：{type(exc).__name__}") from exc
    if response.status != 200:
        raise ApiError(path, f"HTTP {response.status} {response.reason or ''}".strip(),
                       status=response.status)
    if not raw:
        raise ApiError(path, "响应正文为空")
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise ApiError(path, f"JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ApiError(path, "响应顶层不是对象")
    return data
