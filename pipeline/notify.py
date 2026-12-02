"""唯一的通知出口：邮件 + QQ（口径 D3 / D9 / D11 / D18 / D30）。

规则：
    - 只通知**已上站**（`published=1`）的事件：AI 判完、上站后立刻发（D9）。
    - 0 级噪音照常上站归档，但**不推送**，直接返回 True（D11）。
    - 1 级及以上都是**邮件 + QQ**（D11）。旧链路的 `QQ_NOTIFY_MIN_LEVEL=2` 属
      D4 已作废的旧规则，不带进新链路。
    - 通道没配置算「跳过」不是「失败」：只要有通道真的送达就写 `pushed=1`，
      否则每轮都会重发同一封邮件；全部通道都没配置才保持未推送并返回 False。
      发送失败一律返回 False，留给推送巡检重试（D30 不许静默降级）。
    - 不存在「改判通知」：规则初判只在内部，用户看到的第一个版本就是终审结果（D1/D3）。

环境变量（缺省实现用；测试必须注入假 mailer / qq）：
    SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASS / MAIL_FROM / MAIL_TO
        - SMTP_HOST、MAIL_TO、(MAIL_FROM 或 SMTP_USER) 三者齐全才算配置完成；
        - SMTP_PORT 默认 465（SSL），其它端口走 STARTTLS；
        - SMTP_USER 与 SMTP_PASS 要么都配（登录），要么都不配（本机中继）。
    QQ_WEBHOOK
        - 一个接收 `{"text": "..."}` 的 HTTP(S) 地址；没配就跳过 QQ。
        - 真实 webhook 的报文格式属于部署配置，待在服务器环境确认。

"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from typing import Any, Callable

from . import config, levels, store

logger = logging.getLogger(__name__)

# 首次尝试 + 最多 2 次重试（与 publish.py 保持一致）。
MAX_ATTEMPTS = 3
# 第 1 / 2 次失败后的等待秒数；测试可整体替换成 (0, 0)。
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
    sections = _sections(data)
    evidence = _evidence(data)
    source = _source_label(event.get("source"))
    happened = _format_time(event.get("created_at"))
    impact = _text(data.get("impact")).strip()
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

    if impact:
        lines += ["", "【影响】", impact]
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
        impact=impact,
        advice=advice,
        evidence=evidence,
    ))


def render_qq(event: dict[str, Any], analysis: dict[str, Any]) -> str:
    """QQ 群播报文本：级别 + 标题 + 省流 + 影响。

    只做摘要，不塞详细分析；完整内容以邮件和站点为准。超长影响会显式标注截断，
    不做无痕裁剪。
    """
    data = analysis if isinstance(analysis, dict) else {}
    level = _analysis_level(data, event)
    label = levels.LEVEL_LABEL[level]
    points = _summary_points(data)
    headline = points[0] if points else "检测到变化"

    lines = [f"【{config.SITE_NAME}｜{level} 级 {label}】{headline}"]
    source = _source_label(event.get("source"))
    happened = _format_time(event.get("created_at"))
    lines.append(f"来源：{source} · {happened}" if happened else f"来源：{source}")
    # 第一条已经在标题里，后面从第 2 条开始列，避免同一条省流出现两次。
    lines.extend(
        f"{index}. {point}" for index, point in enumerate(points[1:], 2)
    )
    impact = _text(data.get("impact")).strip()
    if impact:
        if len(impact) > 600:
            impact = impact[:600] + "…（完整影响见邮件）"
        lines.append("影响：" + impact)
    return "\n".join(lines)


def _analysis_level(analysis: dict[str, Any], event: dict[str, Any]) -> int:
    """最终级别优先取 AI 终审，缺失 / 非法时才回退事件行；都非法按 0 显示。"""
    level = _final_level(analysis, event)
    return 0 if level is None else level


def _final_level(analysis: dict[str, Any], event: dict[str, Any]) -> int | None:
    """AI 终审级别优先；非法时回退事件行；两处都非法返回 None，由调用方报错。"""
    raw = analysis.get("level")
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 3:
        return raw
    return _event_level(event)


def _event_level(event: dict[str, Any]) -> int | None:
    raw = event.get("level")
    if isinstance(raw, bool):
        return None
    try:
        level = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return level if 0 <= level <= 3 else None


def _flag(value: object) -> int:
    """SQLite 的 0/1 标记；损坏值按 0 处理，不让单条坏数据打断通知。"""
    try:
        return int(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _summary_points(analysis: dict[str, Any]) -> list[str]:
    return [
        item.strip()
        for item in _as_list(analysis.get("summary_points"))
        if isinstance(item, str) and item.strip()
    ]


def _sections(analysis: dict[str, Any]) -> list[tuple[str, str]]:
    block = analysis.get("analysis")
    raw = block.get("sections") if isinstance(block, dict) else None
    sections: list[tuple[str, str]] = []
    for item in _as_list(raw):
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title")).strip() or "详细分析"
        body = _text(item.get("text")).strip()
        if body:
            sections.append((title, body))
    return sections


def _evidence(analysis: dict[str, Any]) -> list[dict[str, str]]:
    raw = analysis.get("evidence")
    evidence: list[dict[str, str]] = []
    for item in _as_list(raw):
        if not isinstance(item, dict):
            continue
        claim = _text(item.get("claim")).strip()
        quote = _text(item.get("quote")).strip()
        locator = _text(item.get("locator")).strip()
        if claim or quote or locator:
            evidence.append({"claim": claim, "quote": quote, "locator": locator})
    return evidence


def _mail_body_html(
    *,
    level: int,
    label: str,
    source: str,
    happened: str,
    headline: str,
    points: list[str],
    sections: list[tuple[str, str]],
    impact: str,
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
            for paragraph in _paragraphs(body):
                parts.append(f"<p>{esc(paragraph)}</p>")
    if impact:
        parts.append(f"<h3>影响</h3><p>{esc(impact)}</p>")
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


def _paragraphs(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]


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

    analysis = _load_analysis(event)
    if analysis is None:
        if _event_level(event) == levels.LEVEL_NOISE:
            # 0 级本来就不推送；没有可用的 AI 解读也不影响「归档即可」的结论。
            logger.warning("通知跳过：事件 %s 为 0 级噪音，但 analysis_json 不可用", event_id)
            return True
        logger.error("通知失败：事件 %s 的 analysis_json 缺失或不是 JSON 对象", event_id)
        return False

    # 推送门槛以 AI 终审级别为准，与 publish.build_payload / render_mail 保持一致：
    # 事件行的 level 可能还是规则初判或历史值，不能拿它决定「0 级不推 / 2 级发 QQ」。
    level = _final_level(analysis, event)
    if level is None:
        logger.error(
            "通知失败：事件 %s 的级别不合法：analysis=%r，event=%r",
            event_id, analysis.get("level"), event.get("level"),
        )
        return False
    if level == levels.LEVEL_NOISE:
        # D11：0 级照常上站归档，不推送。
        logger.info("通知跳过：事件 %s 为 0 级噪音，按 D11 只归档不推送", event_id)
        return True

    if not _summary_points(analysis):
        # D0-2：推送必须能说清变了什么。没有 AI 省流就不发，绝不拿兜底文案顶上。
        logger.error("通知失败：事件 %s 的 analysis.summary_points 为空，无法说明变化", event_id)
        return False

    subject, text, mail_html = render_mail(event, analysis)
    qq_text = render_qq(event, analysis)

    if dry_run:
        logger.info(
            "通知 dry-run：事件 %s（%d 级）邮件标题：%s；QQ 内容：%s",
            event_id, level, subject, _brief(qq_text),
        )
        return True

    # 渠道级已送达记录：一个渠道挂掉时，另一个渠道不能每轮跟着重发（D30）。
    done_key = NOTIFY_DONE_PREFIX + event_id
    delivered = _load_delivered(conn, done_key)
    statuses: dict[str, str] = {}

    mailer_impl = mailer if mailer is not None else _default_mailer()
    if delivered.get("邮件"):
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

    # D11：1 级及以上都播报 QQ 群（0 级在上面已经返回）。旧链路「2 级起才发 QQ」
    # 是被 D4 作废的旧规则，不能带进新链路。
    qq_impl = qq if qq is not None else _default_qq()
    if delivered.get("QQ"):
        statuses["QQ"] = ALREADY
    else:
        statuses["QQ"] = _deliver(
            "QQ", qq_impl, lambda: qq_impl(qq_text),  # type: ignore[misc]
            event_id, missing_hint="QQ_WEBHOOK",
        )
        if statuses["QQ"] in (SENT, PARTIAL):
            delivered["QQ"] = True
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
    if not any(status in (SENT, ALREADY, PARTIAL) for status in statuses.values()):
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


def alert(subject: str, text: str, *, mailer: Mailer | None = None) -> bool:
    """整体性故障告警（D18）；只发邮件，没配置邮件就记录并返回 False。"""
    subject = _text(subject).strip()
    text = _text(text).strip()
    if not subject or not text:
        logger.error("告警失败：subject / text 不能为空")
        return False

    sender = mailer if mailer is not None else _default_mailer()
    if sender is None:
        logger.warning(
            "告警跳过：邮件未配置（需要 %s / %s / MAIL_FROM 或 SMTP_USER）",
            SMTP_HOST_ENV, MAIL_TO_ENV,
        )
        return False

    body_html = _html_document(
        subject,
        "<pre style=\"white-space:pre-wrap;font-family:inherit\">"
        + html.escape(text)
        + "</pre>",
    )
    status = _deliver("告警邮件", sender, lambda: sender(subject, text, body_html),
                      "", missing_hint=MAIL_MISSING_HINT)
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
        except MailConfigError as exc:
            # 配置写了一半：重试也不会成功，更不能当成「没配置」悄悄跳过。
            logger.error(
                "%s配置不完整（不会重试，也不是发送失败）：%s；事件 %s",
                label, _redact(str(exc)), event_id or "-",
            )
            return MISCONFIGURED
        except MailPartialRefusal as exc:
            # 部分地址被拒：重试只会让已收到的人再收一遍，必须不重试、单独报错。
            logger.error(
                "%s部分收件人被拒（不重试，避免其他人重复收信）：%s；事件 %s",
                label, _redact(str(exc)), event_id or "-",
            )
            return PARTIAL
        except Exception as exc:  # noqa: BLE001 - 发送失败统一分类，日志脱敏
            last_error = _redact(f"{type(exc).__name__}: {exc}")
            if attempt < MAX_ATTEMPTS:
                delay = RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)]
                logger.warning(
                    "%s第 %d 次发送失败（事件 %s）：%s；%.1f 秒后重试",
                    label, attempt, event_id or "-", _brief(last_error), delay,
                )
                time.sleep(delay)
                continue
        else:
            logger.info("%s已发送：事件 %s（尝试 %d 次）", label, event_id or "-", attempt)
            return SENT

    logger.error(
        "%s发送失败：事件 %s，尝试 %d 次，最后错误：%s",
        label, event_id or "-", MAX_ATTEMPTS, _brief(last_error),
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
    settings, error = _read_mail_settings()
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


def _mail_settings() -> dict[str, Any] | None:
    """读取并校验 SMTP 配置；不完整返回 None（兼容旧调用，不区分原因）。"""
    settings, _error = _read_mail_settings()
    return settings


def _read_mail_settings() -> tuple[dict[str, Any] | None, str]:
    """读取 SMTP 配置，并区分「完全没配」与「配了一半」。

    返回 (settings, error)：
      - (dict, "")      配置完整；
      - (None, "")      一项都没配，这条通道本来就没启用；
      - (None, "原因")  缺项 / 端口写错 / 凭据只配一半，必须报错而不是静默跳过。
    """
    host = _env(SMTP_HOST_ENV)
    to = _split_addresses(_env(MAIL_TO_ENV))
    user = _env(SMTP_USER_ENV)
    password = _env(SMTP_PASS_ENV)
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


def _default_qq() -> QqSender | None:
    url = _env(QQ_WEBHOOK_ENV)
    if not url:
        return None
    return lambda text: _post_webhook(url, text)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """webhook 不跟随重定向：避免把消息内容带到未配置的主机。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect())


