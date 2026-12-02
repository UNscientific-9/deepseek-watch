"""唯一的站点写入口：POST /internal/ingest（口径 D30 / 交接文档 §8.6）。

**别的模块不许自己向站点发请求。** 所有事件上站都走 `publish_event()`，
这样「已上站」状态、重试、告警和日志才有唯一出处。

硬规则：
    - `judged_at` 为空的事件绝不上站（D5）：AI 还没写解读，就不许把规则原文推给用户；
    - 对外文案一律取 AI 终审结果（summary_points / analysis.sections / impact / advice），
      不再使用事件行里的初始 title / summary，避免「规则直出」重新混上站（D1 / D5）；
    - 只有服务端明确接收（HTTP 2xx + `ok: true` + 接收条数 > 0）才写 `published=1`；
    - 5xx / 网络错误最多重试 2 次；4xx 与服务端拒收不重试（重试同一份内容不会变好）；
    - 任何失败都记「哪条事件、什么错、试了几次」；日志与异常里绝不含 INGEST_TOKEN。

环境变量：
    INGEST_URL            站点 ingest 地址，默认 https://deepseek-watch.pages.dev/internal/ingest
    INGEST_TOKEN          Bearer token；没配时视为配置缺失，拒绝发送（不发裸请求）
    INGEST_ALLOWED_HOST   额外允许的 ingest 域名（逗号分隔），用于灰度 / 自定义域名

字段契约以 `watchcloud/src/ingest.js` 的 `normalizeEventDetailed()` 为准：
    id / slug / source / kind / level / level_label / title / summary / impact / action /
    signal_count / changed_ts / detected_ts / page_url / archive_url / evidence /
    changes_detail / payload / search_text
其中 ingest.js 不读取 `created_at`；事件时间由 `created_at` 转成 epoch 的 `changed_ts`。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable

from . import config, levels, store

logger = logging.getLogger(__name__)

DEFAULT_INGEST_URL = "https://deepseek-watch.pages.dev/internal/ingest"
DEFAULT_INGEST_HOST = "deepseek-watch.pages.dev"
INGEST_URL_ENV = "INGEST_URL"
INGEST_TOKEN_ENV = "INGEST_TOKEN"
INGEST_ALLOWED_HOST_ENV = "INGEST_ALLOWED_HOST"

REQUEST_TIMEOUT = 30.0
# 首次尝试 + 最多 2 次重试。
MAX_ATTEMPTS = 3
# 第 1 / 2 次失败后的等待秒数；测试可整体替换成 (0, 0)。
RETRY_DELAYS = (2.0, 5.0)
MAX_RESPONSE_BYTES = 1_000_000

# 与 watchcloud/src/ingest.js 的归一化上限对齐，避免服务端静默截断。
MAX_EVIDENCE = 20
MAX_EVIDENCE_CHARS = 1000
# ingest.js 的 MAX_CHANGE_GROUPS=100：单事件主行 1 + DELETE 1 + 每组 INSERT 1。
# 服务端已能拆批处理超长事件组，但这里仍比 100 更严一点：发布端主动少带几组，
# 比让一次请求扛 100 条明细更稳，也不会碰到单事件 payload 的体积上限。
MAX_CHANGE_GROUPS = 48
MAX_CHANGE_BULLETS = 8
MAX_CHANGE_BULLET_CHARS = 500
MAX_CHANGE_NOTE_CHARS = 1000
MAX_PAYLOAD_CHARS = 60_000
MAX_SEARCH_CHARS = 20_000
# 与 watchcloud/src/ingest.js 的 MAX_MODELS_IN_SNAPSHOT 对齐。
MAX_MODELS_SNAPSHOT = 50
MIN_CHANGED_TS = 946_684_800  # 2000-01-01，ingest.js 的下限

# 事件 kind：流水线内部用任务的 compare 名（page / asset / app …），站点认的是历史标签
# （watchcloud/src/render-event.js 的 KIND_LABELS：page_text / assets / app_release …）。
# 在出口统一映射一次，否则新链路所有事件在站上都会显示成「其它变化」，
# 且 DSH 下载区块 / App 双平台区块不会渲染（D31/D32）。
SITE_KINDS = {
    "page": "page_text",
    "asset": "assets",
    "release": "dsh_release",
    "npm": "dsh_release",
    "commits": "dsh_commit",
    "desktop": "dsh_release",
    "app": "app_release",
    "catalog": "catalog",
    "fingerprint": "fingerprint",
    "balance": "fingerprint",
    "model_versions": "model_version",
}


def site_kind(kind: str) -> str:
    """把任务的 compare 名映射成站点认的 kind；未知值原样返回（不猜）。"""
    return SITE_KINDS.get(kind, kind)

Post = Callable[[str, dict[str, str], bytes], tuple[int, str]]


class PublishPayloadError(ValueError):
    """事件内容不满足站点 ingest 契约；这种错误重试也不会成功。"""


# ---------------------------------------------------------------- 组包


def build_payload(event: dict[str, Any], analysis: dict[str, Any]) -> dict[str, Any]:
    """把库里的事件 + AI 终审结果转成 ingest.js 认识的 snake_case 事件。

    只使用 `normalizeEventDetailed()` 真正读取的顶层字段；不在顶层造新字段名。
    `created_at` 是事件行里的 ISO 时间，这里转成 ingest 需要的 epoch `changed_ts`。
    """
    if not isinstance(event, dict):
        raise PublishPayloadError("event 必须是字典")
    if not isinstance(analysis, dict):
        raise PublishPayloadError("analysis 必须是字典")

    event_id = _text(event.get("id")).strip()
    if not event_id:
        raise PublishPayloadError("事件缺少 id")
    if len(event_id) > 220:
        raise PublishPayloadError("事件 id 超过服务端 220 字符上限")

    source = _text(event.get("source")).strip()
    if source not in config.SOURCE_ORDER:
        raise PublishPayloadError(f"未知来源 {source!r}，只允许 {config.SOURCE_ORDER}")
    kind = site_kind(_text(event.get("kind")).strip() or "page")
    if len(kind) > 60:
        logger.warning("事件 %s 的 kind 超过服务端 60 字符上限，已截断", event_id)
        kind = kind[:60]

    level = _final_level(event, analysis)
    # D1 / D5：对外文案只取 AI 终审结果，不取事件行里可能仍是规则直出的 title / summary。
    points = _summary_points(analysis)
    tldr_points = [_clip(point, 300) for point in points]
    title = tldr_points[0]
    summary = _clip("；".join(points), 4000)
    impact = _clip(_text(analysis.get("impact")).strip(), 2000)
    advice = _clip(_text(analysis.get("advice")).strip(), 2000)

    sections = _sections(analysis)
    evidence_items = _evidence_items(analysis)
    if len(evidence_items) > MAX_EVIDENCE:
        logger.warning(
            "事件 %s 有 %d 条证据，站点最多展示 %d 条；其余仍保留在变化明细与本地判读记录中",
            event_id, len(evidence_items), MAX_EVIDENCE,
        )
    evidence = [_format_evidence(item) for item in evidence_items[:MAX_EVIDENCE]]
    changes = _changes_detail(evidence_items, level, event_id=event_id)

    now = int(time.time())
    changed_ts = _parse_created_at(event.get("created_at"))
    if changed_ts < MIN_CHANGED_TS or changed_ts > now + 300:
        raise PublishPayloadError(
            f"created_at 对应的时间戳 {changed_ts} 超出服务端允许范围")

    payload_block = {
        # 新流水线的事件已经过规则 + AI 终审：明确标 ok，站点不再按旧链路的
        # 标题子串规则改写展示级别（第 13 条）。站点只认白名单值。
        "quality": "ok",
        "analysis": {
            "tldr_points": tldr_points,
            "sections": sections,
            "action": _clip(advice, 800),
        },
        "what_changed": summary,
        # 详情页「依据」分组的兜底数据；权威变化明细在顶层 changes_detail。
        "changes": _payload_changes(changes),
    }
    payload_block = _fit_payload_block(payload_block, event_id)

    return {
        "id": event_id,
        "slug": _slug(event_id),
        "source": source,
        "kind": kind,
        "level": level,
        "level_label": levels.LEVEL_LABEL[level],
        "title": title,
        "summary": summary,
        "impact": impact,
        "action": advice,
        "signal_count": max(1, len(changes)),
        "changed_ts": changed_ts,
        "detected_ts": now,
        "page_url": _first_page_url(evidence_items),
        "archive_url": "",
        "evidence": evidence,
        "changes_detail": changes,
        "payload": payload_block,
        "search_text": _search_text(
            source, title, summary, impact, advice, sections, evidence_items),
    }


def _final_level(event: dict[str, Any], analysis: dict[str, Any]) -> int:
    """最终级别优先取 AI 终审（analysis.level），缺失时才回退事件行。"""
    raw = analysis.get("level")
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 3:
        return raw
    raw = event.get("level")
    if isinstance(raw, bool):
        raise PublishPayloadError("事件缺少合法的 level")
    try:
        level = int(raw)
    except (TypeError, ValueError):
        raise PublishPayloadError("事件缺少合法的 level") from None
    if not 0 <= level <= 3:
        raise PublishPayloadError(f"事件 level 超出 0~3：{level}")
    return level


def _summary_points(analysis: dict[str, Any]) -> list[str]:
    raw = analysis.get("summary_points")
    points: list[str] = []
    if isinstance(raw, list):
        points = [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    if not points:
        # 没有 AI 省流就不许发布；绝不拿规则文案或默认句顶上（D5 / D0-2）。
        raise PublishPayloadError("analysis.summary_points 为空，没有可发布的 AI 省流内容")
    return points


def _sections(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """answer.analysis.sections -> 站点 render 读取的 {title, paragraphs}。"""
    block = analysis.get("analysis")
    raw = block.get("sections") if isinstance(block, dict) else None
    sections: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title")).strip()
        text = _text(item.get("text")).strip()
        if not title and not text:
            continue
        paragraphs = [
            line.strip()
            for line in re.split(r"\n\s*\n", text)
            if line.strip()
        ]
        sections.append({
            "title": _clip(title or "详细分析", 200),
            "paragraphs": paragraphs,
        })
    return sections


def _evidence_items(analysis: dict[str, Any]) -> list[dict[str, str]]:
    raw = analysis.get("evidence")
    items: list[dict[str, str]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        claim = _text(item.get("claim")).strip()
        quote = _text(item.get("quote")).strip()
        locator = _text(item.get("locator")).strip()
        if not (claim or quote or locator):
            continue
        items.append({"claim": claim, "quote": quote, "locator": locator})
    return items


def _format_evidence(item: dict[str, str]) -> str:
    parts: list[str] = []
    if item["claim"]:
        parts.append(item["claim"])
    if item["quote"]:
        parts.append("原文：" + item["quote"])
    if item["locator"]:
        parts.append("位置：" + item["locator"])
    return _clip(" ｜ ".join(parts), MAX_EVIDENCE_CHARS)


def _changes_detail(
    evidence: list[dict[str, str]], level: int, *, event_id: str,
) -> list[dict[str, Any]]:
    """按 locator 里的页面把证据分组，转成 ingest 的 changes_detail。

    没有逐行 diff（AI 输出契约里没有），所以每条的 diff 为空、只展示依据要点；
    这不是「编造变化」，而是把 AI 已给出的 claim / quote 原样落到变化明细页。
    """
    groups: dict[str, dict[str, list[str]]] = {}
    for item in evidence:
        page = _locator_page(item["locator"])
        group = groups.setdefault(page, {"bullets": [], "locators": []})
        bullet = _evidence_bullet(item)
        if bullet and bullet not in group["bullets"]:
            group["bullets"].append(bullet)
        if item["locator"] and item["locator"] not in group["locators"]:
            group["locators"].append(item["locator"])

    if len(groups) > MAX_CHANGE_GROUPS:
        logger.warning(
            "事件 %s 的证据涉及 %d 个页面，超过服务端 %d 组上限；其余只保留在本地判读记录中",
            event_id, len(groups), MAX_CHANGE_GROUPS,
        )
        groups = dict(list(groups.items())[:MAX_CHANGE_GROUPS])

    changes: list[dict[str, Any]] = []
    for page, group in groups.items():
        bullets = group["bullets"]
        if len(bullets) > MAX_CHANGE_BULLETS:
            logger.warning(
                "事件 %s 的页面 %s 有 %d 条依据，站点单组最多展示 %d 条",
                event_id, page, len(bullets), MAX_CHANGE_BULLETS,
            )
            bullets = bullets[:MAX_CHANGE_BULLETS]
        changes.append({
            "page": _clip(page, 500),
            "level": level,
            "is_asset": False,
            "is_error": False,
            "noise": level == levels.LEVEL_NOISE,
            "bullets": bullets,
            "note": _clip("；".join(group["locators"]), MAX_CHANGE_NOTE_CHARS),
            "diff": "",
        })
    return changes


def _evidence_bullet(item: dict[str, str]) -> str:
    if item["claim"] and item["quote"]:
        text = item["claim"] + "：" + item["quote"]
    elif item["claim"]:
        text = item["claim"]
    elif item["quote"]:
        text = "原文：" + item["quote"]
    else:
        text = item["locator"]
    return _clip(text, MAX_CHANGE_BULLET_CHARS)


def _payload_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """payload.changes 是站点详情页的兜底分组；真实明细仍走 changes_detail。"""
    return [
        {
            **change,
            "has_diff": False,
            "diff_bytes": 0,
        }
        for change in changes
    ]


def _fit_payload_block(block: dict[str, Any], event_id: str) -> dict[str, Any]:
    """payload 超限时先丢可再生的重复字段，仍超限才拒绝发送。

    `changes` 与 `what_changed` 都能从 `analysis` / 顶层字段重建：
    前者只是详情页兜底分组，后者是 tldr_points 的拼接。逐级丢弃并留日志，
    比把整条事件永久卡在「payload too large」更符合 D0-1。
    """
    if _json_chars(block) <= MAX_PAYLOAD_CHARS:
        return block
    for key in ("changes", "what_changed"):
        block.pop(key)
        logger.warning(
            "事件 %s 的 payload 超过 %d 字符上限，已移除可再生的 %s 后重试",
            event_id, MAX_PAYLOAD_CHARS, key,
        )
        if _json_chars(block) <= MAX_PAYLOAD_CHARS:
            return block
    raise PublishPayloadError(
        f"payload 超过服务端 {MAX_PAYLOAD_CHARS} 字符上限，且无法安全裁剪，拒绝发送")


def _json_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


_URL_RE = re.compile(r"https?://[^\s]+")


def _first_url(text: str, limit: int) -> str:
    """取文本里第一个 http(s) 链接；超过长度上限时返回空串。"""
    match = _URL_RE.search(text)
    if match and len(match.group(0)) <= limit:
        return match.group(0)
    return ""


def _locator_page(locator: str) -> str:
    return _first_url(locator, 500) or "证据"


def _first_page_url(evidence: list[dict[str, str]]) -> str:
    for item in evidence:
        url = _first_url(item["locator"], 800)
        if url:
            return url
    return ""


def _search_text(
    source: str,
    title: str,
    summary: str,
    impact: str,
    advice: str,
    sections: list[dict[str, Any]],
    evidence: list[dict[str, str]],
) -> str:
    parts = [config.SOURCE_LABEL.get(source, source), title, summary, impact, advice]
    for section in sections:
        parts.append(_text(section.get("title")))
        parts.extend(_text(paragraph) for paragraph in section.get("paragraphs") or [])
    for item in evidence:
        parts.extend([item["claim"], item["quote"], item["locator"]])
    return _clip(" ".join(part for part in parts if part), MAX_SEARCH_CHARS)


def _slug(event_id: str) -> str:
    """ingest.js 硬性要求 slug 为 [a-z0-9-]+；从 id 稳定派生，冲突交给服务端加后缀。"""
    text = re.sub(r"[^a-z0-9]+", "-", event_id.lower()).strip("-")
    if not text:
        text = "event-" + hashlib.sha256(event_id.encode("utf-8")).hexdigest()[:12]
    return text[:140].strip("-")


def _parse_created_at(value: object) -> int:
    raw = _text(value).strip()
    if not raw:
        raise PublishPayloadError("事件缺少 created_at")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise PublishPayloadError(f"created_at 不是合法 ISO 时间：{raw[:40]}") from None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return int(parsed.timestamp())


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _clip(text: object, limit: int) -> str:
    raw = _text(text)
    if len(raw) <= limit:
        return raw
    marker = "…（已截断）"
    keep = max(0, limit - len(marker))
    return raw[:keep] + marker


# ---------------------------------------------------------------- 发布


def publish_event(
    conn: Any,
    event_id: str,
    *,
    post: Post | None = None,
    dry_run: bool = False,
) -> bool:
    """把一条已判读事件推到站点，成功后写 `published=1`。

    `post` 是注入点：`post(url, headers, body) -> (status, text)`，测试必须传假实现，
    生产缺省走 urllib；`dry_run=True` 只记录将要发送的内容，不发请求、也不要求 token。
    """
    event = store.get_event(conn, event_id)
    if event is None:
        logger.error("发布失败：事件 %s 不存在", event_id)
        return False
    if not event.get("judged_at"):
        logger.error("发布失败：事件 %s 还没 AI 判读（judged_at 为空），按 D5 不上站", event_id)
        return False

    try:
        analysis = json.loads(event.get("analysis_json") or "")
    except (TypeError, ValueError):
        analysis = None
    if not isinstance(analysis, dict):
        logger.error("发布失败：事件 %s 的 analysis_json 缺失或不是 JSON 对象", event_id)
        return False

    try:
        payload = build_payload(event, analysis)
    except (PublishPayloadError, TypeError, ValueError) as exc:
        logger.error("发布失败：事件 %s 的 payload 不合法：%s", event_id, exc)
        return False

    body = json.dumps(
        {"events": [payload]}, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    url = (os.environ.get(INGEST_URL_ENV) or DEFAULT_INGEST_URL).strip()

    if dry_run:
        logger.info(
            "发布 dry-run：事件 %s（%s，%d 级）→ %s；body %d 字节；标题：%s",
            event_id, payload["source"], payload["level"], url, len(body), payload["title"],
        )
        logger.debug("发布 dry-run payload：%s", body.decode("utf-8", "replace"))
        return True

    token = (os.environ.get(INGEST_TOKEN_ENV) or "").strip()
    if not token:
        logger.error(
            "发布失败：事件 %s，缺少环境变量 %s，未发送请求", event_id, INGEST_TOKEN_ENV)
        return False
    try:
        _validate_ingest_url(url)
    except ValueError as exc:
        logger.error("发布失败：事件 %s，%s 不合法：%s", event_id, INGEST_URL_ENV, exc)
        return False

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": "deepseek-watch-pipeline/2.0",
        "Authorization": f"Bearer {token}",
    }
    poster = post or _post_json
    last_error = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            status, text = poster(url, headers, body)
        except Exception as exc:  # noqa: BLE001 - 网络异常统一分类，日志不带 token
            last_error = _redact(f"{type(exc).__name__}: {exc}", token)
            retryable = True
        else:
            accepted, reason = _accept_result(status, text)
            if accepted:
                store.mark_published(conn, event_id)
                logger.info(
                    "发布成功：事件 %s 已上站（HTTP %s，接收 %d 条，尝试 %d 次）",
                    event_id, status, accepted, attempt,
                )
                return True
            last_error = _redact(reason, token)
            retryable = _retryable_status(status)

        if not retryable or attempt >= MAX_ATTEMPTS:
            break
        time.sleep(RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)])

    logger.error(
        "发布失败：事件 %s（%s），原因：%s，尝试 %d 次",
        event_id, event.get("source") or "未知来源", last_error, attempt,
    )
    return False


# ---------------------------------------------------------------- 心跳

def build_heartbeat(conn: Any, data_dir: Any) -> dict[str, Any]:
    """每轮心跳：来源状态 + 模型目录快照，不产生事件。

    站点状态页依赖这份心跳保持新鲜；没有新事件时也要每轮推一次（第 4 条）。
    """
    meta: dict[str, Any] = {}
    snapshot = _models_snapshot(conn, data_dir)
    if snapshot:
        meta["models_snapshot"] = snapshot
    return {"events": [], "statuses": _source_statuses(conn), "meta": meta}


def publish_heartbeat(conn: Any, *, data_dir: Any, post: Post | None = None,
                      dry_run: bool = False) -> bool:
    """把心跳推给站点；成功（HTTP 2xx + ok: true）返回 True。"""
    payload = build_heartbeat(conn, data_dir)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    url = (os.environ.get(INGEST_URL_ENV) or DEFAULT_INGEST_URL).strip()
    if dry_run:
        logger.info(
            "心跳 dry-run：%d 个来源状态，模型快照=%s → %s",
            len(payload["statuses"]),
            "有" if payload["meta"].get("models_snapshot") else "无", url,
        )
        return True
    token = (os.environ.get(INGEST_TOKEN_ENV) or "").strip()
    if not token:
        logger.error("心跳失败：缺少环境变量 %s，未发送请求", INGEST_TOKEN_ENV)
        return False
    try:
        _validate_ingest_url(url)
    except ValueError as exc:
        logger.error("心跳失败：%s 不合法：%s", INGEST_URL_ENV, exc)
        return False
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": "deepseek-watch-pipeline/2.0",
        "Authorization": f"Bearer {token}",
    }
    poster = post or _post_json
    last_error = ""
    attempt = 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            status, text = poster(url, headers, body)
        except Exception as exc:  # noqa: BLE001 - 网络异常统一分类，日志不带 token
            last_error = _redact(f"{type(exc).__name__}: {exc}", token)
            retryable = True
        else:
            accepted, reason = _accept_heartbeat(status, text)
            if accepted:
                logger.info("心跳成功：%d 个来源状态，HTTP %s",
                            len(payload["statuses"]), status)
                return True
            last_error = _redact(reason, token)
            retryable = _retryable_status(status)
        if not retryable or attempt >= MAX_ATTEMPTS:
            break
        time.sleep(RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)])
    logger.error("心跳失败：%s，尝试 %d 次", last_error, attempt)
    return False


def _accept_heartbeat(status: object, text: object) -> tuple[bool, str]:
    """心跳没有事件，不能沿用「接收条数 > 0」的判定；ok: true 即成功。"""
    if not _is_http_status(status):
        return False, f"推送实现返回了非法状态码：{status!r}"
    body = text.decode("utf-8", "replace") if isinstance(text, bytes) else _text(text)
    if not 200 <= status < 300:
        return False, f"HTTP {status}：{_brief(body)}"
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return False, f"HTTP {status} 响应不是合法 JSON：{_brief(body)}"
    if not isinstance(data, dict) or data.get("ok") is not True:
        return False, f"HTTP {status} 服务端返回失败：{_brief(body)}"
    return True, ""


def _source_statuses(conn: Any) -> list[dict[str, Any]]:
    rows = {str(row.get("source") or ""): row for row in store.get_source_status(conn)}
    last_events = _last_event_ts(conn)
    now = int(time.time())
    out: list[dict[str, Any]] = []
    for source in config.SOURCE_ORDER:
        row = rows.get(source) or {}
        status = _text(row.get("status")).strip()
        if status not in ("ok", "warn", "error", "unknown"):
            status = "unknown"
        out.append({
            "source": source,
            "label": config.SOURCE_LABEL.get(source, source),
            "last_checked_ts": _iso_epoch(row.get("updated_at")) or None,
            "last_success_ts": _iso_epoch(row.get("last_ok_at")) or None,
            "last_event_ts": last_events.get(source) or None,
            "status": status,
            "detail": _status_detail(row),
            "updated_ts": now,
        })
    return out


def _status_detail(row: dict[str, Any]) -> str:
    if not row:
        return "还没有巡检记录"
    error = _text(row.get("last_error")).strip()
    if error:
        return _clip(error, 500)
    try:
        detail = json.loads(row.get("detail_json") or "{}")
    except (TypeError, ValueError):
        detail = {}
    if not isinstance(detail, dict):
        detail = {}
    disabled = detail.get("disabled")
    if isinstance(disabled, list) and disabled:
        return _clip("未启用：" + "、".join(str(item) for item in disabled[:3]), 500)
    if detail.get("complete") is False:
        return "部分任务未完成"
    return ""


def _last_event_ts(conn: Any) -> dict[str, int]:
    rows = conn.execute(
        "SELECT source, MAX(created_at) AS last FROM events GROUP BY source").fetchall()
    return {str(row["source"]): _iso_epoch(row["last"]) for row in rows}


def _iso_epoch(value: object) -> int:
    raw = _text(value).strip()
    if not raw:
        return 0
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return max(0, int(parsed.timestamp()))


def _models_snapshot(conn: Any, data_dir: Any) -> dict[str, Any] | None:
    """从指纹任务的基线里取模型目录与指纹，拼成站点展示的快照。"""
    from . import compare  # 避免 publish 与 compare 在模块加载期互相牵连

    catalog = compare.Baseline("fingerprint.catalog", data_dir).load()
    probes_baseline = compare.Baseline("fingerprint.fp", data_dir).load()
    models = [str(item) for item in (catalog.get("models") or []) if str(item).strip()]
    probes = probes_baseline.get("probes")
    if not isinstance(probes, dict):
        probes = {}
    model_ids = list(dict.fromkeys(models + [str(key) for key in probes]))
    checked_at = (store.state_get(conn, "last_run:fingerprint.catalog", "")
                  or store.state_get(conn, "last_run:fingerprint.fp", ""))
    if not model_ids or not checked_at:
        # 空快照不能覆盖线上已有的完整目录；站点会保留上一份。
        return None
    fp_checked_at = store.state_get(conn, "last_run:fingerprint.fp", "")
    first_seen = catalog.meta.get("first_seen")
    if not isinstance(first_seen, dict):
        first_seen = {}
    catalog_set = set(models)
    rows = [
        {
            "id": model,
            "version": "",
            "fingerprint": _text(probes.get(model)).strip(),
            "fingerprint_checked_at": fp_checked_at if probes.get(model) else "",
            "first_seen": _text(first_seen.get(model)).strip(),
            "in_catalog": model in catalog_set,
        }
        for model in model_ids[:MAX_MODELS_SNAPSHOT]
    ]
    return {
        "checked_at": checked_at,
        "catalog_available": bool(models),
        "models": rows,
        "last_change": None,
    }


def _is_http_status(value: object) -> bool:
    """bool 是 int 的子类，不能当状态码。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _accept_result(status: object, text: object) -> tuple[int, str]:
    """解释 post 的返回：返回 (接收条数, 失败原因)；接收 0 条时原因必须可读。"""
    if not _is_http_status(status):
        return 0, f"推送实现返回了非法状态码：{status!r}"
    body = text.decode("utf-8", "replace") if isinstance(text, bytes) else _text(text)
    if not 200 <= status < 300:
        return 0, f"HTTP {status}：{_brief(body)}"
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return 0, f"HTTP {status} 响应不是合法 JSON：{_brief(body)}"
    if not isinstance(data, dict):
        return 0, f"HTTP {status} 响应不是 JSON 对象：{_brief(body)}"
    if data.get("ok") is not True:
        return 0, f"HTTP {status} 服务端返回失败：{_brief(body)}"

    raw_count = data.get("event_count", data.get("accepted"))
    try:
        accepted = int(raw_count)
    except (TypeError, ValueError):
        accepted = 0
    if accepted > 0:
        return accepted, ""

    reason = ""
    rejected = data.get("rejected")
    if isinstance(rejected, list) and rejected:
        first = rejected[0]
        if isinstance(first, dict):
            reason = _text(first.get("reason")).strip()
        elif isinstance(first, str):
            reason = first.strip()
    message = f"HTTP {status} 服务端接收 0 条"
    if reason:
        message += f"：{reason}"
    return 0, message


