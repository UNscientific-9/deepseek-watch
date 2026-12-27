"""QQ 统一 HTTP 发送接口（qqapi）客户端。

背景（2026-12-07）：
    服务器上的 qqbot 已提供 `POST /qqapi/send` 统一接口（Bearer token），
    支持群 / 私聊、普通文本、合并转发卡片（forward）、图片和文件。新流水线
    不再自己维护 OneBot WebSocket 握手与卡片分片，直接走这个接口；消息排版
    仍由 notify.render_qq / notify._build_cards 负责，qqapi 只负责投递。

环境变量：
    QQAPI_ENABLED        真值（1/true/yes/on）才启用本通道
    QQAPI_URL            完整 /send 地址或 /qqapi 前缀，默认
                         http://127.0.0.1:5140/qqapi/send
    QQAPI_TOKEN          Bearer token；为空时从 QQAPI_CONF 读取
    QQAPI_CONF           默认 /opt/qqbot-ops/qqapi.conf（JSON，含 token）
    QQ_NOTIFY_GROUPS     群号或「群号:最低级别」，沿用现有群配置
    QQ_NOTIFY_TIMEOUT    单次请求超时秒数，默认 8
    QQ_NOTIFY_TOTAL_BUDGET 一轮多群发送总预算秒数，默认 20
    QQ_NOTIFY_NICKNAME   合并转发卡片里的发送者名字，默认「DeepSeek 观测站」

错误分类与通知层约定一致，notify._deliver 依赖这些类型区分重试策略：
    QQApiConfigError   配置不合法（token / 地址 / 群号），重试没用；
    QQApiError         网络 / 超时 / 5xx / 限流，可重试；
    QQApiPartialError  多群只送到一部分，已送达的群不能再重发。

安全：token 只放在 Authorization 头里，不进入日志 / 异常文本；http 只允许
本机回环地址（默认 127.0.0.1），https 不做额外限制。只走 net.OPENER（禁止
重定向），避免把消息和凭据带到跳转目标。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import config, net

ENABLED_ENV = "QQAPI_ENABLED"
URL_ENV = "QQAPI_URL"
TOKEN_ENV = "QQAPI_TOKEN"
CONF_ENV = "QQAPI_CONF"
GROUPS_ENV = "QQ_NOTIFY_GROUPS"
TIMEOUT_ENV = "QQ_NOTIFY_TIMEOUT"
TOTAL_BUDGET_ENV = "QQ_NOTIFY_TOTAL_BUDGET"
NICKNAME_ENV = "QQ_NOTIFY_NICKNAME"

DEFAULT_URL = "http://127.0.0.1:5140/qqapi/send"
DEFAULT_CONF = "/opt/qqbot-ops/qqapi.conf"
DEFAULT_NICKNAME = "DeepSeek 观测站"
DEFAULT_GROUP_LEVEL = 1
DEFAULT_TIMEOUT = 8.0
DEFAULT_TOTAL_BUDGET = 20.0
MAX_TIMEOUT = 60.0
MAX_TOTAL_BUDGET = 600.0
MAX_RESPONSE_BYTES = 256 * 1024


class QQApiError(RuntimeError):
    """发送失败（网络 / 超时 / 5xx / 限流），可以重试；消息里不带 token。"""


class QQApiConfigError(QQApiError):
    """配置不合法（token / 地址 / 群号），重试没用，按配置错上报。"""


class QQApiPartialError(QQApiError):
    """多群只送到一部分：已送达的群不能再重发。"""

    def __init__(self, message: str, sent_groups: tuple[int, ...] = ()) -> None:
        super().__init__(message)
        self.sent_groups = tuple(sent_groups)


@dataclass(frozen=True)
class Settings:
    """一次 qqapi 调用需要的参数。"""

    url: str
    groups: tuple[tuple[int, int], ...]
    token: str = ""
    timeout: float = DEFAULT_TIMEOUT
    total_budget: float = DEFAULT_TOTAL_BUDGET
    nickname: str = DEFAULT_NICKNAME


def _env(env: Mapping[str, str], name: str) -> str:
    return str(env.get(name) or "").strip()


def _seconds(raw: str, default: float, high: float) -> float:
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return min(high, max(1.0, value))


def _read_conf_token(path: str) -> str:
    """从 qqapi.conf 读 token；文件不存在 / 坏 JSON 一律当没有，由调用方报配置缺。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("token") or "").strip()


