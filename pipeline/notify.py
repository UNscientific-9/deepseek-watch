"""唯一的通知出口：邮件 + QQ（口径 D3 / D9 / D11 / D18 / D30）。

规则：
    - 只通知**已上站**（`published=1`）的事件：AI 判完、上站后立刻发（D9）。
    - 0 级噪音照常上站归档，**不发邮件**；QQ 只发给「最低级别 <= 0」的群。
      没有任何群配成收 0 级时，标记已推送后直接返回 True（口径 2026-12-06：
      某个群可以配成「任何变化都收」）。
    - 1 级及以上都是**邮件 + QQ**（D11）。QQ 每个群按自己的最低级别收：
      `QQ_NOTIFY_GROUPS=群号:级别`，不写级别的群按 1 级。
      旧链路的 `QQ_NOTIFY_MIN_LEVEL=2` 属 D4 已作废的旧规则，不带进新链路。
    - 通道没配置算「跳过」不是「失败」：只要有通道真的送达就写 `pushed=1`，
      否则每轮都会重发同一封邮件；全部通道都没配置才保持未推送并返回 False。
      发送失败一律返回 False，留给推送巡检重试（D30 不许静默降级）。
    - 不存在「改判通知」：用户看到的第一个版本就是判读结果（D1/D3）。

环境变量（缺省实现用；测试必须注入假 mailer / qq）：
    SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASS / MAIL_FROM / MAIL_TO
        - SMTP_HOST、MAIL_TO、(MAIL_FROM 或 SMTP_USER) 三者齐全才算配置完成；
        - SMTP_PORT 默认 465（SSL），其它端口走 STARTTLS；
        - SMTP_USER 与 SMTP_PASS 要么都配（登录），要么都不配（本机中继）。
    QQ 播报（见 _qq_route）：
    QQAPI_ENABLED + QQAPI_URL / QQAPI_TOKEN（+ QQ_NOTIFY_GROUPS / QQ_NOTIFY_TIMEOUT）
        - 统一 HTTP 接口：POST /qqapi/send，Bearer token；合并转发卡片走 forward。
        - token 默认从 /opt/qqbot-ops/qqapi.conf 读取，也可用 QQAPI_TOKEN 覆盖。
    QQ_WEBHOOK
        - 更旧的 HTTP 端点，接收 `{"text": "..."}`；仅在 QQAPI 未启用时使用。
        - 都没配就跳过 QQ（跳过不算失败，D30）。

"""

from __future__ import annotations

import html
import json
import logging
import os
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack
from email.message import EmailMessage
from typing import Any, Callable, NamedTuple

from . import config, levels, net, normalize, qqapi, retry, store
from .normalize import as_text as _text

logger = logging.getLogger(__name__)

# 首次尝试 + 最多 2 次重试（与 publish.py 保持一致）。
MAX_ATTEMPTS = 3
# 第 1 / 2 次失败后的等待秒数；测试可整体替换成 (0, 0)。取值算法在 retry.delay_for。
RETRY_DELAYS = (2.0, 5.0)

SMTP_TIMEOUT = 30.0
WEBHOOK_TIMEOUT = 15.0
WEBHOOK_MAX_RESPONSE_BYTES = 256 * 1024

SMTP_HOST_ENV = "SMTP_HOST"
SMTP_PORT_ENV = "SMTP_PORT"
SMTP_USER_ENV = "SMTP_USER"
SMTP_PASS_ENV = "SMTP_PASS"
MAIL_FROM_ENV = "MAIL_FROM"
MAIL_TO_ENV = "MAIL_TO"
QQ_WEBHOOK_ENV = "QQ_WEBHOOK"

MAIL_MISSING_HINT = "SMTP_HOST / MAIL_TO / MAIL_FROM"
QQ_MISSING_HINT = (
    "QQAPI_ENABLED + QQAPI_URL / QQAPI_TOKEN + QQ_NOTIFY_GROUPS（qqapi），"
    "或 QQ_WEBHOOK"
)

# 通道投递结果：配置缺失 = skipped（不算失败），异常 / 非 2xx = failed。
SENT = "sent"
SKIPPED = "skipped"
FAILED = "failed"
# 之前某一轮已经送达过的渠道：本次不重发。一个渠道挂掉时，另一个渠道不能
# 每轮跟着重发（用户实测：QQ 挂了，邮件每 5 分钟重发一封）。
ALREADY = "already"
# 配置写了一半（例如只配了 SMTP_USER 没配 SMTP_PASS）：既不是「没配置」也不是
# 「发送失败」。必须单独报错，否则邮件会永久停发还没人发现（D30）。
MISCONFIGURED = "misconfigured"
# 部分收件人被拒（地址不存在 / 邮箱满）：整封不算失败（其他人已收到），
# 但必须报出来，不能记成功（否则被拒的地址永远收不到也没人知道）。
PARTIAL = "partial"

# 渠道级「已送达」记录：存在 state 表里，键按事件区分。
NOTIFY_DONE_PREFIX = "notify_done:"

# QQ 合并转发卡片：与旧链路 watchsite/qq.py 同口径（30 节点 / 2600 字 / 单节点 900 字）。
# 一轮多条事件合成 1~N 张卡，避免逐条纯文本刷屏；超出上限的卡片留给下一轮。
CARD_MAX_NODES = 30
CARD_MAX_CHARS = 2600
CARD_NODE_CHARS = 900
# 卡头（群里的折叠预览）会按事件数长高，按上限预留节点与字数，别让卡头把正文挤出去。
CARD_TOC_MAX = 6
CARD_TOC_TITLE_CHARS = 28
CARD_HEADER_RESERVE = 320

Mailer = Callable[[str, str, str], Any]
QqSender = Callable[[str], Any]


class MailConfigError(RuntimeError):
    """邮件配置不完整。消息里必须写清缺哪一项，方便定位（D30 不许静默降级）。"""


