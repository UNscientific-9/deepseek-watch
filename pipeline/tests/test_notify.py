"""pipeline.notify 自测：0 级不推、1 级起邮件+QQ、失败重试、配置缺失。

这些用例保护的是 D30 / D11 / D3 在通知出口不被破坏：
  - 没上站的事件绝不通知；0 级只归档不推送；
  - 1 级只发邮件，2 级才发 QQ（沿用 watchsite/qq.py 的 min_level=2）；
  - 任何通道失败都不写 pushed，并重试 2 次；配置缺失与发送失败能在日志里区分；

所有发送都走注入的假 mailer / 假 qq；只有两个 webhook 用例连 127.0.0.1 假服务器，
不连真实 SMTP / QQ / 外网。
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

from pipeline import notify, store

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"
EVENT_ID = "docs:job-42"
PRICING = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"

# 测试期间把所有真实通知配置清空：哪怕宿主环境里恰好配了 SMTP / webhook，
# 也不会在单测里真的发信。
CLEAN_ENV = {
    "SMTP_HOST": "",
    "SMTP_PORT": "",
    "SMTP_USER": "",
    "SMTP_PASS": "",
    "MAIL_FROM": "",
    "MAIL_TO": "",
    "QQ_WEBHOOK": "",
}


def make_event(**overrides) -> dict:
    event = {
        "id": EVENT_ID,
        "source": "docs",
        "kind": "page_text",
        "level": 2,
        "title": "规则直出标题",
        "summary": "规则直出摘要",
        "created_at": "2024-01-02T03:04:05+08:00",
    }
    event.update(overrides)
    return event


def make_analysis(*, level: int = 2, **overrides) -> dict:
    answer = {
        "level": level,
        "summary_points": [
            "输入价格从每百万 1 元上调到 2 元",
            "缓存命中价格保持不变",
        ],
        "analysis": {
            "sections": [{
                "title": "价格",
                "text": "输入价格从 1 元上调到 2 元。\n\n缓存命中价格未变。",
            }],
        },
        "impact": "调用成本上升",
        "advice": "按新价格重新评估预算",
        "evidence": [{
            "claim": "输入价格上调",
            "quote": "输入价格 2 元/百万 tokens",
            "locator": f"signal:0 page:{PRICING} 第 12 行",
        }],
        "no_change_check": {
            "answer": "本轮有变化，价格页输入价格上调。",
            "basis": [f"signal:0 page:{PRICING} 第 12 行"],
        },
        "major_topic": {"hit": False, "kind": "none", "why": "不涉及"},
    }
    answer.update(overrides)
    return answer


class FakeMailer:
    """记录每次发送；fail_times 表示前 N 次抛错，fail_when 可按标题选择失败。"""

    def __init__(self, *, fail_times: int = 0, fail_when=None) -> None:
        self.calls: list[dict] = []
        self.fail_times = fail_times
        self.fail_when = fail_when

    def __call__(self, subject: str, text: str, html: str) -> None:
        self.calls.append({"subject": subject, "text": text, "html": html})
        failed = len(self.calls) <= self.fail_times
        if self.fail_when is not None and self.fail_when(subject):
            failed = True
        if failed:
            raise RuntimeError("smtp boom")


class FakeQQ:
    def __init__(self, *, fail_times: int = 0) -> None:
        self.calls: list[str] = []
        self.fail_times = fail_times

    def __call__(self, text: str) -> None:
        self.calls.append(text)
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("qq boom")


class RenderMailTests(unittest.TestCase):
    def test_mail_states_summary_analysis_impact_advice_and_evidence(self) -> None:
        analysis = make_analysis()
        subject, text, body = notify.render_mail(make_event(), analysis)

        for point in analysis["summary_points"]:
            self.assertIn(point, text)
            self.assertIn(point, body)
        self.assertIn("价格", text)
        self.assertIn("输入价格从 1 元上调到 2 元。", text)
        self.assertIn("调用成本上升", text)
        self.assertIn("按新价格重新评估预算", text)
        # 逐字引文 + 位置必须进邮件（D35 / D0-2）。
        self.assertIn("输入价格 2 元/百万 tokens", text)
        self.assertIn(f"signal:0 page:{PRICING} 第 12 行", text)
        self.assertIn("输入价格从每百万 1 元上调到 2 元", subject)
        self.assertIn("2 级", subject)
        # D1 / D5：对外邮件只能用 AI 终审内容，不能把规则直出的 title / summary 带出去。
        self.assertNotIn("规则直出标题", text)
        self.assertNotIn("规则直出摘要", text)

    def test_html_escapes_ai_text_but_plain_text_keeps_it_verbatim(self) -> None:
        analysis = make_analysis(summary_points=["<script>alert(1)</script>价格变化"])
        _, text, body = notify.render_mail(make_event(), analysis)

        self.assertIn("<script>alert(1)</script>价格变化", text)
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)

    def test_mail_does_not_include_local_paths_or_secrets(self) -> None:
        secret = "smtp-secret-should-not-appear"
        with mock.patch.dict(os.environ, {"SMTP_PASS": secret}):
            subject, text, body = notify.render_mail(make_event(), make_analysis())

        for output in (subject, text, body):
            self.assertNotIn(secret, output)
            self.assertNotIn("/home/", output)
            self.assertNotIn("C:\\", output)


class NotifyEventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "test.db")
        self.enterContext(mock.patch.object(notify, "RETRY_DELAYS", (0, 0)))
        self.enterContext(mock.patch.dict(os.environ, CLEAN_ENV, clear=False))

    def tearDown(self) -> None:
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def add_event(self, *, level: int = 2, analysis: dict | None = None,
                  published: bool = True) -> None:
        store.upsert_event(self.db, {
            "id": EVENT_ID,
            "source": "docs",
            "kind": "page_text",
            "level": level,
            "title": "规则直出标题",
            "summary": "规则直出摘要",
        })
        answer = analysis if analysis is not None else make_analysis(level=level)
        store.set_analysis(self.db, EVENT_ID, answer, level)
        if published:
            store.mark_published(self.db, EVENT_ID)

    def pushed(self) -> int:
        return int(store.get_event(self.db, EVENT_ID)["pushed"])

    def test_zero_level_is_archived_but_not_pushed(self) -> None:
        self.add_event(level=0)
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="INFO") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertTrue(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertEqual(self.pushed(), 0)
        output = "\n".join(logs.output)
        self.assertIn("0 级", output)
        self.assertIn("不推送", output)

    def test_level_one_sends_mail_and_qq(self) -> None:
        """D11：1 级及以上都推送（邮件 + QQ）；旧链路「2 级起才发 QQ」已被 D4 作废。"""
        self.add_event(level=1)
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="INFO"):
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertTrue(ok)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(qq.calls), 1)
        self.assertIn("1 级", qq.calls[0])
        self.assertEqual(self.pushed(), 1)
        self.assertEqual(store.list_undelivered(self.db), [])
        self.assertIn("输入价格从每百万 1 元上调到 2 元", mailer.calls[0]["text"])

    def test_level_two_sends_mail_and_qq(self) -> None:
        self.add_event(level=2)
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="INFO"):
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertTrue(ok)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(qq.calls), 1)
        self.assertEqual(self.pushed(), 1)
        self.assertIn("输入价格从每百万 1 元上调到 2 元", qq.calls[0])
        self.assertIn("影响：调用成本上升", qq.calls[0])
        self.assertIn("2 级", qq.calls[0])

    def test_push_gate_uses_ai_final_level_not_stale_event_row(self) -> None:
        """事件行 level 可能落后于 AI 终审；推送门槛必须和 publish / render 一样以 analysis 为准。"""
        self.add_event(level=0, analysis=make_analysis(level=2))
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="INFO"):
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertTrue(ok)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(qq.calls), 1)
        self.assertEqual(self.pushed(), 1)

    def test_noise_final_level_is_not_pushed_even_if_event_row_is_higher(self) -> None:
        """AI 把 2 级降到 0 级后，事件行即便还是 2 级也不能推送（D11）。"""
        self.add_event(level=2, analysis=make_analysis(level=0))
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="INFO") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertTrue(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertEqual(self.pushed(), 0)
        self.assertIn("0 级", "\n".join(logs.output))

    def test_invalid_levels_are_rejected_not_treated_as_noise(self) -> None:
        """两处级别都坏掉时必须报错，不能悄悄当成 0 级噪音跳过（D0-1）。"""
        self.add_event(level=9, analysis=make_analysis(level=9))
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertFalse(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertEqual(self.pushed(), 0)
        self.assertIn("级别不合法", "\n".join(logs.output))

    def test_unpublished_event_is_not_notified(self) -> None:
        self.add_event(level=2, published=False)
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertFalse(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertEqual(self.pushed(), 0)
        self.assertIn("上站", "\n".join(logs.output))

    def test_missing_event_returns_false_without_sending(self) -> None:
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(self.db, "missing", mailer=mailer, qq=qq)

        self.assertFalse(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertIn("不存在", "\n".join(logs.output))

    def test_mail_failure_is_retried_and_never_marks_pushed(self) -> None:
        self.add_event(level=1)
        mailer, qq = FakeMailer(fail_times=3), FakeQQ()
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertFalse(ok)
        self.assertEqual(len(mailer.calls), 3)
        self.assertEqual(self.pushed(), 0)
        self.assertIn("尝试 3 次", "\n".join(logs.output))
        self.assertEqual(len(store.list_undelivered(self.db)), 1)

    def test_qq_failure_does_not_mark_pushed_even_if_mail_succeeded(self) -> None:
        self.add_event(level=2)
        mailer, qq = FakeMailer(), FakeQQ(fail_times=3)
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertFalse(ok)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(qq.calls), 3)
        self.assertEqual(self.pushed(), 0)
        self.assertIn("QQ", "\n".join(logs.output))

    def test_half_configured_mail_blocks_pushed_even_if_qq_succeeded(self) -> None:
        """第 15 条：邮件配置写了一半时，QQ 送达也不能把事件标成已推送。

        否则修好配置后邮件永远不会补发；QQ 有 delivered 记录，下一轮不会重复发。
        """
        self.add_event(level=1)

        def broken_mailer(subject: str, text: str, html: str) -> None:
            raise notify.MailConfigError("缺少 SMTP_PASS")

        qq = FakeQQ()
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=broken_mailer, qq=qq)

        self.assertFalse(ok)
        self.assertEqual(len(qq.calls), 1)
        self.assertEqual(self.pushed(), 0)
        self.assertEqual(len(store.list_undelivered(self.db)), 1)
        self.assertIn("配置不完整", "\n".join(logs.output))

        # 修好配置后下一轮补发邮件；QQ 已经送达，不能跟着重发。
        mailer = FakeMailer()
        with self.assertLogs("pipeline.notify", level="INFO"):
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertTrue(ok)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(qq.calls), 1, "QQ 已送达，不能跟着邮件重试再发一遍")
        self.assertEqual(self.pushed(), 1)
        self.assertEqual(store.list_undelivered(self.db), [])

    def test_all_channels_missing_is_not_marked_pushed(self) -> None:
        """所有通道都没配置等于什么都没送出，不能标已推送（配好之后仍要补发）。"""
        self.add_event(level=1)
        with self.assertLogs("pipeline.notify", level="WARNING") as logs:
            ok = notify.notify_event(self.db, EVENT_ID)

        self.assertFalse(ok)
        self.assertEqual(self.pushed(), 0)
        output = "\n".join(logs.output)
        self.assertIn("未配置", output)
        self.assertIn("所有通道都未配置", output)
        self.assertNotIn("尝试 3 次", output)

    def test_missing_channel_does_not_block_pushed(self) -> None:
        """一个通道送达、另一个没配置：照常标已推送，否则每轮都会重发同一封邮件。"""
        self.add_event(level=1)
        mailer = FakeMailer()
        with self.assertLogs("pipeline.notify", level="INFO") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer)

        self.assertTrue(ok)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(self.pushed(), 1)
        self.assertEqual(store.list_undelivered(self.db), [])
        self.assertIn("通知已送达", "\n".join(logs.output))

        # 再跑一轮：不再重复发信。
        self.assertTrue(notify.notify_event(self.db, EVENT_ID, mailer=mailer))
        self.assertEqual(len(mailer.calls), 1)

    def test_mailer_returning_false_is_treated_as_failure(self) -> None:
        """旧式发送器用返回值表示失败，不能被当成已发送（D30）。"""
        self.add_event(level=1)
        calls: list[str] = []

        def mailer(subject: str, text: str, html: str) -> bool:
            calls.append(subject)
            return False

        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(
                self.db, EVENT_ID, mailer=mailer, qq=FakeQQ())

        self.assertFalse(ok)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.pushed(), 0)
        self.assertIn("发送器返回 False", "\n".join(logs.output))

    def test_dry_run_sends_nothing_and_marks_nothing(self) -> None:
        self.add_event(level=2)
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="INFO") as logs:
            ok = notify.notify_event(
                self.db, EVENT_ID, mailer=mailer, qq=qq, dry_run=True)

        self.assertTrue(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertEqual(self.pushed(), 0)
        output = "\n".join(logs.output)
        self.assertIn("dry-run", output)
        self.assertIn("输入价格从每百万 1 元上调到 2 元", output)

    def test_already_pushed_event_is_idempotent(self) -> None:
        self.add_event(level=2)
        store.mark_pushed(self.db, EVENT_ID)
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="INFO") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertTrue(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertIn("已经推送过", "\n".join(logs.output))

    def test_invalid_analysis_json_is_rejected_before_sending(self) -> None:
        self.add_event(level=2)
        self.db.execute(
            "UPDATE events SET analysis_json = ? WHERE id = ?", ("not-json", EVENT_ID))
        self.db.commit()
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertFalse(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertEqual(self.pushed(), 0)
        self.assertIn("analysis_json", "\n".join(logs.output))

    def test_empty_summary_points_are_not_pushed(self) -> None:
        self.add_event(level=2, analysis=make_analysis(level=2, summary_points=[]))
        mailer, qq = FakeMailer(), FakeQQ()
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

        self.assertFalse(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertEqual(self.pushed(), 0)
        self.assertIn("summary_points", "\n".join(logs.output))

    def test_secret_from_exception_is_redacted_in_logs(self) -> None:
        self.add_event(level=1)
        secret = "super-secret-smtp-password"

        def boom(subject: str, text: str, body: str) -> None:
            raise RuntimeError("auth failed: " + secret)

        with mock.patch.dict(os.environ, {"SMTP_PASS": secret}):
            with self.assertLogs("pipeline.notify", level="ERROR") as logs:
                ok = notify.notify_event(self.db, EVENT_ID, mailer=boom)

        self.assertFalse(ok)
        output = "\n".join(logs.output)
        self.assertNotIn(secret, output)
        self.assertIn("[REDACTED]", output)

    def test_webhook_url_from_exception_is_redacted_in_logs(self) -> None:
        self.add_event(level=2)
        webhook = "https://qq.example.test/hook?token=super-secret"

        def boom(text: str) -> None:
            raise RuntimeError("post failed: " + webhook)

        with mock.patch.dict(os.environ, {"QQ_WEBHOOK": webhook}):
            with self.assertLogs("pipeline.notify", level="ERROR") as logs:
                ok = notify.notify_event(
                    self.db, EVENT_ID, mailer=FakeMailer(), qq=boom)

        self.assertFalse(ok)
        self.assertEqual(self.pushed(), 0)
        output = "\n".join(logs.output)
        self.assertNotIn(webhook, output)
        self.assertIn("[REDACTED]", output)

    def test_default_webhook_receives_the_qq_text(self) -> None:
        server = _WebhookServer()
        self.addCleanup(server.close)
        self.add_event(level=2)
        mailer = FakeMailer()
        with mock.patch.dict(os.environ, {"QQ_WEBHOOK": server.url}):
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer)

        self.assertTrue(ok)
        self.assertEqual(len(server.received), 1)
        self.assertIn("输入价格从每百万 1 元上调到 2 元", server.received[0]["text"])
        self.assertEqual(self.pushed(), 1)

    def test_default_webhook_non_2xx_is_retried_and_not_marked(self) -> None:
        server = _WebhookServer(status=500)
        self.addCleanup(server.close)
        self.add_event(level=2)
        mailer = FakeMailer()
        with mock.patch.dict(os.environ, {"QQ_WEBHOOK": server.url}):
            with self.assertLogs("pipeline.notify", level="ERROR") as logs:
                ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer)

        self.assertFalse(ok)
        self.assertEqual(len(server.received), 3)
        self.assertEqual(self.pushed(), 0)
        self.assertIn("HTTP 500", "\n".join(logs.output))


class MailSettingsTests(unittest.TestCase):
    def test_config_is_incomplete_without_host_recipient_or_sender(self) -> None:
        with mock.patch.dict(os.environ, CLEAN_ENV, clear=False):
            self.assertIsNone(notify._mail_settings())
        with mock.patch.dict(os.environ, {
            **CLEAN_ENV,
            "SMTP_HOST": "smtp.example.test", "MAIL_TO": "to@example.test",
        }):
            self.assertIsNone(notify._mail_settings())
        with mock.patch.dict(os.environ, {
            **CLEAN_ENV,
            "SMTP_HOST": "smtp.example.test",
            "MAIL_TO": "to@example.test",
            "MAIL_FROM": "from@example.test",
        }):
            settings = notify._mail_settings()
        self.assertIsNotNone(settings)
        self.assertEqual(settings["to"], ["to@example.test"])
        self.assertEqual(settings["sender"], "from@example.test")

    def test_half_credentials_are_treated_as_missing(self) -> None:
        with mock.patch.dict(os.environ, {
            "SMTP_HOST": "smtp.example.test",
            "MAIL_TO": "to@example.test",
            "MAIL_FROM": "from@example.test",
            "SMTP_USER": "user@example.test",
            "SMTP_PASS": "",
        }):
            self.assertIsNone(notify._mail_settings())


class AlertTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.object(notify, "RETRY_DELAYS", (0, 0)))
        self.enterContext(mock.patch.dict(os.environ, CLEAN_ENV, clear=False))

    def test_alert_without_mail_config_returns_false(self) -> None:
        with self.assertLogs("pipeline.notify", level="WARNING") as logs:
            ok = notify.alert("整体性故障", "全部来源都抓不到")

        self.assertFalse(ok)
        self.assertIn("未配置", "\n".join(logs.output))

    def test_alert_uses_injected_mailer_and_retries(self) -> None:
        mailer = FakeMailer(fail_times=1)
        with self.assertLogs("pipeline.notify", level="WARNING"):
            ok = notify.alert("整体性故障", "全部来源都抓不到", mailer=mailer)

        self.assertTrue(ok)
        self.assertEqual(len(mailer.calls), 2)
        self.assertEqual(mailer.calls[0]["subject"], "整体性故障")
        self.assertIn("全部来源都抓不到", mailer.calls[0]["text"])
        self.assertIn("全部来源都抓不到", mailer.calls[0]["html"])

    def test_alert_failure_after_retries_returns_false(self) -> None:
        mailer = FakeMailer(fail_times=3)
        with self.assertLogs("pipeline.notify", level="ERROR") as logs:
            ok = notify.alert("整体性故障", "全部来源都抓不到", mailer=mailer)

        self.assertFalse(ok)
        self.assertEqual(len(mailer.calls), 3)
        self.assertIn("尝试 3 次", "\n".join(logs.output))

    def test_alert_rejects_empty_subject_or_text(self) -> None:
        mailer = FakeMailer()
        with self.assertLogs("pipeline.notify", level="ERROR"):
            self.assertFalse(notify.alert("", "正文", mailer=mailer))
            self.assertFalse(notify.alert("标题", "", mailer=mailer))
        self.assertEqual(mailer.calls, [])


class _WebhookServer:
    """127.0.0.1 假 webhook；记录收到的 JSON，按指定状态码响应。"""

    def __init__(self, *, status: int = 200) -> None:
        self.status = status
        self.received: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                outer.received.append(json.loads(body.decode("utf-8")))
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *args) -> None:
                return

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/hook"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