def parse_groups(raw: str) -> tuple[tuple[tuple[int, int], ...], str]:
    """解析 QQ_NOTIFY_GROUPS：群号或「群号:最低级别」，坏配置直接报错。"""
    text = str(raw or "").strip()
    if not text:
        return (), f"{GROUPS_ENV} 为空：qqapi 不知道发给哪个群"
    groups: list[tuple[int, int]] = []
    seen: set[int] = set()
    for item in text.replace(";", ",").split(","):
        token = item.strip()
        if not token:
            continue
        group_text, sep, level_text = token.partition(":")
        try:
            group = int(group_text.strip())
        except ValueError:
            return (), f"{GROUPS_ENV} 里有非数字群号：{token}"
        if group <= 0:
            return (), f"{GROUPS_ENV} 里的群号必须是正整数：{token}"
        level = DEFAULT_GROUP_LEVEL
        if sep:
            try:
                level = int(level_text.strip())
            except ValueError:
                return (), f"{GROUPS_ENV} 里群 {group} 的级别不是整数：{token}"
            if not 0 <= level <= 3:
                return (), f"{GROUPS_ENV} 里群 {group} 的级别必须在 0~3 之间：{token}"
        if group in seen:
            continue
        seen.add(group)
        groups.append((group, level))
    if not groups:
        return (), f"{GROUPS_ENV} 里没有有效群号"
    return tuple(groups), ""


def normalize_url(url: str) -> str:
    """把 base /qqapi 或完整 /send 地址规范化成 /send；非法地址抛配置错。"""
    raw = str(url or "").strip()
    if not raw:
        raise QQApiConfigError(f"{URL_ENV} 为空")
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise QQApiConfigError(f"{URL_ENV} 含控制字符")
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise QQApiConfigError(f"{URL_ENV} 只支持 http:// 或 https://")
    if parts.username or parts.password:
        raise QQApiConfigError(f"{URL_ENV} 不允许包含账号密码")
    if not parts.hostname:
        raise QQApiConfigError(f"{URL_ENV} 缺少主机名")
    if parts.scheme == "http" and not net.is_loopback(parts.hostname):
        raise QQApiConfigError(
            f"{URL_ENV} 使用 http:// 时只允许本机地址（127.0.0.1 / ::1 / localhost）")
    path = parts.path.rstrip("/")
    if not path:
        path = "/qqapi/send"
    elif not path.endswith("/send"):
        path += "/send"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def display_url(url: str) -> str:
    """日志用地址：去掉 query / fragment / 凭据，token 不会漏出去。"""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        host = parts.hostname or "?"
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}{parts.path or '/'}"
    except ValueError:
        return "（无法解析的 QQAPI 地址）"


def read_settings(
    environ: Mapping[str, str] | None = None,
) -> tuple[Settings | None, str]:
    """读取 qqapi 配置；未启用返回 (None, "")，启用但配置不全返回 (None, 原因)。"""
    env = os.environ if environ is None else environ
    if not config.parse_env_flag(_env(env, ENABLED_ENV)):
        return None, ""
    try:
        url = normalize_url(_env(env, URL_ENV) or DEFAULT_URL)
    except QQApiConfigError as exc:
        return None, str(exc)
    token = _env(env, TOKEN_ENV)
    if not token:
        conf_path = _env(env, CONF_ENV) or DEFAULT_CONF
        token = _read_conf_token(conf_path)
        if not token:
            return None, (
                f"{TOKEN_ENV} 为空，且读不到 {conf_path} 里的 token"
            )
    groups, group_error = parse_groups(_env(env, GROUPS_ENV))
    if group_error:
        return None, group_error
    return Settings(
        url=url,
        token=token,
        groups=groups,
        timeout=_seconds(_env(env, TIMEOUT_ENV), DEFAULT_TIMEOUT, MAX_TIMEOUT),
        total_budget=_seconds(
            _env(env, TOTAL_BUDGET_ENV), DEFAULT_TOTAL_BUDGET, MAX_TOTAL_BUDGET),
        nickname=_env(env, NICKNAME_ENV) or DEFAULT_NICKNAME,
    ), ""


def _group_targets(groups: object) -> list[tuple[int, int]]:
    targets: list[tuple[int, int]] = []
    for item in groups or ():  # type: ignore[union-attr]
        if isinstance(item, (tuple, list)):
            if not item:
                continue
            group = int(item[0])
            level = int(item[1]) if len(item) > 1 else DEFAULT_GROUP_LEVEL
        else:
            group = int(item)
            level = DEFAULT_GROUP_LEVEL
        targets.append((group, level))
    return targets


def groups_for_level(settings: Settings, level: int) -> list[int]:
    """返回够这个级别收的群号。"""
    return [group for group, threshold in _group_targets(settings.groups)
            if threshold <= level]


def _select_targets(
    settings: Settings,
    *,
    level: int | None = None,
    groups: tuple[int, ...] | None = None,
) -> list[tuple[int, int]]:
    if groups is not None:
        wanted = {int(group) for group in groups}
        return [(group, threshold) for group, threshold in _group_targets(settings.groups)
                if group in wanted]
    return [(group, threshold) for group, threshold in _group_targets(settings.groups)
            if level is None or threshold <= level]


def _error_from_response(status: int, data: object) -> QQApiError:
    """把 qqapi 的 HTTP 状态 / JSON 错误转成可分类异常。"""
    payload = data if isinstance(data, dict) else {}
    code = str(payload.get("code") or "").strip()
    detail = str(payload.get("error") or "").strip()
    text = f"qqapi HTTP {status}" + (f" {code}: {detail}" if code or detail else "")
    if status in (400, 401, 403) or code in ("BAD_REQUEST", "UNAUTHORIZED"):
        return QQApiConfigError(text)
    return QQApiError(text)


