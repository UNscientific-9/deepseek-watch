"""两条网络出口的替换：录制时原样转发并落录像，回放时只回答录像。

为什么只换这两个函数：pipeline 只有两条出网路径——fetch._request（无凭据，所有页面
/ 资源 / GitHub / npm）与 api.request（带 Authorization，只走官方 API）。换掉它们，
比对层与抽取层的每一行都照原样跑，回放才谈得上「同一份输入」。

回放不联网：录像里没有的请求按「内容不可用」失败（不可重试），并记一笔 miss。
两版发出的请求不一样，本身就是结论，不能靠再抓一次把它抹平。
"""
from __future__ import annotations

import base64
import json
from typing import Any

from pipeline import api, fetch

from . import tape

CHANNEL_HTTP = "http"
CHANNEL_API = "api"
MISS_REASON = "回放录像里没有这一条请求（两版发出的请求不一致）"

_ERROR_CLASSES = {
    "error": fetch.FetchError,
    "unsafe_url": fetch.UnsafeURL,
    "http": fetch.HTTPStatusError,
    "too_large": fetch.TooLarge,
    "parse": fetch.ParseError,
    "content": fetch.ContentError,
    "budget": fetch.FetchBudgetExceeded,
}


def _redact(headers: dict[str, str]) -> dict[str, str]:
    return {str(k).lower(): ("<redacted>" if str(k).lower() in tape.SECRET_HEADERS else str(v))
            for k, v in headers.items()}


def _error_of(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, fetch.FetchError):
        return {"kind": exc.kind, "type": type(exc).__name__, "url": exc.url,
                "reason": exc.reason, "status": exc.status, "retry_after": exc.retry_after}
    return {"kind": "other", "type": type(exc).__name__, "message": str(exc)[:500]}


def _api_error_of(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, api.ApiError):
        return {"kind": "api", "type": "ApiError", "path": exc.path,
                "reason": exc.reason, "status": exc.status}
    return {"kind": "api_missing_key", "type": "ApiMissingKey", "message": str(exc)[:500]}


def _raise_recorded(error: dict[str, Any], url: str) -> None:
    kind = str(error.get("kind") or "")
    if kind in _ERROR_CLASSES:
        raise _ERROR_CLASSES[kind](str(error.get("url") or url),
                                   str(error.get("reason") or ""),
                                   int(error.get("status") or 0),
                                   float(error.get("retry_after") or 0.0))
    raise fetch.FetchError(url, "回放：录像里记的是 " + str(error.get("type")) + "：" +
                           str(error.get("message") or error.get("reason") or ""))


def _raise_api_recorded(error: dict[str, Any], path: str) -> None:
    if str(error.get("kind")) == "api_missing_key":
        raise api.ApiMissingKey(str(error.get("message") or ""))
    raise api.ApiError(str(error.get("path") or path), str(error.get("reason") or ""),
                       int(error.get("status") or 0))


