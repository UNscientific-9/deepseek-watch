"""pipeline.notify 自测：0 级不推、1 级起邮件+QQ、失败重试、配置缺失。

这些用例保护的是 D30 / D11 / D3 在通知出口不被破坏：
  - 没上站的事件绝不通知；0 级只归档不推送；
  - 1 级及以上都发邮件 + QQ（D11；旧链路「2 级起才发 QQ」已作废）；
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

from pipeline import notify, qqapi, store

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"
EVENT_ID = "docs:job-42"
PRICING = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"

# 测试期间把所有真实通知配置清空：哪怕宿主环境里恰好配了 SMTP / webhook，
# 也不会在单测里真的发信。
CLEAN_ENV = dict.fromkeys((
    "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "MAIL_FROM", "MAIL_TO",
    "QQ_WEBHOOK",
    # QQ 生产变量：开发机 export 过的话，webhook 用例会改走 QQ 通道，必须一起清。
    "QQ_NOTIFY_ENABLED", "QQ_NOTIFY_WS", "QQ_NOTIFY_GROUPS", "QQ_NOTIFY_TOKEN",
    "QQ_NOTIFY_TIMEOUT", "QQ_NOTIFY_TOTAL_BUDGET",
    "QQAPI_ENABLED", "QQAPI_URL", "QQAPI_TOKEN", "QQAPI_CONF",
), "")


def make_event(**overrides) -> dict:
    event = {
        "id": EVENT_ID, "source": "docs", "kind": "page_text", "level": 2,
        "title": "规则直出标题", "summary": "规则直出摘要",
        "created_at": "2024-01-02T03:04:05+08:00",
    }
    event.update(overrides)
    return event


def make_analysis(*, level: int = 2, **overrides) -> dict:
    answer = {
        "level": level,
        "summary_points": ["输入价格从每百万 1 元上调到 2 元", "缓存命中价格保持不变"],
        "analysis": {"sections": [{
            "title": "价格",
            "text": "输入价格从 1 元上调到 2 元。\n\n缓存命中价格未变。",
        }]},
        "impact": "调用成本上升",
        "advice": "按新价格重新评估预算",
        "evidence": [{
            "claim": "输入价格上调", "quote": "输入价格 2 元/百万 tokens",
            "locator": f"signal:0 page:{PRICING} 第 12 行",
        }],
        "no_change_check": {"answer": "本轮有变化，价格页输入价格上调。",
                            "basis": [f"signal:0 page:{PRICING} 第 12 行"]},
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
    def test_mail_renders_expected_content(self) -> None:
        """render_mail 的内容矩阵：省流/分析/影响/证据、impacts 列表、历史单值 impact。"""
        base = make_analysis()
        # 每行：名称 / 判读 / text 必含 / body 必含 / subject 必含 / text 必不含。
        cases = [
            ("states_summary_analysis_impact_advice_and_evidence", base,
             [*base["summary_points"], "价格", "输入价格从 1 元上调到 2 元。",
              "调用成本上升", "按新价格重新评估预算",
              # 逐字引文 + 位置必须进邮件（D35 / D0-2）。
              "输入价格 2 元/百万 tokens", f"signal:0 page:{PRICING} 第 12 行"],
             list(base["summary_points"]),
             ["输入价格从每百万 1 元上调到 2 元", "2 级"],
             # D1 / D5：对外邮件只能用 AI 终审内容，不能把规则直出的 title / summary 带出去。
             ["规则直出标题", "规则直出摘要"]),
            ("lists_each_impact_on_its_own_line",
             make_analysis(impacts=["调用成本上升", "缓存命中不受影响"], impact=None),
             ["【影响】", "1. 调用成本上升", "2. 缓存命中不受影响"],
             ["<li>调用成本上升</li>", "<li>缓存命中不受影响</li>"], [], []),
            ("legacy_single_impact_still_renders", make_analysis(),
             ["调用成本上升"], ["调用成本上升"], [], []),
        ]
        for name, analysis, text_in, body_in, subject_in, text_not_in in cases:
            with self.subTest(case=name):
                subject, text, body = notify.render_mail(make_event(), analysis)
                for fragment in text_in:
                    self.assertIn(fragment, text)
                for fragment in body_in:
                    self.assertIn(fragment, body)
                for fragment in subject_in:
                    self.assertIn(fragment, subject)
                for fragment in text_not_in:
                    self.assertNotIn(fragment, text)

    def test_qq_keeps_one_point_per_line(self) -> None:
        """要点逐行：QQ 排版全靠换行，挤成一段就白做了。"""
        text = notify.render_qq(make_event(), make_analysis())

        self.assertIn("🟠【2 级 · 值得看】输入价格从每百万 1 元上调到 2 元", text)
        self.assertIn("\n\n· 缓存命中价格保持不变", text)
        self.assertIn("\n\n官方文档 · 01-02 03:04", text)
        self.assertNotIn("2. 缓存命中价格保持不变", text)

    def test_qq_lists_only_impacts_that_need_action(self) -> None:
        analysis = make_analysis(impacts=["调用成本上升", "缓存命中不受影响"], impact=None)
        text = notify.render_qq(make_event(), analysis)

        self.assertIn("⚠️ 影响：", text)
        self.assertIn("· 调用成本上升", text)
        self.assertNotIn("缓存命中不受影响", text)

    def test_qq_folds_all_quiet_impacts_into_one_line(self) -> None:
        analysis = make_analysis(
            impacts=["开发者无需改动调用方式，无需操作", "普通用户无感知，无需操作"],
            impact=None)
        text = notify.render_qq(make_event(), analysis)

        self.assertIn("✅ 影响：无需操作", text)
        self.assertNotIn("⚠️", text)

    def test_qq_caps_actionable_impact_lines(self) -> None:
        analysis = make_analysis(
            impacts=[f"第{index}类用户需重新登录" for index in range(5)], impact=None)
        text = notify.render_qq(make_event(), analysis)

        self.assertEqual(text.count("· 第"), notify.IMPACT_MAX_LINES)
        self.assertIn("另有 2 条影响", text)

    def test_render_mail_escapes_and_never_leaks_secrets_or_paths(self) -> None:
        """HTML 转义与脱敏：纯文本保留原文、HTML 转义，任何输出都不带密钥 / 本地路径。"""
        secret = "smtp-secret-should-not-appear"
        # 每行：名称 / 判读 / 环境 / text 必含 / body 必含 / body 必不含 / 全部输出必不含。
        cases = [
            ("html_escapes_ai_text_but_plain_text_keeps_it_verbatim",
             make_analysis(summary_points=["<script>alert(1)</script>价格变化"]), {},
             ["<script>alert(1)</script>价格变化"], ["&lt;script&gt;"], ["<script>"], []),
            ("mail_does_not_include_local_paths_or_secrets", make_analysis(),
             {"SMTP_PASS": secret}, [], [], [], [secret, "/home/", "C:\\"]),
        ]
        for name, analysis, env, text_in, body_in, body_not_in, all_not_in in cases:
            with self.subTest(case=name):
                with mock.patch.dict(os.environ, env):
                    subject, text, body = notify.render_mail(make_event(), analysis)
                for fragment in text_in:
                    self.assertIn(fragment, text)
                for fragment in body_in:
                    self.assertIn(fragment, body)
                for fragment in body_not_in:
                    self.assertNotIn(fragment, body)
                for fragment in all_not_in:
                    for output in (subject, text, body):
                        self.assertNotIn(fragment, output)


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

    def reset_db(self) -> None:
        """表驱动用例每行从干净库开始：pushed / delivered 状态不能跨行串味。"""
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "test.db")

    def test_zero_level_is_archived_when_no_group_wants_it(self) -> None:
        """没有群配成收 0 级时：只归档、不发邮件、不发 QQ，但必须标 pushed 离开队列。"""
        # 每行：原方法名 / 事件级别 / 环境 / 注入 mailer / 注入 qq / qq 条数 / 日志必含。
        cases = (
            ("test_zero_level_is_archived_when_no_group_wants_it", 0, {}, True, False, 0,
             ("0 级", "只归档")),
            # 口径 2026-12-06：某个群可以配成收 0 级——此时 0 级只发 QQ，不发邮件。
            ("test_zero_level_goes_to_group_configured_for_zero", 0, {}, True, True, 1,
             ("0 级",)),
            # 1 级事件、所有群门槛都更高、邮件没配：没有任何通道能收，归档离开队列。
            ("test_level_without_any_willing_channel_is_archived", 1, {
                "QQAPI_ENABLED": "1",
                "QQAPI_URL": "http://127.0.0.1:5140/qqapi/send",
                "QQAPI_TOKEN": "test-token",
                "QQ_NOTIFY_GROUPS": "222:3",
            }, False, False, 0, ("没有任何通道要收",)),
        )
        for name, level, env, with_mailer, with_qq, expected_qq, fragments in cases:
            with self.subTest(case=name):
                self.reset_db()
                self.add_event(level=level)
                mailer = FakeMailer() if with_mailer else None
                qq = FakeQQ() if with_qq else None
                with mock.patch.dict(os.environ, env):
                    with self.assertLogs("pipeline.notify", level="INFO") as logs:
                        ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)
                self.assertTrue(ok)
                if mailer is not None:
                    self.assertEqual(mailer.calls, [], "归档级别不发邮件")
                self.assertEqual(len(qq.calls) if qq is not None else 0, expected_qq)
                if qq is not None:
                    self.assertIn("0 级", qq.calls[0])
                self.assertEqual(self.pushed(), 1)
                self.assertEqual(store.list_undelivered(self.db), [])
                for fragment in fragments:
                    self.assertIn(fragment, "\n".join(logs.output))

    def test_partial_qq_failure_only_retries_the_missing_group(self) -> None:
        """部分群没送到：已送达的群记下来，下一轮只补发没送到的群（D30）。"""
        self.add_event(level=2)

        class PartialQQ:
            def __init__(self) -> None:
                self.targets = (111, 222)
                self.calls: list[tuple[int, ...] | None] = []

            def __call__(self, text: str, groups=None):
                self.calls.append(groups)
                if groups == (111, 222):
                    raise qqapi.QQApiPartialError("只送到 111", sent_groups=(111,))
                return None

        qq = PartialQQ()
        mailer = FakeMailer()
        with self.assertLogs("pipeline.notify", level="WARNING"):
            first = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)
        self.assertFalse(first)
        self.assertEqual(self.pushed(), 0)
        self.assertEqual(qq.calls, [(111, 222)])

        with self.assertLogs("pipeline.notify", level="INFO"):
            second = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)
        self.assertTrue(second)
        self.assertEqual(qq.calls[1], (222,), "第二轮只补发没送到的群")
        self.assertEqual(self.pushed(), 1)

    def test_claim_held_by_another_process_skips_sending(self) -> None:
        """另一个进程正在发（已认领）时，本轮不能再发一遍，也不能标 pushed。"""
        self.add_event(level=2)
        self.assertTrue(store.claim_notify(self.db, EVENT_ID))
        mailer = FakeMailer()
        with self.assertLogs("pipeline.notify", level="INFO") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer)
        self.assertTrue(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(self.pushed(), 0)
        self.assertIn("另一个进程", "\n".join(logs.output))
        store.release_notify(self.db, EVENT_ID)

    def test_claim_is_released_after_success_and_failure(self) -> None:
        self.add_event(level=2)
        self.assertTrue(notify.notify_event(self.db, EVENT_ID, mailer=FakeMailer()))
        self.assertEqual(store.state_get(
            self.db, store.NOTIFY_CLAIM_PREFIX + EVENT_ID, ""), "")

        self.reset_db()
        self.add_event(level=2)
        with self.assertLogs("pipeline.notify", level="ERROR"):
            self.assertFalse(notify.notify_event(
                self.db, EVENT_ID, mailer=FakeMailer(fail_times=9)))
        self.assertEqual(self.pushed(), 0)
        self.assertEqual(store.state_get(
            self.db, store.NOTIFY_CLAIM_PREFIX + EVENT_ID, ""), "")

    def test_level_one_and_two_send_mail_and_qq(self) -> None:
        """D11：1 级及以上都推送（邮件 + QQ）；推送门槛以 AI 终审级别为准。"""
        # 每行：名称 / 事件行级别 / AI 终审级别 / mail 必含 / qq 必含 / 待推送队列应为空。
        cases = [
            ("level_one", 1, 1, ["输入价格从每百万 1 元上调到 2 元"], ["1 级"], True),
            ("level_two", 2, 2, [],
             ["输入价格从每百万 1 元上调到 2 元", "· 调用成本上升", "2 级"], False),
            ("stale_event_row_follows_ai_final_level", 0, 2, [], [], False),
        ]
        for name, event_level, analysis_level, mail_text_in, qq_in, empty_queue in cases:
            with self.subTest(case=name):
                self.reset_db()
                self.add_event(level=event_level,
                               analysis=make_analysis(level=analysis_level))
                mailer, qq = FakeMailer(), FakeQQ()
                with self.assertLogs("pipeline.notify", level="INFO"):
                    ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq)

                self.assertTrue(ok)
                self.assertEqual(len(mailer.calls), 1)
                self.assertEqual(len(qq.calls), 1)
                self.assertEqual(self.pushed(), 1)
                for fragment in mail_text_in:
                    self.assertIn(fragment, mailer.calls[0]["text"])
                for fragment in qq_in:
                    self.assertIn(fragment, qq.calls[0])
                if empty_queue:
                    self.assertEqual(store.list_undelivered(self.db), [])

    def test_noise_final_level_is_not_mailed_even_if_event_row_is_higher(self) -> None:
        """AI 把 2 级降到 0 级后，事件行即便还是 2 级也不能发邮件（D11）。"""
        self.add_event(level=2, analysis=make_analysis(level=0))
        mailer = FakeMailer()
        with self.assertLogs("pipeline.notify", level="INFO") as logs:
            ok = notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=None)

        self.assertTrue(ok)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(self.pushed(), 1)
        self.assertIn("0 级", "\n".join(logs.output))

    def test_unnotifiable_events_are_rejected_without_sending(self) -> None:
        """非法级别 / 未上站 / 事件不存在 / 判读 JSON 坏 / 省流为空：一律不发送且不标已推送。"""
        def invalid_analysis_event() -> None:
            self.add_event(level=2)
            self.db.execute(
                "UPDATE events SET analysis_json = ? WHERE id = ?",
                ("not-json", EVENT_ID))
            self.db.commit()

        def empty_summary_event() -> None:
            self.add_event(level=2, analysis=make_analysis(level=2, summary_points=[]))

        # 每行：名称 / 事件准备 / 事件 id / 日志必含。
        cases = [
            ("invalid_levels_are_rejected_not_noise",
             lambda: self.add_event(level=9, analysis=make_analysis(level=9)),
             EVENT_ID, "级别不合法"),
            ("unpublished_event_is_not_notified",
             lambda: self.add_event(level=2, published=False), EVENT_ID, "上站"),
            ("missing_event_returns_false", lambda: None, "missing", "不存在"),
            ("invalid_analysis_json_is_rejected",
             invalid_analysis_event, EVENT_ID, "analysis_json"),
            ("empty_summary_points_are_not_pushed",
             empty_summary_event, EVENT_ID, "summary_points"),
        ]
        for name, prepare, event_id, log_in in cases:
            with self.subTest(case=name):
                self.reset_db()
                prepare()
                mailer, qq = FakeMailer(), FakeQQ()
                with self.assertLogs("pipeline.notify", level="ERROR") as logs:
                    ok = notify.notify_event(
                        self.db, event_id, mailer=mailer, qq=qq)

                self.assertFalse(ok)
                self.assertEqual(mailer.calls, [])
                self.assertEqual(qq.calls, [])
                if event_id == EVENT_ID:
                    self.assertEqual(self.pushed(), 0)
                self.assertIn(log_in, "\n".join(logs.output))

    def test_mail_channel_failure_retries_and_never_marks_pushed(self) -> None:
        """发送器抛错或返回 False 都算失败：重试 3 次、保持未推送，留给下一轮补发（D30）。"""
        def false_mailer():
            calls: list[str] = []

            def mailer(subject: str, text: str, html: str) -> bool:
                calls.append(subject)
                return False

            return mailer, calls

        def raising_mailer():
            mailer = FakeMailer(fail_times=3)
            return mailer, mailer.calls

        # 每行：名称 / 发送器工厂 / 日志必含 / 待推送队列是否保留一条。
        cases = [
            ("mailer_raises", raising_mailer, "尝试 3 次", True),
            ("mailer_returns_false", false_mailer, "发送器返回 False", False),
        ]
        for name, make_mailer, log_in, undelivered in cases:
            with self.subTest(case=name):
                self.reset_db()
                self.add_event(level=1)
                mailer, calls = make_mailer()
                with self.assertLogs("pipeline.notify", level="ERROR") as logs:
                    ok = notify.notify_event(
                        self.db, EVENT_ID, mailer=mailer, qq=FakeQQ())

                self.assertFalse(ok)
                self.assertEqual(len(calls), 3)
                self.assertEqual(self.pushed(), 0)
                self.assertIn(log_in, "\n".join(logs.output))
                if undelivered:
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

    def test_channel_exception_redacts_secrets_in_logs(self) -> None:
        """异常文本带 SMTP 密码 / webhook token 时，日志必须整段替换成 [REDACTED]。"""
        secret = "super-secret-smtp-password"
        webhook = "https://qq.example.test/hook?token=super-secret"

        def smtp_boom(subject: str, text: str, body: str) -> None:
            raise RuntimeError("auth failed: " + secret)

        def webhook_boom(text: str) -> None:
            raise RuntimeError("post failed: " + webhook)

        # 每行：名称 / 事件级别 / 环境 / mailer / qq / 敏感串 / 是否再查 pushed。
        cases = [
            ("secret_from_exception_is_redacted", 1, {"SMTP_PASS": secret},
             smtp_boom, None, secret, False),
            ("webhook_url_from_exception_is_redacted", 2, {"QQ_WEBHOOK": webhook},
             FakeMailer(), webhook_boom, webhook, True),
        ]
        for name, level, env, mailer, qq, secret_text, check_pushed in cases:
            with self.subTest(case=name):
                self.reset_db()
                self.add_event(level=level)
                with mock.patch.dict(os.environ, env):
                    with self.assertLogs("pipeline.notify", level="ERROR") as logs:
                        ok = notify.notify_event(
                            self.db, EVENT_ID, mailer=mailer, qq=qq)

                self.assertFalse(ok)
                if check_pushed:
                    self.assertEqual(self.pushed(), 0)
                output = "\n".join(logs.output)
                self.assertNotIn(secret_text, output)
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


class QqCardTests(unittest.TestCase):
    """QQ 合并转发卡片：一轮多条事件合成卡片，按群门槛分卡，渠道记录写对。"""

    def setUp(self) -> None:
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "test.db")
        self.enterContext(mock.patch.dict(os.environ, CLEAN_ENV, clear=False))

        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.addCleanup(self.db.close)

    def _card_settings(self, *groups: tuple[int, int]) -> qqapi.Settings:
        """卡片用例的 QQ 设置：地址固定成回环，群门槛由用例给。"""
        return qqapi.Settings(url="ws://127.0.0.1:3001", groups=groups)

    def _add(self, event_id: str, level: int,
             changes_json: str = "[]") -> None:
        store.upsert_event(self.db, {
            "id": event_id,
            "source": "docs",
            "kind": "page_text",
            "level": level,
            "title": "规则直出标题",
            "summary": "规则直出摘要",
            "changes_json": changes_json,
        })
        store.set_analysis(self.db, event_id, make_analysis(level=level), level)
        store.mark_published(self.db, event_id)

    def test_card_does_not_append_original_link(self) -> None:
        """A3：QQ 卡片明确不放原文链接（用户 2026-12-11 口径）。"""
        self._add("e1", 1, changes_json=json.dumps([
            {"page": "https://api-docs.deepseek.com/zh-cn/", "bullets": ["变化"]}]))
        event = store.get_event(self.db, "e1")
        analysis = notify._load_analysis(event)
        text = notify._card_node(event, analysis)
        self.assertNotIn("原文：", text)
        self.assertNotIn("https://api-docs.deepseek.com/zh-cn/", text)

    def test_cards_are_split_by_group_threshold_and_marked_delivered(self) -> None:
        self._add("e1", 1)
        self._add("e2", 3)
        settings = self._card_settings((111, 1), (222, 3))
        calls: list[tuple[tuple[int, ...], list[str]]] = []

        def fake_send(settings, nodes, level=None, groups=None):
            calls.append((tuple(groups or ()), list(nodes)))
            return []

        with mock.patch.object(notify, "_qq_route",
                               return_value=("qqapi", "ws://127.0.0.1:3001")), \
                mock.patch.object(qqapi, "read_settings",
                                  return_value=(settings, "")), \
                mock.patch.object(qqapi, "send_forward", side_effect=fake_send):
            cards = notify.notify_qq_cards(self.db, store.list_undelivered(self.db))

        self.assertEqual(cards, 2)
        by_group = {group: nodes for group, nodes in calls}
        self.assertEqual(len(by_group[(111,)]), 3, "群 111 收 1/3 级两条 + 卡头")
        self.assertEqual(len(by_group[(222,)]), 2, "群 222 只收 3 级一条 + 卡头")
        self.assertIn("2 条新动向", by_group[(111,)][0])
        self.assertIn("1 条新动向", by_group[(222,)][0])
        self.assertIn("1 级 轻微｜", by_group[(111,)][0])
        self.assertIn("3 级 重要｜", by_group[(111,)][0])
        self.assertIn("1 级", "\n".join(by_group[(111,)]))
        self.assertIn("3 级", "\n".join(by_group[(222,)]))

        e1 = notify._load_delivered(
            self.db, notify.NOTIFY_DONE_PREFIX + "e1")
        e2 = notify._load_delivered(
            self.db, notify.NOTIFY_DONE_PREFIX + "e2")
        self.assertTrue(e1.get("QQ:111"))
        self.assertFalse(e1.get("QQ:222"))
        self.assertTrue(e2.get("QQ:111"))
        self.assertTrue(e2.get("QQ:222"))

    def _mock_cards(self, settings, *, sender=None):
        self.enterContext(mock.patch.object(notify, "_qq_route", return_value=("qqapi", "")))
        self.enterContext(mock.patch.object(qqapi, "read_settings", return_value=(settings, "")))
        return self.enterContext(mock.patch.object(qqapi, "send_forward", side_effect=sender))

    def test_cards_observe_other_process_delivery_between_groups(self) -> None:
        self._add("low", 1)
        self._add("high", 3)
        other = store.open_db(self.dir / "test.db")
        self.addCleanup(other.close)
        sends = []

        def send(_settings, nodes, *, groups):
            sends.append((groups, nodes))
            if groups == (111,):
                # 低级事件只发群 222；模拟该群先被另一进程的卡片送达，邮件仍待发。
                self.assertEqual(notify.notify_qq_cards(
                    other, [store.get_event(other, "low")]), 1)

        self._mock_cards(self._card_settings((111, 3), (222, 1)), sender=send)
        self.assertEqual(notify.notify_qq_cards(self.db, store.list_undelivered(self.db)), 2)
        self.assertEqual([g for g, _ in sends], [(111,), (222,), (222,)])
        self.assertEqual(len(sends[1][1]), 2)
        self.assertIn("1 级", sends[1][1][1])
        self.assertEqual(len(sends[2][1]), 2, "送达低级事件后只应给次群发高级事件")
        self.assertIn("3 级", sends[2][1][1])
        # 次轮只有邮件待补。即使 pushed 还没写，也不再生成或发送 QQ 卡片。
        with mock.patch.object(notify, "render_qq") as render:
            self.assertEqual(notify.notify_qq_cards(self.db, store.list_undelivered(self.db)), 0)
            render.assert_not_called()

    def test_card_rechecks_receipts_after_claim_and_rebuilds_header(self) -> None:
        self._add("e1", 3)
        self._add("e2", 1)
        other = store.open_db(self.dir / "test.db")
        self.addCleanup(other.close)
        qq_text = FakeQQ()
        mail = FakeMailer()
        claim = store.claim_notify

        def interleaved(conn, event_id):
            if conn is self.db and event_id == "e1":
                # 候选列表已准备好，真正拿到发送权前另一进程恰好发完。
                self.assertTrue(notify.notify_event(other, "e1", mailer=mail, qq=qq_text))
            return claim(conn, event_id)

        sent = self._mock_cards(self._card_settings((111, 1)))
        with mock.patch.object(store, "claim_notify", side_effect=interleaved):
            self.assertEqual(notify.notify_qq_cards(self.db, store.list_undelivered(self.db)), 1)
        self.assertEqual(len(qq_text.calls), 1)
        nodes = sent.call_args.args[1]
        self.assertEqual(len(nodes), 2)
        self.assertIn("1 条新动向", nodes[0])
        self.assertIn("1 级", nodes[1])

    def test_card_uses_same_claim_as_text_and_failed_card_leaves_no_receipt(self) -> None:
        self._add("e1", 1)
        other = store.open_db(self.dir / "test.db")
        self.addCleanup(other.close)
        qq_text = FakeQQ()
        mail = FakeMailer()

        def reject(_settings, _nodes, *, groups):
            # 卡片在飞行中，另一个进程的逐条发送不能进来。
            self.assertTrue(notify.notify_event(other, "e1", mailer=mail, qq=qq_text))
            self.assertEqual(qq_text.calls, [])
            raise qqapi.QQApiError("假通道失败")

        self._mock_cards(self._card_settings((111, 1)), sender=reject)
        self.assertEqual(notify.notify_qq_cards(self.db, store.list_undelivered(self.db)), 0)
        self.assertFalse(notify._load_delivered(self.db, notify.NOTIFY_DONE_PREFIX + "e1"))
        self.assertTrue(notify.notify_event(other, "e1", mailer=mail, qq=qq_text))
        self.assertEqual(len(qq_text.calls), 1)

    def test_text_rechecks_pushed_after_claim(self) -> None:
        self._add("e1", 1)
        other = store.open_db(self.dir / "test.db")
        self.addCleanup(other.close)
        qq_text = FakeQQ()
        mail = FakeMailer()
        claim = store.claim_notify

        def interleaved(conn, event_id):
            if conn is self.db:
                self.assertTrue(notify.notify_event(other, event_id, mailer=mail, qq=qq_text))
            return claim(conn, event_id)

        with mock.patch.object(store, "claim_notify", side_effect=interleaved):
            self.assertTrue(notify.notify_event(self.db, "e1", mailer=mail, qq=qq_text))
        self.assertEqual(len(qq_text.calls), 1)

    def test_analysis_and_card_are_computed_once_not_once_per_group(self) -> None:
        """解析 analysis / 渲染卡片与群无关：3 个群也只该各做一次。"""
        self._add("e1", 1)
        settings = self._card_settings((111, 1), (222, 1), (333, 1))
        with mock.patch.object(notify, "_qq_route",
                               return_value=("qqapi", "ws://127.0.0.1:3001")), \
                mock.patch.object(qqapi, "read_settings",
                                  return_value=(settings, "")), \
                mock.patch.object(qqapi, "send_forward", return_value=[]), \
                mock.patch.object(notify, "_load_analysis",
                                  wraps=notify._load_analysis) as load, \
                mock.patch.object(notify, "_card_node",
                                  wraps=notify._card_node) as card:
            cards = notify.notify_qq_cards(self.db, store.list_undelivered(self.db))

        self.assertEqual(cards, 3)
        self.assertEqual(load.call_count, 1, "analysis 只该解析一次，不是每个群一次")
        self.assertEqual(card.call_count, 1, "卡片文本只该渲染一次，不是每个群一次")

    def test_build_cards_respects_node_and_char_limits(self) -> None:
        items = [notify._CardEntry(f"e{index}", "x" * 100, index % 4, "标题")
                 for index in range(40)]
        cards = notify._build_cards(items)
        self.assertEqual(sum(len(card["event_ids"]) for card in cards), 40)
        for card in cards:
            self.assertLessEqual(len(card["nodes"]), notify.CARD_MAX_NODES)
            self.assertLessEqual(
                sum(len(node) for node in card["nodes"]),
                notify.CARD_MAX_CHARS,
            )
            self.assertTrue(card["nodes"][0].startswith("📢"))

    def test_build_cards_puts_higher_level_first(self) -> None:
        items = [notify._CardEntry("low", "x" * 100, 1, "轻微那条"),
                 notify._CardEntry("high", "x" * 100, 3, "重要那条")]
        cards = notify._build_cards(items)

        self.assertEqual(cards[0]["event_ids"], ["high", "low"])
        self.assertIn("3 级 重要｜重要那条", cards[0]["nodes"][0])

    def test_card_header_lists_levels_and_titles(self) -> None:
        """卡头是群里的折叠预览：不点开也要能看出发生了什么。"""
        items = [notify._CardEntry(f"e{index}", "x", index % 4, f"第 {index} 条标题")
                 for index in range(8)]
        header = notify._build_cards(items)[0]["nodes"][0]

        self.assertIn("8 条新动向", header)
        self.assertIn("3 级 重要｜第 3 条标题", header)
        # 群里折叠后只看得到前两行：末尾的时间 / 提示语用户 2026-12-11 要求去掉。
        self.assertNotIn("点开看详情", header)
        self.assertIn("另有 2 条", header)
        self.assertLessEqual(len(header.splitlines()), notify.CARD_TOC_MAX + 3)

    def test_card_node_keeps_line_breaks(self) -> None:
        """回归：卡片正文不能被压成一行（以前 _clip 会把换行折成空格）。"""
        self._add("e1", 2)
        event = store.get_event(self.db, "e1")
        text = notify._card_node(event, notify._load_analysis(event))

        self.assertGreater(text.count("\n"), 3)
        self.assertIn("\n\n· 缓存命中价格保持不变", text)

    def test_long_node_is_clipped(self) -> None:
        cards = notify._build_cards(
            [notify._CardEntry("e1", "x" * 5000, 1, "标题")])
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(cards[0]["nodes"][1]), notify.CARD_NODE_CHARS)

    def test_notify_event_sees_card_delivery_and_does_not_send_text_again(self) -> None:
        self._add("e1", 1)
        settings = self._card_settings((111, 1))
        with mock.patch.object(notify, "_qq_route",
                               return_value=("qqapi", "ws://127.0.0.1:3001")), \
                mock.patch.object(qqapi, "read_settings",
                                  return_value=(settings, "")), \
                mock.patch.object(qqapi, "send_forward", return_value=[]):
            notify.notify_qq_cards(self.db, store.list_undelivered(self.db))

        class TargetQQ:
            targets = (111,)

            def __init__(self) -> None:
                self.calls: list[str] = []

            def __call__(self, text: str, groups=None):
                self.calls.append(text)
                return None

        qq = TargetQQ()
        ok = notify.notify_event(self.db, "e1", mailer=FakeMailer(), qq=qq)
        self.assertTrue(ok)
        self.assertEqual(qq.calls, [], "卡片已送达，不再逐条发文本")
        self.assertEqual(
            int(store.get_event(self.db, "e1")["pushed"]), 1)


class MailSettingsTests(unittest.TestCase):
    def test_read_mail_settings_matrix(self) -> None:
        """配置矩阵：缺项 / 半套凭据 → None；完整 / 回退 SMTP_USER / 显式收件人 → 可用。"""
        host = "smtp.example.test"
        # 每行：名称 / 环境覆盖 / 应为 None / 期望 to / 期望 sender / 期望 error。
        cases = [
            ("no_host_recipient_or_sender", {}, True, None, None, None),
            ("host_and_recipient_without_sender",
             {"SMTP_HOST": host, "MAIL_TO": "to@example.test"}, True, None, None, None),
            ("complete_config",
             {"SMTP_HOST": host, "MAIL_TO": "to@example.test",
              "MAIL_FROM": "from@example.test"},
             False, ["to@example.test"], "from@example.test", None),
            ("half_credentials_are_treated_as_missing",
             {"SMTP_HOST": host, "MAIL_TO": "to@example.test",
              "MAIL_FROM": "from@example.test", "SMTP_USER": "user@example.test",
              "SMTP_PASS": ""}, True, None, None, None),
            ("mail_to_falls_back_to_smtp_user",
             {"SMTP_HOST": host, "SMTP_USER": "me@example.test", "SMTP_PASS": "pw",
              "MAIL_TO": "", "MAIL_FROM": ""},
             False, ["me@example.test"], "me@example.test", ""),
            ("explicit_mail_to_wins",
             {"SMTP_HOST": host, "SMTP_USER": "me@example.test", "SMTP_PASS": "pw",
              "MAIL_TO": "watch@example.test, other@example.test"},
             False, ["watch@example.test", "other@example.test"], None, None),
            ("nothing_configured_stays_disabled", {}, True, None, None, ""),
        ]
        for name, env, is_none, expected_to, expected_sender, expected_error in cases:
            with self.subTest(case=name):
                with mock.patch.dict(os.environ, {**CLEAN_ENV, **env}, clear=False):
                    settings, error = notify.read_mail_settings()

                if is_none:
                    self.assertIsNone(settings)
                else:
                    self.assertIsNotNone(settings)
                    if expected_to is not None:
                        self.assertEqual(settings["to"], expected_to)
                    if expected_sender is not None:
                        self.assertEqual(settings["sender"], expected_sender)
                if expected_error is not None:
                    self.assertEqual(error, expected_error)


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

    def test_alert_partial_refusal_counts_as_attempted(self) -> None:
        """部分收件人被拒也要记「已告警」：否则下一轮对已收到的人重复发同一封。"""
        def mailer(subject, text, html):
            raise notify.MailPartialRefusal("b@example.test")

        with self.assertLogs("pipeline.notify", level="ERROR"):
            ok = notify.alert("整体性故障", "全部来源都抓不到", mailer=mailer)
        self.assertTrue(ok)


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
        # poll_interval 默认 0.5 秒，close() 的 shutdown() 会白等这么久；
        # 测试服务器用 0.01 秒，几十条用例各省半秒。
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01},
            daemon=True)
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