class MailPartialRefusal(RuntimeError):
    """部分收件人被 SMTP 服务器拒收（地址不存在 / 邮箱满）。"""


# ---------------------------------------------------------------- 邮件排版


def render_mail(
    event: dict[str, Any],
    analysis: dict[str, Any],
) -> tuple[str, str, str]:
    """把事件 + AI 终审结果渲染成 (subject, text, html)。

    纯字符串拼接，不依赖模板引擎；所有动态文本都经过 HTML 转义。
    内容必须能说清「哪里、从什么变成什么」（D0-2）：
    省流要点、详细分析、影响、建议、逐字引文与位置全部进正文。
    """
    data = analysis if isinstance(analysis, dict) else {}
    level = _analysis_level(data, event)
    label = levels.LEVEL_LABEL[level]
    points = _summary_points(data)
    sections = [(title, body) for title, body in normalize.analysis_sections(data) if body]
    evidence = normalize.evidence_items(data)
    source = _source_label(event.get("source"))
    happened = _format_time(event.get("created_at"))
    impacts = _impacts(data)
    advice = _text(data.get("advice")).strip()

    headline = points[0] if points else _clip(
        _text(event.get("title")).strip() or "检测到变化", 60)
    subject = _clip(f"【{config.SITE_NAME}】{level} 级 {label}｜{headline}", 120)

    lines: list[str] = [
        f"{config.SITE_NAME} · 事件通知",
        "",
        f"级别：{level} 级（{label}）",
        f"来源：{source}",
    ]
    if happened:
        lines.append(f"时间：{happened}")
    lines.append(f"事件：{headline}")

    if points:
        lines += ["", "【省流】"]
        lines.extend(f"{index}. {point}" for index, point in enumerate(points, 1))

    if sections:
        lines += ["", "【详细分析】"]
        for title, body in sections:
            lines.append(f"[{title}]")
            lines.append(body)

    if impacts:
        lines += ["", "【影响】"]
        lines.extend(f"{index}. {item}" for index, item in enumerate(impacts, 1))
    if advice:
        lines += ["", "【建议】", advice]

    if evidence:
        lines += ["", "【证据】"]
        for index, item in enumerate(evidence, 1):
            lines.append(f"{index}. {item['claim']}")
            lines.append("   原文：" + item["quote"])
            lines.append("   位置：" + item["locator"])

    lines += ["", "—— 本邮件由 AI 终审结果自动生成，请以原文为准。"]
    text = "\n".join(lines)
    return subject, text, _html_document(subject, _mail_body_html(
        level=level,
        label=label,
        source=source,
        happened=happened,
        headline=headline,
        points=points,
        sections=sections,
        impacts=impacts,
        advice=advice,
        evidence=evidence,
    ))


LEVEL_MARK = {3: "🔴", 2: "🟠", 1: "🟡", 0: "⚪"}
# 影响条目里出现这些词 = 这条在说「谁都不用做」，群里不必逐条占一行。
IMPACT_QUIET_WORDS = ("无需", "无感知", "不受影响")
# 需要用户做事的影响最多列几条；再多就把完整清单留给邮件 / 站点。
IMPACT_MAX_LINES = 3
IMPACT_LINE_CHARS = 60


class _CardEntry(NamedTuple):
    """卡片里的一条事件：正文之外还要带级别与标题，卡头目录要用。"""

    event_id: str
    text: str
    level: int
    headline: str


def render_qq(event: dict[str, Any], analysis: dict[str, Any]) -> str:
    """QQ 群播报文本：级别标记 + 一句话结论 + 逐条要点 + 影响 + 来源时间。

    只做摘要，不塞详细分析；完整内容以邮件和站点为准。要点逐行、影响只留有
    实质内容的，都是为了在手机上一屏看得完（2026-12-11 排版改造）。
    """
    data = analysis if isinstance(analysis, dict) else {}
    level = _analysis_level(data, event)
    label = levels.LEVEL_LABEL[level]
    points = _summary_points(data)
    headline = points[0] if points else "检测到变化"

    lines = [f"{LEVEL_MARK.get(level, '')}【{level} 级 · {label}】{headline}"]
    # 第一条已经在标题里，后面从第 2 条开始列，避免同一条省流出现两次。
    if len(points) > 1:
        lines.append("")
        lines.extend(f"· {point}" for point in points[1:])

    impacts = _impacts(data)
    if impacts:
        actionable = [item for item in impacts
                      if not any(word in item for word in IMPACT_QUIET_WORDS)]
        lines.append("")
        if not actionable:
            lines.append("✅ 影响：无需操作")
        else:
            lines.append("⚠️ 影响：")
            lines.extend(
                f"· {_clip(item.rstrip('。；;'), IMPACT_LINE_CHARS)}"
                for item in actionable[:IMPACT_MAX_LINES])
            if len(actionable) > IMPACT_MAX_LINES:
                lines.append(
                    f"· 另有 {len(actionable) - IMPACT_MAX_LINES} 条影响，详见站点")

    meta = _qq_meta(event)
    if meta:
        lines.append("")
        lines.append(meta)
    return "\n".join(lines)


def _qq_meta(event: dict[str, Any]) -> str:
    """来源与时间压成一行放最后：群里先看结论，不必先看元信息。"""
    source = _source_label(event.get("source"))
    happened = _format_time(event.get("created_at"))
    if len(happened) >= 16:
        happened = happened[5:]
    return " · ".join(part for part in (source, happened) if part)