class Recorder:
    """原样转发给真实出口，同时把每一次往返写进录像。行为零改动。"""

    def __init__(self, writer: tape.Writer, task_id: str = "") -> None:
        self.writer = writer
        self.task_id = task_id
        self.requests: list[dict[str, Any]] = []
        self.misses: list[dict[str, Any]] = []
        self._origin_http = fetch._request
        self._origin_api = api.request

    def unused_keys(self) -> list[str]:
        return []

    def __enter__(self) -> "Recorder":
        self._origin_http, self._origin_api = fetch._request, api.request
        fetch._request, api.request = self.http, self.api_request
        return self

    def __exit__(self, *_exc: object) -> None:
        fetch._request, api.request = self._origin_http, self._origin_api

    def http(self, url: str, *, method: str, allowed_hosts: tuple[str, ...], accept: str,
             referer: str, timeout: float, extra_headers: dict[str, str] | None = None,
             must_contain: tuple[str, ...] = (), allow_empty: bool = False) -> fetch.Response:
        conditional, other_names = tape.split_headers(extra_headers)
        base = {"seq": self.writer.count, "method": method, "url": url, "accept": accept,
                "referer": referer, "conditional": conditional, "other_names": other_names,
                "channel": CHANNEL_HTTP, "task": self.task_id}
        self.requests.append({"channel": CHANNEL_HTTP, "method": method, "url": url,
                              "accept": accept, "referer": referer,
                              "conditional": conditional, "other_names": other_names})
        try:
            response = self._origin_http(
                url, method=method, allowed_hosts=allowed_hosts, accept=accept,
                referer=referer, timeout=timeout, extra_headers=extra_headers,
                must_contain=must_contain, allow_empty=allow_empty)
        except fetch.FetchError as exc:
            self.writer.write(tape.Entry(**base, error=_error_of(exc)))
            raise
        self.writer.write(tape.Entry(
            **base, status=response.status, final_url=response.final_url,
            redirects=response.redirects, headers=_redact(response.headers),
            body_b64=base64.b64encode(response.body).decode("ascii")))
        return response

    def api_request(self, path: str, *, method: str = "GET", payload: dict | None = None,
                    key_env: str | None = None, timeout: float | None = None) -> dict:
        base = {"seq": self.writer.count, "method": method,
                "url": "api://" + path, "accept": "", "referer": "",
                "conditional": {}, "other_names": [], "channel": CHANNEL_API,
                "task": self.task_id, "api_payload": payload,
                "api_key_env": str(key_env or "")}
        self.requests.append({"channel": CHANNEL_API, "method": method, "url": "api://" + path,
                              "payload": payload, "key_env": key_env})
        try:
            result = self._origin_api(path, method=method, payload=payload,
                                      key_env=key_env, timeout=timeout)
        except (api.ApiError, api.ApiMissingKey) as exc:
            self.writer.write(tape.Entry(**base, error=_api_error_of(exc)))
            raise
        body = json.dumps(result, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.writer.write(tape.Entry(
            **base, status=200, final_url="api://" + path,
            body_b64=base64.b64encode(body).decode("ascii")))
        return result


class Replayer:
    """只回答录像：按请求键取那一条，取完记下来，取不到记 miss。"""

    def __init__(self, entries: list[tape.Entry]) -> None:
        self._groups = tape.group(entries)
        self._cursor: dict[str, int] = {key: 0 for key in self._groups}
        self.requests: list[dict[str, Any]] = []
        self.misses: list[dict[str, Any]] = []
        self._origin_http = fetch._request
        self._origin_api = api.request

    def __enter__(self) -> "Replayer":
        self._origin_http, self._origin_api = fetch._request, api.request
        fetch._request, api.request = self.http, self.api_request
        return self

    def __exit__(self, *_exc: object) -> None:
        fetch._request, api.request = self._origin_http, self._origin_api

    def _take_existing(self, key: str) -> tape.Entry | None:
        bucket = self._groups.get(key)
        if not bucket:
            return None
        index = self._cursor.get(key, 0)
        # 同一键的重试在录像里是多条；用完了就重复最后一条，让重试行为保持可复现。
        entry = bucket[index] if index < len(bucket) else bucket[-1]
        self._cursor[key] = index + 1
        return entry

    def _take(self, key: str, record: dict[str, Any]) -> tape.Entry | None:
        entry = self._take_existing(key)
        if entry is None:
            self.misses.append(record)
        return entry

    def http(self, url: str, *, method: str, allowed_hosts: tuple[str, ...], accept: str,
             referer: str, timeout: float, extra_headers: dict[str, str] | None = None,
             must_contain: tuple[str, ...] = (), allow_empty: bool = False) -> fetch.Response:
        conditional, other_names = tape.split_headers(extra_headers)
        key = tape.request_key(method=method, url=url, accept=accept, referer=referer,
                               conditional=conditional, other_names=other_names)
        record = {"channel": CHANNEL_HTTP, "method": method, "url": url, "accept": accept,
                  "referer": referer, "conditional": conditional, "other_names": other_names}
        self.requests.append(record)
        entry = self._take(key, record)
        if entry is None:
            raise fetch.ContentError(url, MISS_REASON)
        if entry.error:
            _raise_recorded(entry.error, url)
        return fetch.Response(url=url, final_url=entry.final_url or url, status=entry.status,
                              body=entry.body(), headers=dict(entry.headers),
                              redirects=entry.redirects)

    def api_request(self, path: str, *, method: str = "GET", payload: dict | None = None,
                    key_env: str | None = None, timeout: float | None = None) -> dict:
        key = tape.request_key(method=method, url="api://" + path, accept="", referer="",
                               conditional={}, other_names=[], payload=payload,
                               key_env=key_env)
        record = {"channel": CHANNEL_API, "method": method, "url": "api://" + path,
                  "payload": payload, "key_env": key_env}
        self.requests.append(record)
        entry = self._take_existing(key)
        if entry is None and (payload is not None or key_env):
            # 旧录像没有 api_payload / api_key_env 字段，只能按旧键回退匹配（R6-3/M-6）。
            # 同一旧键有多条记录时无法判断该配哪条请求体，宁可记 miss 也不静默错配（P3-2）。
            legacy_key = tape.request_key(method=method, url="api://" + path, accept="",
                                          referer="", conditional={}, other_names=[])
            if len(self._groups.get(legacy_key) or ()) == 1:
                entry = self._take_existing(legacy_key)
        if entry is None:
            self.misses.append(record)
            raise api.ApiError(path, MISS_REASON)
        if entry.error:
            _raise_api_recorded(entry.error, path)
        return json.loads(entry.body().decode("utf-8", "replace"))

    def unused_keys(self) -> list[str]:
        return [key for key, bucket in self._groups.items()
                if self._cursor.get(key, 0) < len(bucket)]