def _retryable_status(status: object) -> bool:
    """只有 5xx 重试；4xx（含 429，按 STEP-05 字面）与 2xx 拒收都不重试。"""
    return _is_http_status(status) and 500 <= status < 600


def _brief(value: object, limit: int = 300) -> str:
    text = re.sub(r"\s+", " ", _text(value)).strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _redact(text: str, token: str) -> str:
    """错误信息可能来自异常 / 服务端回显；token 绝不能进日志。"""
    if token:
        return text.replace(token, "[REDACTED]")
    return text


# ---------------------------------------------------------------- 真实 HTTP


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止跟随重定向，避免 Bearer token 被带到其它主机。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect())


def _post_json(url: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
    """生产实现：POST 一次，HTTP 错误作为 (status, text) 返回，连接错误向上抛给重试。"""
    _validate_ingest_url(url)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
            status = int(getattr(response, "status", 0) or 0)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
        except Exception:  # noqa: BLE001 - 读响应体失败不影响状态码分类
            raw = b""
        finally:
            exc.close()
    if len(raw) > MAX_RESPONSE_BYTES:
        # 超长响应按无效处理：不把上游的任意大文本带进日志 / 内存。
        return status, ""
    return status, raw.decode("utf-8", "replace")


def _validate_ingest_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise ValueError("INGEST_URL 必须是 https://")
    host = (parts.hostname or "").lower()
    if host not in _allowed_ingest_hosts():
        raise ValueError(
            f"INGEST_URL 主机必须是 {DEFAULT_INGEST_HOST} 或 {INGEST_ALLOWED_HOST_ENV} 里的域名")
    if parts.port not in (None, 443):
        raise ValueError("INGEST_URL 端口必须是 443")
    if parts.username or parts.password:
        raise ValueError("INGEST_URL 不允许包含账号密码")
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise ValueError("INGEST_URL 含控制字符")


def _allowed_ingest_hosts() -> set[str]:
    hosts = {DEFAULT_INGEST_HOST}
    raw = os.environ.get(INGEST_ALLOWED_HOST_ENV, "")
    hosts.update(item.strip().lower() for item in raw.split(",") if item.strip())
    return hosts