def _post_webhook(url: str, text: str) -> None:
    """向 QQ_WEBHOOK POST `{"text": ...}`；非 2xx 一律抛错交给重试。"""
    _validate_webhook_url(url)
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": "deepseek-watch-pipeline/2.0",
        },
    )
    try:
        with _OPENER.open(request, timeout=WEBHOOK_TIMEOUT) as response:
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
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise ValueError("QQ_WEBHOOK 使用 http 时只允许本机地址（127.0.0.1 / ::1 / localhost）")


def _is_loopback(host: str) -> bool:
    host = host.lower()
    return host in ("localhost", "127.0.0.1", "::1")


# ---------------------------------------------------------------- 小工具


def _source_label(value: object) -> str:
    source = _text(value).strip()
    return config.SOURCE_LABEL.get(source, source or "未知来源")


def _format_time(value: object) -> str:
    raw = _text(value).strip()
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:40]
    return parsed.strftime("%Y-%m-%d %H:%M")


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _clip(text: str, limit: int) -> str:
    text = _squash(_text(text))
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _squash(value: object) -> str:
    return " ".join(str(value or "").split())


def _brief(value: object, limit: int = 200) -> str:
    text = _squash(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _redact(text: str) -> str:
    """异常文本可能带出凭据 / webhook 地址；日志里一律抹掉。"""
    for name in (SMTP_PASS_ENV, QQ_WEBHOOK_ENV):
        secret = _env(name)
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text