def _card_header(entries: list[_CardEntry]) -> str:
    """卡头 = 群里的折叠预览：列前几条的级别与标题，不点开也知道发生了什么。

    2026-12-11 用户拍板：卡头不放时间 / 「点开看详情」——群里折叠后只看得到
    前两行，末尾那句在外面看不见，白占地方。时间每条事件自己的末行已经带了。
    """
    lines = [f"📢 {config.SITE_NAME} · {len(entries)} 条新动向"]
    for entry in entries[:CARD_TOC_MAX]:
        lines.append(
            f"{LEVEL_MARK.get(entry.level, '')} {entry.level} 级 "
            f"{levels.LEVEL_LABEL[entry.level]}｜"
            f"{_toc_title(entry.headline, CARD_TOC_TITLE_CHARS)}")
    if len(entries) > CARD_TOC_MAX:
        lines.append(f"…另有 {len(entries) - CARD_TOC_MAX} 条")
    return "\n".join(lines)


def _toc_title(headline: str, limit: int) -> str:
    """目录行优先在标点处收尾，其次退到空格，别在句子中间截出「…管理的 AP…」。"""
    text = normalize.squash_ws(headline)
    if len(text) <= limit:
        return text
    window = text[: limit + 1]
    for marks in (("。", "，", "；", "：", "、"), (" ",)):
        cut = max(window.rfind(mark) for mark in marks)
        if cut >= limit // 2:
            return text[:cut]
    return text[: limit - 1] + "…"


def _card_node(event: dict[str, Any], analysis: dict[str, Any]) -> str:
    """一条事件在卡片里的文本：只复用 render_qq，不拼原文链接。

    2026-12-11 明确：QQ 合并 / 折叠卡片不放原文链接（链接容易被 QQ 风控）。
    截断必须保留换行：_clip 会把换行折成空格，整条事件糊成一大段。
    """
    return _clip_lines(render_qq(event, analysis), CARD_NODE_CHARS)


def _build_cards(entries: list[_CardEntry]) -> list[dict[str, Any]]:
    """把事件排成若干张卡；每张卡带卡头，节点数 / 字数不超上限。

    级别高的排前面：一轮多事件时第一张卡先给最要紧的，别让重要事件被挤出卡。
    """
    cards: list[list[_CardEntry]] = []
    current: list[_CardEntry] = []
    current_chars = 0
    for entry in sorted(entries, key=lambda item: -item.level):
        node = _clip_lines(entry.text, CARD_NODE_CHARS)
        extra = len(node) + (1 if current else 0)
        # 卡头也占一个节点和一段字数（目录行数随事件数增长，按上限预留）。
        if current and (
            len(current) + 2 > CARD_MAX_NODES
            or current_chars + extra > CARD_MAX_CHARS - CARD_HEADER_RESERVE
        ):
            cards.append(current)
            current = []
            current_chars = 0
            extra = len(node)
        current.append(_CardEntry(entry.event_id, node, entry.level, entry.headline))
        current_chars += extra
    if current:
        cards.append(current)
    return [
        {"event_ids": [entry.event_id for entry in card],
         "nodes": [_card_header(card)] + [entry.text for entry in card]}
        for card in cards
    ]


def notify_qq_cards(conn: Any, events: list[dict[str, Any]], *,
                    dry_run: bool = False) -> int:
    """把一轮待推送事件按群合成合并转发卡片，返回成功发出的卡片数。

    这是 notify_event 之前的「QQ 批量预发送」：只写渠道级已送达记录
    （QQ:群号），不写 pushed。随后 notify_event 逐条补邮件并按需标记 pushed。
    预发送失败时不留记录，notify_event 会退回逐条纯文本补发，不会丢消息。
    """
    if _qq_route()[0] != "qqapi":
        return 0
    settings, error = qqapi.read_settings()
    if settings is None:
        logger.warning("QQ 合并卡片跳过：QQ API 配置不完整（%s）", error or "QQAPI 配置为空")
        return 0
    if not settings.groups:
        return 0

    # 只缓存与群无关的分析和正文；送达状态要到每个群准备发送时再读。
    minimum = min(threshold for _, threshold in settings.groups)
    prepared: dict[str, tuple[dict[str, Any], dict[str, Any], int, str]] = {}
    rendered: dict[str, str] = {}
    for event in events:
        event_id = _text(event.get("id")).strip()
        if not event_id or event_id in prepared or _flag(event.get("pushed")) == 1:
            continue
        if _flag(event.get("published")) != 1:
            continue
        analysis = _load_analysis(event)
        if analysis is None:
            continue
        level = levels.resolve_level(analysis, event)
        if level is None or level < minimum:
            continue
        points = _summary_points(analysis)
        if points:
            prepared[event_id] = (event, analysis, level, points[0])

    sent_cards = 0
    for group, threshold in settings.groups:
        channel = f"QQ:{group}"
        items: dict[str, _CardEntry] = {}
        for event_id, (event, analysis, level, headline) in prepared.items():
            if level < threshold or _load_delivered(conn, NOTIFY_DONE_PREFIX + event_id).get(channel):
                continue
            if event_id not in rendered:
                rendered[event_id] = _card_node(event, analysis)
            if rendered[event_id]:
                items[event_id] = _CardEntry(event_id, rendered[event_id], level, headline)
        for card in _build_cards(list(items.values())):
            if dry_run:
                logger.info(
                    "QQ 卡片 dry-run：群 %s，%d 条，%d 个节点",
                    group, len(card["event_ids"]), len(card["nodes"]))
                sent_cards += 1
                continue
            try:
                sent_cards += _send_qq_card(conn, settings, group, card, items, prepared)
            except qqapi.QQApiError as exc:
                logger.error(
                    "QQ 合并卡片发送失败：群 %s，最多 %d 条：%s",
                    group, len(card["event_ids"]), exc)
                break
    return sent_cards


