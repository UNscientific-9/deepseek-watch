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
import time

from . import config
from .fetch import (
    _resolve_public,
    budget_remaining,
    pinned_request,
    release_connection,
    sanitize_text,
)

TIMEOUT = config.API_TIMEOUT

# API 响应都是小 JSON（余额 / 模型目录 / 指纹）。这里必须和 fetch 一样有上限：
# 没有上限时，一个异常巨大的 200 正文会在 json 解析前就把内存打满。
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_READ_CHUNK = 64 * 1024
_CLOCK_SLOP = max(0.0, time.get_clock_info("monotonic").resolution)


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


def _budget_window(path: str) -> tuple[float, float]:
    left = budget_remaining(path, slop=_CLOCK_SLOP)
    if left is None:
        return 0.0, 0.0
    return left, time.monotonic() + left


def _read_limited(response: http.client.HTTPResponse, path: str,
                  deadline: float) -> bytes:
    """按块读响应体；声明 / 实际大小超上限或总读取超时都算失败。

    socket timeout 只约束单次 recv：服务端可以每次都在超时前吐一点，把一次
    请求无限拖长。这里再设一个总截止时间，并用 64KB 分块避免一次分配整个正文。
    """
    declared_raw = response.getheader("Content-Length")
    if declared_raw:
        try:
            declared = int(declared_raw)
        except ValueError:
            declared = 0
        if declared > MAX_RESPONSE_BYTES:
            raise ApiError(path, f"响应超过 {MAX_RESPONSE_BYTES} 字节")
    chunks = bytearray()
    while True:
        if time.monotonic() >= deadline:
            _budget_window(path)
            raise ApiError(path, "读取响应超时")
        chunk = response.read(_READ_CHUNK)
        if not chunk:
            return bytes(chunks)
        chunks.extend(chunk)
        if len(chunks) > MAX_RESPONSE_BYTES:
            raise ApiError(path, f"响应超过 {MAX_RESPONSE_BYTES} 字节")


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

    _, deadline = _budget_window(path)
    host = config.API_HOST
    ips = _resolve_public(host)
    request_timeout = timeout or TIMEOUT
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": config.USER_AGENT,
        "Connection": "close",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"

    def attempt_timeout() -> float:
        left, _ = _budget_window(path)
        return min(request_timeout, left) if left else request_timeout

    response, last_error, conn = pinned_request(
        host, ips, method, path, body=body, headers=headers,
        timeout=attempt_timeout, deadline=deadline)
    if response is None:
        _budget_window(path)
        raise ApiError(path, f"连接失败：{type(last_error).__name__}")
    read_deadline = time.monotonic() + request_timeout
    deadline = min(deadline, read_deadline) if deadline else read_deadline
    try:
        raw = _read_limited(response, path, deadline)
    except (OSError, http.client.HTTPException) as exc:
        _budget_window(path)
        raise ApiError(path, f"读取响应失败：{type(exc).__name__}") from exc
    finally:
        # 请求带凭据，连接绝不能回池。
        release_connection(conn, response, reuse=False)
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