def _post_json(settings: Settings, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        settings.url,
        data=body,
        method="POST",
        headers=net.json_headers(Authorization=f"Bearer {settings.token}"),
    )
    status = 0
    raw = b""
    try:
        with net.OPENER.open(request, timeout=max(1.0, float(timeout))) as response:
            status = int(getattr(response, "status", 0) or 0)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
        except OSError:
            raw = b""
        exc.close()
    except (urllib.error.URLError, OSError) as exc:
        raise QQApiError(f"qqapi 连接失败：{type(exc).__name__}") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise QQApiError(f"qqapi 响应超过 {MAX_RESPONSE_BYTES} 字节上限")
    data: object = None
    if raw:
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            data = None
    if not 200 <= status < 300:
        raise _error_from_response(status, data)
    if not isinstance(data, dict):
        raise QQApiError("qqapi 返回不是 JSON 对象")
    if data.get("ok") is not True:
        raise _error_from_response(status, data)
    return data


def _broadcast(
    settings: Settings,
    targets: list[tuple[int, int]],
    send_one: Callable[[int, float], Any],
    *,
    label: str,
) -> list[Any]:
    """按目标群逐个发送；全部失败 / 部分成功 / 配置错按通知层统一口径分类。"""
    if not targets:
        return []
    deadline = time.monotonic() + max(1.0, settings.total_budget)
    results: list[Any] = []
    sent_groups: list[int] = []
    failures: list[str] = []
    config_error: QQApiConfigError | None = None
    for group_id, _threshold in targets:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failures.append(f"群 {group_id}：整轮时间预算 {settings.total_budget:g} 秒用尽")
            break
        try:
            results.append(send_one(group_id, min(settings.timeout, remaining)))
            sent_groups.append(group_id)
        except QQApiConfigError as exc:
            config_error = exc
            failures.append(str(exc))
            break
        except QQApiError as exc:
            failures.append(str(exc))
    if not failures:
        return results
    if config_error is not None and not results:
        raise config_error
    if results:
        raise QQApiPartialError(
            f"{label}只送达 {len(results)}/{len(targets)} 个群"
            "（不再重试，避免已送达的群重复刷屏）：" + "；".join(failures),
            sent_groups=tuple(sent_groups),
        )
    raise QQApiError(f"{label}全部失败：" + "；".join(failures))


def send_text(
    settings: Settings,
    text: str,
    level: int | None = None,
    groups: tuple[int, ...] | None = None,
) -> list[Any]:
    """发普通文本；level 筛选群，groups 指定补发群。"""
    body = str(text or "")
    if not body.strip():
        raise QQApiError("QQ 播报内容为空，不发送")
    if not settings.groups:
        raise QQApiConfigError(f"{GROUPS_ENV} 里没有群号，qqapi 不知道发给谁")
    targets = _select_targets(settings, level=level, groups=groups)
    if not targets:
        return []
    return _broadcast(
        settings, targets,
        lambda group_id, timeout: _post_json(
            settings, {"to": f"group:{group_id}", "text": body}, timeout),
        label="QQ 群播报",
    )


def send_forward(
    settings: Settings,
    nodes: list[str],
    level: int | None = None,
    groups: tuple[int, ...] | None = None,
) -> list[Any]:
    """发合并转发卡片（qqapi 的 forward）。

    nodes 的排版由调用方（notify._build_cards）完成，包含卡头与每条事件；
    qqapi 只把这些 node 包成 NapCat 的合并转发消息，不重新解释内容。
    """
    texts = [str(node).strip() for node in nodes if str(node or "").strip()]
    if not texts:
        raise QQApiError("QQ 合并卡片内容为空，不发送")
    if not settings.groups:
        raise QQApiConfigError(f"{GROUPS_ENV} 里没有群号，qqapi 不知道发给谁")
    targets = _select_targets(settings, level=level, groups=groups)
    if not targets:
        return []
    payload = {
        "forward": {
            "nodes": texts,
            "sender": settings.nickname,
        },
    }
    return _broadcast(
        settings, targets,
        lambda group_id, timeout: _post_json(
            settings, {"to": f"group:{group_id}", **payload}, timeout),
        label="QQ 合并卡片",
    )


class LevelAwareSender:
    """绑定事件级别的 qqapi 发送器；有 targets 时 notify 可按群记录送达。"""

    def __init__(self, settings: Settings, level: int | None) -> None:
        self.settings = settings
        self.level = level
        self.targets: tuple[int, ...] | None = (
            None if level is None else tuple(groups_for_level(settings, level))
        )

    def __call__(self, text: str, groups: tuple[int, ...] | None = None) -> Any:
        return send_text(self.settings, text, level=self.level, groups=groups)

    def send_card(self, nodes: list[str],
                  groups: tuple[int, ...] | None = None) -> Any:
        return send_forward(self.settings, nodes, level=self.level, groups=groups)