def _send_qq_card(conn, settings, group, card, items, prepared) -> bool:
    """只认领当前卡片中的事件，不持有 SQLite 写事务等待 QQ。"""
    channel = f"QQ:{group}"
    ready: list[_CardEntry] = []
    delivered: dict[str, dict[str, bool]] = {}
    with ExitStack() as claims:
        for event_id in card["event_ids"]:
            if not store.claim_notify(conn, event_id):
                continue
            claims.callback(store.release_notify, conn, event_id)
            # 另一个进程可能已送达并删除渠道记录，或启动重判（不再可推）。
            current = store.get_event(conn, event_id)
            if (current is None or _flag(current.get("published")) != 1
                    or _flag(current.get("pushed")) == 1):
                continue
            queued = prepared[event_id][0]
            if (current.get("analysis_json"), current.get("level")) != (
                    queued.get("analysis_json"), queued.get("level")):
                continue  # 正文版本已变，交给后续逐条发送读取新内容。
            key = NOTIFY_DONE_PREFIX + event_id
            channels = _load_delivered(conn, key)
            if not channels.get(channel):
                delivered[key] = channels
                ready.append(items[event_id])
        if not ready:
            return False
        nodes = card["nodes"] if len(ready) == len(card["event_ids"]) else (
            [_card_header(ready)] + [entry.text for entry in ready])
        qqapi.send_forward(settings, nodes, groups=(group,))
        for key, channels in delivered.items():
            channels[channel] = True
            _save_delivered(conn, key, channels)
        return True


def _analysis_level(analysis: dict[str, Any], event: dict[str, Any]) -> int:
    """最终级别优先取 AI 终审，缺失 / 非法时才回退事件行；都非法按 0 显示。"""
    level = levels.resolve_level(analysis, event)
    return 0 if level is None else level


