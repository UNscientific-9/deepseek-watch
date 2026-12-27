"""录像：一轮真实抓取的请求与响应，原样落盘，供两版代码复现同一份输入。

为什么按「请求键」而不是按调用顺序回放：顺序回放会把「新版少发了一次条件请求」
掩盖成「后面所有响应整体错位」，看上去像一堆互不相关的失败；按请求键匹配则直接
暴露成「录像里没有这一条请求」，差异指向真正的原因。

键里带 Accept / Referer / 条件请求头：它们决定服务端返回什么，变了就是行为变了。
其他请求头只记名字不记值——API 那条出口带 Authorization，值绝不能进录像。
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

TAPE_VERSION = 1

# 决定响应内容的条件请求头：参与请求键，必须逐字比对。
CONDITIONAL_HEADERS = ("if-none-match", "if-modified-since")

# 这些请求头/响应头的值可能是凭据，只留名字。
SECRET_HEADERS = frozenset({"authorization", "cookie", "set-cookie", "proxy-authorization",
                            "x-api-key", "api-key"})


def normalize_headers(headers: dict[str, str] | None) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (headers or {}).items()}


def split_headers(headers: dict[str, str] | None) -> tuple[dict[str, str], list[str]]:
    """拆成「条件请求头」与「其余请求头的名字」；其余的值一律不落盘。"""
    normalized = normalize_headers(headers)
    conditional = {k: v for k, v in normalized.items() if k in CONDITIONAL_HEADERS}
    others = sorted(k for k in normalized if k not in CONDITIONAL_HEADERS)
    return conditional, others


def request_key(*, method: str, url: str, accept: str, referer: str,
                conditional: dict[str, str], other_names: list[str],
                payload: Any = None, key_env: str | None = None) -> str:
    parts = [method.upper(), url, accept, referer]
    parts.extend(name + "=" + conditional[name] for name in sorted(conditional))
    parts.append(",".join(sorted(other_names)))
    if payload is not None:
        parts.append("payload=" + json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                             separators=(",", ":"), default=str))
    if key_env:
        parts.append("key_env=" + str(key_env))
    return "|".join(parts)


@dataclass
class Entry:
    """一次往返：请求键 + 服务端返回（正文、响应头或一个异常）。"""

    seq: int
    method: str
    url: str
    accept: str
    referer: str
    conditional: dict[str, str]
    other_names: list[str]
    # 两条网络出口分开记：http 走 fetch._request，api 走 api.request（带密钥那条）。
    channel: str = "http"
    # 哪一条任务发的这一枪：一份录像装 12 个任务，回放时按任务切片，互不干扰。
    task: str = ""
    status: int = 0
    final_url: str = ""
    redirects: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body_b64: str = ""
    error: dict[str, Any] | None = None
    # API 通道的请求体与 key_env 参与请求键：同路径不同请求不能串响应。
    api_payload: Any = None
    api_key_env: str = ""

    def key(self) -> str:
        return request_key(method=self.method, url=self.url, accept=self.accept,
                           referer=self.referer, conditional=self.conditional,
                           other_names=self.other_names, payload=self.api_payload,
                           key_env=self.api_key_env or None)

    def body(self) -> bytes:
        return base64.b64decode(self.body_b64.encode("ascii")) if self.body_b64 else b""

    def to_json(self) -> dict[str, Any]:
        return {
            "seq": self.seq, "method": self.method, "url": self.url,
            "accept": self.accept, "referer": self.referer,
            "conditional": self.conditional, "other_names": self.other_names,
            "channel": self.channel, "task": self.task,
            "status": self.status, "final_url": self.final_url,
            "redirects": self.redirects, "headers": self.headers,
            "body_b64": self.body_b64, "error": self.error,
            "api_payload": self.api_payload, "api_key_env": self.api_key_env,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "Entry":
        return cls(
            seq=int(raw["seq"]), method=str(raw["method"]), url=str(raw["url"]),
            accept=str(raw.get("accept", "")), referer=str(raw.get("referer", "")),
            conditional=dict(raw.get("conditional") or {}),
            other_names=list(raw.get("other_names") or []),
            channel=str(raw.get("channel") or "http"), task=str(raw.get("task") or ""),
            status=int(raw.get("status") or 0), final_url=str(raw.get("final_url", "")),
            redirects=int(raw.get("redirects") or 0),
            headers=dict(raw.get("headers") or {}),
            body_b64=str(raw.get("body_b64") or ""),
            error=dict(raw["error"]) if raw.get("error") else None,
            api_payload=raw.get("api_payload"),
            api_key_env=str(raw.get("api_key_env") or ""),
        )


class Writer:
    """流式写录像：一行一条，边抓边落，不必把整轮响应留在内存里。"""

    def __init__(self, path: Path, *, meta: dict[str, Any] | None = None) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("w", encoding="utf-8", newline="\n")
        header = {"tape_version": TAPE_VERSION, "kind": "header", "meta": meta or {}}
        self._handle.write(json.dumps(header, ensure_ascii=False) + "\n")
        self.count = 0

    def write(self, entry: Entry) -> None:
        self._handle.write(json.dumps(entry.to_json(), ensure_ascii=False) + "\n")
        self.count += 1

    def close(self) -> None:
        self._handle.close()

    def __enter__(self) -> "Writer":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def read(path: Path) -> tuple[dict[str, Any], list[Entry]]:
    meta: dict[str, Any] = {}
    entries: list[Entry] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            raw = json.loads(line)
            if raw.get("kind") == "header":
                meta = dict(raw.get("meta") or {})
                continue
            entries.append(Entry.from_json(raw))
    return meta, entries


def group(entries: list[Entry]) -> dict[str, list[Entry]]:
    """按请求键分组，组内保持抓取顺序：同一 URL 的多轮重试要按原顺序回放。"""
    out: dict[str, list[Entry]] = {}
    for entry in entries:
        out.setdefault(entry.key(), []).append(entry)
    return out


def iter_paths(entries: list[Entry]) -> Iterator[str]:
    for entry in entries:
        yield entry.url