def _flag(value: object) -> int:
    """SQLite 的 0/1 标记；损坏值按 0 处理，不让单条坏数据打断通知。"""
    try:
        return int(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _summary_points(analysis: dict[str, Any]) -> list[str]:
    return normalize.text_list(analysis.get("summary_points"))


def _impacts(analysis: dict[str, Any]) -> list[str]:
    """逐项影响：新模板给 impacts 列表，老事件里是单值 impact 字符串。

    两种都要能读：库里存着 2026-12-03 之前判读的事件，重发邮件时不能因为
    字段改名就没有「影响」这一块。
    """
    items = normalize.text_list(analysis.get("impacts"))
    if items:
        return items
    legacy = _text(analysis.get("impact")).strip()
    return [legacy] if legacy else []


def _mail_body_html(
    *,
    level: int,
    label: str,
    source: str,
    happened: str,
    headline: str,
    points: list[str],
    sections: list[tuple[str, str]],
    impacts: list[str],
    advice: str,
    evidence: list[dict[str, str]],
) -> str:
    esc = html.escape
    parts: list[str] = [
        f"<h2>{esc(headline)}</h2>",
        '<p class="meta">'
        f"级别：{level} 级（{esc(label)}）<br>来源：{esc(source)}"
        + (f"<br>时间：{esc(happened)}" if happened else "")
        + "</p>",
    ]
    if points:
        parts.append("<h3>省流</h3><ol>")
        parts.extend(f"<li>{esc(point)}</li>" for point in points)
        parts.append("</ol>")
    if sections:
        parts.append("<h3>详细分析</h3>")
        for title, body in sections:
            parts.append(f"<h4>{esc(title)}</h4>")
            for paragraph in normalize.paragraphs(body):
                parts.append(f"<p>{esc(paragraph)}</p>")
    if impacts:
        parts.append("<h3>影响</h3><ul>")
        parts.extend(f"<li>{esc(item)}</li>" for item in impacts)
        parts.append("</ul>")
    if advice:
        parts.append(f"<h3>建议</h3><p>{esc(advice)}</p>")
    if evidence:
        parts.append("<h3>证据</h3><ol>")
        for item in evidence:
            parts.append(
                "<li>"
                f"<strong>{esc(item['claim'])}</strong>"
                f"<br>原文：{esc(item['quote'])}"
                f"<br>位置：{esc(item['locator'])}"
                "</li>"
            )
        parts.append("</ol>")
    parts.append(
        '<p class="footer">本邮件由 AI 终审结果自动生成，请以原文为准。</p>')
    return "\n".join(parts)


def _html_document(subject: str, body: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>{html.escape(subject)}</title></head>\n"
        '<body style="margin:0;padding:24px;background:#f6f7f9;'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;'
        'color:#1f2328;line-height:1.6">\n'
        '<div style="max-width:720px;margin:0 auto;background:#fff;'
        'padding:24px 28px;border-radius:8px">\n'
        f"{body}\n"
        "</div></body></html>"
    )


# ---------------------------------------------------------------- 通知


def notify_event(
    conn: Any,
    event_id: str,
    *,
    mailer: Mailer | None = None,
    qq: QqSender | None = None,
    dry_run: bool = False,
) -> bool:
    """发送一条已上站事件的通知；成功（该发的都发了）才写 `pushed=1`。

    `mailer(subject, text, html)` / `qq(text)` 是注入点，测试必须传假实现；
    抛异常或返回 False 都算发送失败。推送门槛以 AI 终审级别（analysis.level）为准，
    与 publish / render_mail 一致；事件行的 level 只作为缺失时的回退。
    返回 False 表示本次没有完成推送：事件不存在 / 还没上站 / 分析缺失或非法 /
    级别非法 / 省流为空 / 任一应有通道未成功。通道完全没配置（skipped）不算失败；
    发送失败（failed，已重试 2 次）与配置写了一半（misconfigured）都会保持未推送，
    调用方只能从日志区分两者。
    """
    if not store.claim_notify(conn, event_id):
        logger.info("通知跳过：事件 %s 正由另一个进程发送", event_id)
        return True
    try:
        # 认领之前的快照可能已过期：另一进程推送完会清掉渠道记录。
        event = store.get_event(conn, event_id)
        if event is None:
            logger.error("通知失败：事件 %s 不存在", event_id)
            return False
        if _flag(event.get("published")) != 1:
            logger.error("通知失败：事件 %s 还没上站（published=0），按 D9 不发", event_id)
            return False
        if _flag(event.get("pushed")) == 1:
            logger.info("通知跳过：事件 %s 已经推送过（pushed=1）", event_id)
            return True
        return _notify_once(conn, event_id, event, mailer=mailer, qq=qq,
                            dry_run=dry_run)
    finally:
        store.release_notify(conn, event_id)


def _notify_once(conn, event_id: str, event: dict, *, mailer: Mailer | None,
                 qq: QqSender | None, dry_run: bool) -> bool:
    """已认领的一条通知：渠道发送与 pushed 落库（认领 / 释放由 notify_event 做）。"""
    analysis = _load_analysis(event)
    if analysis is None:
        if levels.event_level(event) == levels.LEVEL_NOISE:
            # 0 级本来就不推送；没有可用的 AI 解读也不影响「归档即可」的结论。
            # 必须标 pushed，否则这条会永远留在待推送队列里被反复查出来（第 16 条）。
            logger.warning("通知跳过：事件 %s 为 0 级噪音，但 analysis_json 不可用", event_id)
            store.mark_pushed(conn, event_id)
            return True
        logger.error("通知失败：事件 %s 的 analysis_json 缺失或不是 JSON 对象", event_id)
        return False

    # 推送门槛以 AI 终审级别为准，与 publish.build_payload / render_mail 保持一致：
    # 事件行的 level 可能还是判读前的占位 0 或历史值，不能拿它决定「0 级不推 / 2 级发 QQ」。
    level = levels.resolve_level(analysis, event)
    if level is None:
        logger.error(
            "通知失败：事件 %s 的级别不合法：analysis=%r，event=%r",
            event_id, analysis.get("level"), event.get("level"),
        )
        return False

    # 0 级噪音：不发邮件；QQ 只发给「最低级别 <= 0」的群（口径 2026-12-06：
    # 允许某个群配成「任何变化都收」）。
    mail_enabled = level >= levels.LEVEL_MINOR
    qq_impl = qq if qq is not None else _default_qq(level)
    mailer_impl = mailer
    if mail_enabled and mailer_impl is None:
        mailer_impl = _default_mailer()
    if not mail_enabled and qq_impl is None:
        # 0 级不发邮件，又没有群收 0 级：只归档（D11 / 口径 2026-12-06）。
        logger.info(
            "通知跳过：事件 %s 为 0 级噪音，且没有群配置为收 0 级，只归档", event_id,
        )
        store.mark_pushed(conn, event_id)
        return True
    if qq_impl is None and mailer_impl is None and _qq_route()[0] != "none":
        # 1 级以上，但所有群的门槛都高于事件级别，邮件又没配置：没有任何通道
        # 能收。通道本身是配置过的（不是配置缺失），归档离开队列，否则每轮都
        # 会把这条重新查出来（第 16 条）。
        logger.info(
            "通知跳过：事件 %s（%d 级）没有任何通道要收，只归档", event_id, level,
        )
        store.mark_pushed(conn, event_id)
        return True

    if not _summary_points(analysis):
        # D0-2：推送必须能说清变了什么。没有 AI 省流就不发，绝不拿兜底文案顶上。
        logger.error("通知失败：事件 %s 的 analysis.summary_points 为空，无法说明变化", event_id)
        return False

    # 先看本轮卡片和前几轮已经送达的目标，按需生成正文。
    done_key = NOTIFY_DONE_PREFIX + event_id
    delivered = {} if dry_run else _load_delivered(conn, done_key)
    targets = getattr(qq_impl, "targets", None)
    pending_groups = tuple(group for group in targets or () if not delivered.get(f"QQ:{group}"))
    subject = text = mail_html = qq_text = ""
    if mail_enabled and not delivered.get("邮件") and (dry_run or mailer_impl is not None):
        subject, text, mail_html = render_mail(event, analysis)
    needs_qq = not delivered.get("QQ") if targets is None else bool(pending_groups)
    if qq_impl is not None and (dry_run or needs_qq):
        qq_text = render_qq(event, analysis)

    if dry_run:
        logger.info(
            "通知 dry-run：事件 %s（%d 级）邮件：%s；QQ：%s",
            event_id, level,
            subject if mail_enabled else "不发（0 级）",
            normalize.brief(qq_text, 200) if qq_impl is not None else "不发（没有群收这个级别）",
        )
        return True

    statuses: dict[str, str] = {}
    if not mail_enabled:
        statuses["邮件"] = SKIPPED
    elif delivered.get("邮件"):
        statuses["邮件"] = ALREADY
    else:
        statuses["邮件"] = _deliver(
            "邮件", mailer_impl,
            lambda: mailer_impl(subject, text, mail_html),  # type: ignore[misc]
            event_id, missing_hint=MAIL_MISSING_HINT,
        )
        if statuses["邮件"] in (SENT, PARTIAL):
            delivered["邮件"] = True
            _save_delivered(conn, done_key, delivered)

    # QQ 每个群按自己的最低级别收；qq_impl 为 None 表示没有群愿意收这个级别
    # （或通道没配置），跳过不算失败。旧链路「2 级起才发 QQ」是被 D4 作废的
    # 旧规则，不能带进新链路。
    if qq_impl is None:
        statuses["QQ"] = SKIPPED
    elif targets is None:
        # 注入的发送器 / webhook：没有群的概念，整条发一次（保持旧行为）。
        if delivered.get("QQ"):
            statuses["QQ"] = ALREADY
        else:
            statuses["QQ"] = _deliver(
                "QQ", qq_impl, lambda: qq_impl(qq_text),  # type: ignore[misc]
                event_id, missing_hint=QQ_MISSING_HINT,
            )
            if statuses["QQ"] in (SENT, PARTIAL):
                delivered["QQ"] = True
                _save_delivered(conn, done_key, delivered)
    else:
        # qqapi：按群记录送达。部分群失败时下一轮只补发没送到的群，已经收到的
        # 群不会重复刷屏（D30 / 第 1 条）。
        partial_sent: list[int] = []

        def _note_partial(exc: Exception) -> None:
            partial_sent.extend(getattr(exc, "sent_groups", ()) or ())

        if not pending_groups:
            statuses["QQ"] = ALREADY
        else:
            statuses["QQ"] = _deliver(
                "QQ", qq_impl,
                lambda: qq_impl(qq_text, groups=pending_groups),  # type: ignore[misc]
                event_id, missing_hint=QQ_MISSING_HINT, on_error=_note_partial,
            )
            for group in partial_sent:
                delivered[f"QQ:{group}"] = True
            if statuses["QQ"] == SENT:
                for group in pending_groups:
                    delivered[f"QQ:{group}"] = True
            if partial_sent or statuses["QQ"] == SENT:
                _save_delivered(conn, done_key, delivered)

    summary = "、".join(f"{name}={status}" for name, status in statuses.items())
    if FAILED in statuses.values():
        logger.error("通知失败：事件 %s（%d 级，%s）", event_id, level, summary)
        return False
    if MISCONFIGURED in statuses.values():
        # 配置写了一半不是「没配置」：该通道本轮没发出去，不能标已推送。
        # 否则修好配置后这条事件也不会补发（第 15 条）。已送达的通道有 delivered
        # 记录，下一轮只会补发缺的那一个，不会重复打扰。
        logger.error(
            "通知失败：事件 %s（%d 级，%s）有通道配置不完整，修好后会补发",
            event_id, level, summary,
        )
        return False
    if PARTIAL in statuses.values():
        # 部分目标没送到：已送达的记进 delivered，下一轮只补发剩下的，不会让
        # 已经收到的人重复收（D30 / 第 1 条）。
        logger.warning(
            "通知未完成：事件 %s（%d 级，%s）有部分目标未送达，下一轮只补发剩下的",
            event_id, level, summary,
        )
        return False
    if not any(status in (SENT, ALREADY) for status in statuses.values()):
        # D30：通道没配置 / 配置错都不算发送成功。没有任何通道真的送达时保持未推送，
        # 交给下一轮重试；只要有通道送达就标已推送，避免无界重发。
        logger.error(
            "通知失败：事件 %s（%d 级，%s）所有通道都未配置 / 没有送出任何内容",
            event_id, level, summary,
        )
        return False
    if SKIPPED in statuses.values():
        logger.warning(
            "通知已送达：事件 %s（%d 级，%s），未启用的通道不再重试",
            event_id, level, summary,
        )

    store.mark_pushed(conn, event_id)
    store.state_delete(conn, done_key)
    logger.info("通知成功：事件 %s（%d 级，%s）", event_id, level, summary)
    return True


def _send_mail(label: str, subject: str, text: str, mail_html: str, *,
               mailer: Mailer | None) -> str | None:
    """发一封纯邮件，返回投递状态；邮件未配置返回 None。

    label 只用来拼原有的日志文案（告警 / 日报）：配置缺失时的「跳过」前缀、
    _deliver 的「XX邮件」标签都与改造前逐字一致。
    """
    sender = mailer if mailer is not None else _default_mailer()
    if sender is None:
        logger.warning(
            "%s跳过：邮件未配置（需要 %s / %s / MAIL_FROM 或 SMTP_USER）",
            label, SMTP_HOST_ENV, MAIL_TO_ENV,
        )
        return None
    return _deliver(label + "邮件", sender,
                    lambda: sender(subject, text, mail_html),
                    "", missing_hint=MAIL_MISSING_HINT)


def alert(subject: str, text: str, *, mailer: Mailer | None = None) -> bool:
    """整体性故障告警（D18）；只发邮件，没配置邮件就记录并返回 False。"""
    subject = _text(subject).strip()
    text = _text(text).strip()
    if not subject or not text:
        logger.error("告警失败：subject / text 不能为空")
        return False

    body_html = _html_document(
        subject,
        "<pre style=\"white-space:pre-wrap;font-family:inherit\">"
        + html.escape(text)
        + "</pre>",
    )
    status = _send_mail("告警", subject, text, body_html, mailer=mailer)
    # 部分收件人被拒（PARTIAL）也算「已经尝试过告警」：其他收件人已经收到了，
    # 重试只会让他们每轮重复收同一封。只返回 SENT 会让调用方不记去重标记，
    # 下一轮对已收到的人再发一遍（B1）。被拒的地址本来就重试不了，日志已报出。
    return status in (SENT, PARTIAL)


def send_report(subject: str, text: str, mail_html: str, *,
                mailer: Mailer | None = None) -> bool:
    """日报 / 汇总类邮件（E-04）：正文自带排版，只发邮件。

    与 alert 的唯一区别：alert 把正文塞进 <pre>，日报要表格和配色，所以直接
    接收已经渲染好的 HTML。配置缺失跳过、失败重试 2 次、日志脱敏这些口径
    与 alert 完全一致，不另立一套。
    """
    subject = _text(subject).strip()
    text = _text(text).strip()
    mail_html = str(mail_html or "").strip()
    if not subject or not text or not mail_html:
        logger.error("日报发送失败：subject / text / html 不能为空")
        return False

    status = _send_mail("日报", subject, text, mail_html, mailer=mailer)
    return status == SENT


# ---------------------------------------------------------------- 投递与重试


def _load_delivered(conn: Any, key: str) -> dict[str, bool]:
    """读「哪些渠道已经送达」；坏数据当空处理，宁可重发一次也不能崩。"""
    raw = store.state_get(conn, key, "")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(name): bool(value) for name, value in data.items() if value}


def _save_delivered(conn: Any, key: str, delivered: dict[str, bool]) -> None:
    store.state_set(conn, key, json.dumps(delivered, ensure_ascii=False))


def _deliver(
    label: str,
    sender: Callable[..., Any] | None,
    action: Callable[[], Any],
    event_id: str,
    *,
    missing_hint: str,
    on_error: Callable[[Exception], None] | None = None,
) -> str:
    """调用一次发送实现；失败重试 2 次。返回 sent / skipped / failed。"""
    if sender is None:
        logger.warning(
            "%s跳过：未配置（%s）；事件 %s",
            label, missing_hint, event_id or "-",
        )
        return SKIPPED
    if not callable(sender):
        logger.error("%s发送失败：注入的发送器不可调用（事件 %s）", label, event_id or "-")
        return FAILED

    last_error = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = action()
            if result is False:
                # 兼容旧式发送器：返回 False 表示没发出去，也算失败（D30）。
                raise RuntimeError("发送器返回 False")
        except (MailConfigError, qqapi.QQApiConfigError) as exc:
            # 配置写了一半 / QQ_NOTIFY_* 写错：重试也不会成功，更不能当成
            # 「没配置」悄悄跳过。
            logger.error(
                "%s配置不完整（不会重试，也不是发送失败）：%s；事件 %s",
                label, _redact(str(exc)), event_id or "-",
            )
            return MISCONFIGURED
        except (MailPartialRefusal, qqapi.QQApiPartialError) as exc:
            # 部分收件人 / 部分群没送到：重试只会让已收到的人重复收，必须不重试。
            if on_error is not None:
                on_error(exc)
            logger.error(
                "%s部分目标未送达（不重试，避免其他目标重复收到）：%s；事件 %s",
                label, _redact(str(exc)), event_id or "-",
            )
            return PARTIAL
        except Exception as exc:  # noqa: BLE001 - 发送失败统一分类，日志脱敏
            last_error = _redact(f"{type(exc).__name__}: {exc}")
            if attempt < MAX_ATTEMPTS:
                delay = retry.delay_for(attempt, RETRY_DELAYS)
                logger.warning(
                    "%s第 %d 次发送失败（事件 %s）：%s；%.1f 秒后重试",
                    label, attempt, event_id or "-", normalize.brief(last_error, 200), delay,
                )
                time.sleep(delay)
                continue
        else:
            logger.info("%s已发送：事件 %s（尝试 %d 次）", label, event_id or "-", attempt)
            return SENT

    logger.error(
        "%s发送失败：事件 %s，尝试 %d 次，最后错误：%s",
        label, event_id or "-", MAX_ATTEMPTS, normalize.brief(last_error, 200),
    )
    return FAILED


def _load_analysis(event: dict[str, Any]) -> dict[str, Any] | None:
    try:
        analysis = json.loads(event.get("analysis_json") or "")
    except (TypeError, ValueError, RecursionError):
        return None
    return analysis if isinstance(analysis, dict) else None


# ---------------------------------------------------------------- 缺省实现


def _default_mailer() -> Mailer | None:
    """按环境变量构造真实 SMTP 发送器。

    返回 None = 这一项压根没配置（跳过，不算失败）；
    返回会抛 MailConfigError 的发送器 = 配置写了一半（缺项 / 端口错 / 凭据只配一半），
    必须报错而不是当成「没配置」——否则只要 QQ 正常，邮件会永久停发还没人发现。
    """
    settings, error = read_mail_settings()
    if settings is None:
        if error:
            def broken(subject: str, text: str, mail_html: str) -> None:
                raise MailConfigError(error)
            return broken
        return None

    def send(subject: str, text: str, mail_html: str) -> None:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = settings["sender"]
        message["To"] = ", ".join(settings["to"])
        message.set_content(text)
        message.add_alternative(mail_html, subtype="html")

        context = ssl.create_default_context()
        if settings["ssl"]:
            smtp = smtplib.SMTP_SSL(
                settings["host"], settings["port"],
                timeout=SMTP_TIMEOUT, context=context,
            )
        else:
            smtp = smtplib.SMTP(
                settings["host"], settings["port"], timeout=SMTP_TIMEOUT,
            )
        with smtp:
            if not settings["ssl"]:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
            if settings["user"]:
                smtp.login(settings["user"], settings["password"])
            refused = smtp.send_message(message)
        if refused:
            # smtplib 只把被拒的地址放进返回值，不抛异常；不看返回值就等于
            # 「整封记成功」，被拒的地址永远收不到、也不重试、不告警。
            detail = "、".join(sorted(str(address) for address in refused))
            raise MailPartialRefusal(detail)

    return send


def read_mail_settings() -> tuple[dict[str, Any] | None, str]:
    """读取 SMTP 配置，并区分「完全没配」与「配了一半」。

    返回 (settings, error)：
      - (dict, "")      配置完整；
      - (None, "")      一项都没配，这条通道本来就没启用；
      - (None, "原因")  缺项 / 端口写错 / 凭据只配一半，必须报错而不是静默跳过。
    """
    host = _env(SMTP_HOST_ENV)
    user = _env(SMTP_USER_ENV)
    password = _env(SMTP_PASS_ENV)
    # 生产（/opt/deepseek-webwatch/env）只有 SMTP_HOST / USER / PASS，没有单独收件人：
    # 老链路 docwatch 的口径就是「没配 MAIL_TO 就发给自己」。照搬这个口径，
    # 否则新链路一上线邮件就是「缺少 MAIL_TO」→ 通道不启用 → 静默不发。
    to = _split_addresses(_env(MAIL_TO_ENV)) or ([user] if user else [])
    sender = _env(MAIL_FROM_ENV) or user
    values = ((SMTP_HOST_ENV, host), (MAIL_TO_ENV, to), (MAIL_FROM_ENV, sender))
    if not any(value for _name, value in values):
        return None, ""
    missing = [name for name, value in values if not value]
    if missing:
        return None, "缺少 " + " / ".join(missing)
    if bool(user) != bool(password):
        return None, ("SMTP_USER 与 SMTP_PASS 必须同时配置（现在只配了 "
                      + ("SMTP_USER" if user else "SMTP_PASS") + "）")
    raw_port = _env(SMTP_PORT_ENV) or "465"
    try:
        port = int(raw_port)
    except ValueError:
        return None, "SMTP_PORT 不是数字：" + raw_port
    if not 1 <= port <= 65535:
        return None, "SMTP_PORT 超出 1~65535：" + raw_port
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "sender": sender,
        "to": to,
        "ssl": port == 465,
    }, ""


def _split_addresses(raw: str) -> list[str]:
    addresses: list[str] = []
    for item in raw.replace(";", ",").split(","):
        address = item.strip()
        if address and address not in addresses:
            addresses.append(address)
    return addresses


def _qq_route() -> tuple[str, str]:
    """QQ 通道决策：返回 (kind, url)，kind ∈ {"qqapi", "webhook", "none"}。

    上线自检（describe）与真实发送（_default_qq）共用这一份优先级：
    qqapi（统一 HTTP 接口）→ HTTP webhook → 不启用。
    """
    if config.parse_env_flag(_env(qqapi.ENABLED_ENV)):
        return "qqapi", _env(qqapi.URL_ENV) or qqapi.DEFAULT_URL
    url = _env(QQ_WEBHOOK_ENV)
    if url:
        return "webhook", url
    return "none", ""


def describe_qq_channel() -> tuple[bool, str]:
    """QQ 通道当前会用哪条路、配置是否完整；只读环境变量，不发任何请求。

    返回 (是否就绪, 说明)。「未配置」不是错误（按设计该通道不启用），
    但上线前必须能一眼看到它到底会不会真的发出去。
    """
    kind, _url = _qq_route()
    if kind == "qqapi":
        settings, error = qqapi.read_settings()
        if settings is None:
            return False, "QQ API 配置不完整：" + (error or "QQAPI 配置为空")
        return True, ("QQ API " + qqapi.display_url(settings.url)
                      + "，" + str(len(settings.groups)) + " 个群")
    if kind == "webhook":
        return True, "HTTP webhook（未配 QQ API）"
    return False, "未配置 QQ API / webhook（该通道不启用）"


def _default_qq(level: int | None = None) -> QqSender | None:
    """按优先级选 QQ 通道：qqapi → HTTP webhook → 不启用。

    level 是事件级别：qqapi 只挑「最低级别 <= level」的群发；一个群都
    不够级别时返回 None（这个级别本来就不该进这些群，不是配置错）。
    webhook 没有群的概念，照旧整条发出去。

    选了某个通道却配错 / 连不上时必须报出来（D30），不能悄悄退回下一个通道，
    也不能当成「没配置」。
    """
    kind, url = _qq_route()
    if kind == "qqapi":
        settings, error = qqapi.read_settings()
        if settings is None:
            reason = error or "QQAPI 配置为空"
            logger.warning("QQ 播报：QQ API 配置不完整（%s），将按配置错误上报", reason)

            def broken_qqapi(text: str) -> None:
                raise qqapi.QQApiConfigError(reason)

            return broken_qqapi
        if level is not None and not qqapi.groups_for_level(settings, level):
            logger.info(
                "QQ 播报跳过：%d 个群里没有配置为收 %d 级事件（%s）",
                len(settings.groups), level, qqapi.display_url(settings.url),
            )
            return None
        logger.debug(
            "QQ 播报：qqapi %s，%d 个群",
            qqapi.display_url(settings.url), len(settings.groups),
        )
        return qqapi.LevelAwareSender(settings, level)
    if kind == "webhook":
        return lambda text: _post_webhook(url, text)
    return None


def _post_webhook(url: str, text: str) -> None:
    """向 QQ_WEBHOOK POST `{"text": ...}`；非 2xx 一律抛错交给重试。"""
    _validate_webhook_url(url)
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST", headers=net.json_headers())
    try:
        with net.OPENER.open(request, timeout=WEBHOOK_TIMEOUT) as response:
            status = int(getattr(response, "status", 0) or 0)
            response.read(WEBHOOK_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        exc.close()
    if not 200 <= status < 300:
        raise RuntimeError(f"QQ webhook 返回 HTTP {status}")


def _validate_webhook_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError("QQ_WEBHOOK 必须是 http:// 或 https://")
    if not parts.hostname:
        raise ValueError("QQ_WEBHOOK 缺少主机名")
    if parts.username or parts.password:
        raise ValueError("QQ_WEBHOOK 不允许包含账号密码")
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise ValueError("QQ_WEBHOOK 含控制字符")
    if parts.scheme == "http" and not net.is_loopback(parts.hostname):
        raise ValueError("QQ_WEBHOOK 使用 http 时只允许本机地址（127.0.0.1 / ::1 / localhost）")


# ---------------------------------------------------------------- 小工具


def _source_label(value: object) -> str:
    return config.source_label(_text(value).strip())


def _format_time(value: object) -> str:
    raw = _text(value).strip()
    if not raw:
        return ""
    parsed = store.parse_iso(raw)
    if parsed is None:
        return raw[:40]
    return parsed.strftime("%Y-%m-%d %H:%M")


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _clip(text: str, limit: int) -> str:
    text = normalize.squash_ws(_text(text))
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _clip_lines(text: str, limit: int) -> str:
    """按行压缩空白再截断：行内多余空白折掉，行与行之间的换行保留。

    不能复用 _clip：它把换行也当空白折叠，QQ 卡片里一条事件会糊成一大段。
    截断优先落在整行边界上，不留半行。
    """
    lines = [normalize.squash_ws(line) for line in str(text or "").splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    body = "\n".join(lines)
    if len(body) <= limit:
        return body
    cut = body[: max(0, limit - 1)]
    if "\n" in cut:
        cut = cut.rsplit("\n", 1)[0]
    return cut + "…"


def _redact(text: str) -> str:
    """异常文本可能带出凭据 / webhook 地址；日志里一律抹掉。"""
    for name in (SMTP_PASS_ENV, QQ_WEBHOOK_ENV, qqapi.TOKEN_ENV):
        secret = _env(name)
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text
