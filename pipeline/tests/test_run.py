"""run.py 的接线测试：信号怎么接进规则引擎、每轮报告里到底存了什么。

这一层的风险不是「算错级别」，而是「级别根本没算」或「把整段正文塞进每轮报告」——
前者让影子运行看不出新旧差异，后者会把库撑爆。
后半部分是全链路测试：比对 → 事件 → AI 终审 → 校验 → 上站 → 通知，
全部使用注入的假 chat / post / mailer / qq，不碰真实网络。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from pipeline import compare, config, evidence, judge, levels, run, store


def outcome_with(signals: list[dict], *, complete: bool = True) -> compare.Outcome:
    outcome = compare.Outcome(task_id="docs.pages", source="docs", cycle_at="2026-12-01T00:00:00+08:00")
    outcome.results.append(compare.ObjectResult(key="k", status=compare.STATUS_CHANGED,
                                               signals=signals))
    outcome.total = 1
    outcome.covered = 1
    outcome.finalize()
    if complete:
        assert outcome.complete, outcome.notes
    return outcome


def task_outcome(task_id: str, source: str, signals: list[dict], *,
                 status: str = compare.STATUS_CHANGED,
                 extra: list[tuple[str, str]] | None = None) -> compare.Outcome:
    """构造一个任务的比对结果；extra 用来追加失败 / 跳过对象。"""
    outcome = compare.Outcome(task_id=task_id, source=source,
                              cycle_at="2026-12-02T10:00:00+08:00")
    if signals or status != compare.STATUS_UNCHANGED:
        outcome.results.append(compare.ObjectResult(key=task_id, status=status,
                                                   signals=list(signals)))
    else:
        outcome.results.append(compare.ObjectResult(key=task_id, status=status))
    for extra_status, detail in extra or ():
        outcome.results.append(compare.ObjectResult(key="extra", status=extra_status,
                                                   detail=detail))
    outcome.total = len(outcome.results)
    outcome.covered = len(outcome.results)
    outcome.finalize()
    return outcome


def price_signals() -> list[dict]:
    return [{
        "kind": "page_text",
        "page": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
        "before": "百万 tokens 输入 13.5 元",
        "after": "百万 tokens 输入 15 元",
    }]


def app_signals() -> list[dict]:
    return [{
        "kind": "app_version",
        "page": "https://apps.apple.com/cn/app/deepseek/id123456",
        "platform": "ios",
        "version": "2.0.0",
        "detail": "App Store 版本从 1.9.0 变为 2.0.0",
    }]


def noise_signals() -> list[dict]:
    return [{
        "kind": "asset_url",
        "asset": "https://chat.deepseek.com/static/a.9ab31f02.js",
        "action": "rename",
        "ref_kind": "script",
        "content_verified": True,
    }]


def package_from_prompt(prompt: str) -> dict:
    marker = "【证据包】\n"
    if marker not in prompt:
        raise AssertionError("提示词里没有证据包")
    return json.loads(prompt.split(marker, 1)[1])


def valid_answer(package: dict) -> dict:
    """按证据包生成一份能通过 validate 的答案（仅测试用）。"""
    texts = package.get("texts") or {}
    locator, quote = next(iter(texts.items()))
    rule_level = int((package.get("rule") or {}).get("level") or 0)
    if package.get("tech_only") is True:
        level = levels.LEVEL_NOISE
        point = "前端资源重新构建，无用户可见变化"
    elif rule_level == levels.LEVEL_NOISE:
        level = levels.LEVEL_NOISE
        point = "检测到变化，已记录并归档"
    else:
        level = rule_level
        point = "页面内容出现更新，具体变化见分析"
    return {
        "level": level,
        "summary_points": [point],
        "analysis": {"sections": [{"title": "变化", "text": "已按原文核对变化内容。"}]},
        "impact": "用户需要查看更新后的页面内容。",
        "advice": "打开原始页面核对变化。",
        "evidence": [{"claim": "页面内容出现更新", "quote": quote, "locator": locator}],
        "no_change_check": {"answer": "本轮有实际变化，依据见证据位置。", "basis": [locator]},
        "major_topic": {"hit": True, "kind": "none", "why": "已逐条复核重大主题。"},
    }


class FakeChat:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        self.calls += 1
        return json.dumps(valid_answer(package_from_prompt(prompt)), ensure_ascii=False)


class BadChat:
    """每次都给一份省流字数不合格、但结构完整的答案。"""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        self.calls += 1
        answer = valid_answer(package_from_prompt(prompt))
        answer["summary_points"] = ["太短"]
        return json.dumps(answer, ensure_ascii=False)


class FailingChat:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        self.calls += 1
        raise judge.JudgeError("网关不可用")


class FakePost:
    def __init__(self, results: dict[str, tuple[int, str]] | None = None) -> None:
        self.results = results or {}
        self.payloads: list[dict] = []
        self.heartbeats: list[dict] = []

    def __call__(self, url: str, headers: dict[str, str], body: bytes):
        data = json.loads(body.decode("utf-8"))
        events = data.get("events") or []
        if not events:
            # 心跳：events 为空，只带 statuses / meta（第 4 条）。
            self.heartbeats.append(data)
            return 200, json.dumps(
                {"ok": True, "event_count": 0,
                 "status_count": len(data.get("statuses") or [])})
        payload = events[0]
        self.payloads.append(payload)
        return self.results.get(payload["source"], (200, '{"ok": true, "accepted": 1}'))


class FakeMailer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, subject: str, text: str, html: str) -> bool:
        self.calls.append((subject, text, html))
        return True


class FakeQq:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, text: str) -> bool:
        self.calls.append(text)
        return True


class DecisionTests(unittest.TestCase):
    KEY = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"

    def test_decision_uses_the_one_rule_engine(self) -> None:
        outcome = outcome_with([{"kind": "page_text", "page": self.KEY,
                                "before": "13.5 元", "after": "15 元"}])
        decision = run._decision(outcome)
        self.assertEqual(decision["level"], levels.LEVEL_IMPORTANT)
        self.assertEqual(decision["by_level"], {str(levels.LEVEL_IMPORTANT): 1})

    def test_evidence_text_is_not_written_into_the_round_report(self) -> None:
        """before/after 是整页正文，属于证据；每轮报告里只留能定位的字段。"""
        outcome = outcome_with([{"kind": "page_text", "page": self.KEY,
                                "before": "旧" * 5000, "after": "新" * 5000,
                                "text_changed_chars": 5000}])
        decision = run._decision(outcome)
        stored = decision["signals"][0]
        self.assertNotIn("before", stored)
        self.assertNotIn("after", stored)
        self.assertEqual(stored["page"], self.KEY)

    def test_signal_view_carries_its_own_level(self) -> None:
        outcome = outcome_with([{"kind": "asset_url", "asset": "https://x/a.9ab31f02.js",
                                "action": "rename", "ref_kind": "script",
                                "content_verified": True}])
        decision = run._decision(outcome)
        self.assertEqual(decision["signals"][0]["level"], levels.LEVEL_NOISE)

    def test_view_is_capped_but_total_stays_true(self) -> None:
        signals = [{"kind": "new_page", "page": "https://api-docs.deepseek.com/p/%d/" % i}
                   for i in range(45)]
        outcome = outcome_with(signals)
        decision = run._decision(outcome)
        self.assertEqual(len(decision["signals"]), 40)
        self.assertEqual(decision["signals_total"], 45)

    def test_empty_signals_decide_noise(self) -> None:
        outcome = compare.Outcome(task_id="t", source="docs", cycle_at="now")
        outcome.results.append(compare.ObjectResult(key="k", status=compare.STATUS_UNCHANGED))
        outcome.finalize()
        self.assertEqual(run._decision(outcome)["level"], levels.LEVEL_NOISE)


class EvidenceWiringTests(unittest.TestCase):
    """D39：大文件证据要真的落盘（而不是只写了个模块没人调用）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(evidence.configure, config.DEFAULT_DATA_DIR)
        evidence.configure(self.tmp.name)

    def blob_outcome(self, data: bytes = b"bundle-bytes"):
        outcome = compare.Outcome(task_id="docs.pages", source="docs",
                                  cycle_at="2026-12-01T00:00:00+08:00")
        outcome.evidence_blobs.append({"label": "app.js", "data": data})
        return outcome

    def test_save_evidence_writes_blob_under_data_dir(self) -> None:
        run._save_evidence(self.blob_outcome(), dry_run=False)
        files = list((Path(self.tmp.name) / "evidence").rglob("*.bin"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), b"bundle-bytes")

    def test_dry_run_does_not_write_evidence(self) -> None:
        run._save_evidence(self.blob_outcome(), dry_run=True)
        self.assertFalse((Path(self.tmp.name) / "evidence").exists())


class ReportLineTests(unittest.TestCase):
    def test_incomplete_round_prints_no_level(self) -> None:
        """没比完就没有级别可言：既不判级也不发布，下一轮续跑（D24/D25）。"""
        outcome = compare.Outcome(task_id="docs.pages", source="docs", cycle_at="now")
        outcome.results.append(compare.ObjectResult(key="k", status=compare.STATUS_FETCH_FAILED))
        outcome.finalize()
        line = run._format_report(outcome, run._decision(outcome))
        self.assertIn("不完整", line)
        self.assertIn("不判级", line)
        # 同一行里不能再出现级别，否则「不判级」只是一句口号。
        self.assertNotIn("初判", line)
        self.assertNotRegex(line, r"\d 级")

    def test_complete_change_prints_level_and_reason(self) -> None:
        outcome = outcome_with([{"kind": "fingerprint_change", "detail": "指纹变了"}])
        line = run._format_report(outcome, run._decision(outcome))
        self.assertIn("初判 3 级", line)
        self.assertIn("指纹", line)


class EventIdentityTests(unittest.TestCase):
    SIGNALS = price_signals()

    def test_event_id_is_stable_inside_one_day_and_changes_next_day(self) -> None:
        outcome = outcome_with(self.SIGNALS)
        same_day = run._event_id(outcome, "2026-12-02T01:00:00+08:00")
        later_same_day = run._event_id(outcome, "2026-12-02T23:59:00+08:00")
        next_day = run._event_id(outcome, "2026-12-03T00:01:00+08:00")
        self.assertEqual(same_day, later_same_day)
        self.assertNotEqual(same_day, next_day)
        self.assertTrue(same_day.startswith("pipeline:docs:docs.pages:"))

    def test_event_id_does_not_depend_on_signal_order(self) -> None:
        second_signal = {
            "kind": "page_text",
            "page": "https://api-docs.deepseek.com/zh-cn/quick_start/rate_limit/",
            "before": "每分钟 60 次",
            "after": "每分钟 30 次",
        }
        first = outcome_with([self.SIGNALS[0], second_signal])
        second = outcome_with([second_signal, self.SIGNALS[0]])
        self.assertEqual(run._event_id(first, "2026-12-02T01:00:00+08:00"),
                         run._event_id(second, "2026-12-02T01:00:00+08:00"))


class DeliveryTestCase(unittest.TestCase):
    """全链路测试公共装配：临时数据目录、假比对、假外部出口。"""

    SOURCE = "app"
    TASK_ID = "app.versions"
    SIGNALS = app_signals()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"INGEST_TOKEN": "test-token"})
        env.start()
        self.addCleanup(env.stop)
        self.outcome = task_outcome(self.TASK_ID, self.SOURCE, self.SIGNALS)
        self.compare_patch = mock.patch.object(
            compare, "compare_task",
            side_effect=lambda conn, task, **kwargs: self._outcome_for(task))
        self.compare_patch.start()
        self.addCleanup(self.compare_patch.stop)

    def _outcome_for(self, task: dict) -> compare.Outcome:
        if task["id"] == self.outcome.task_id:
            return self.outcome
        return task_outcome(task["id"], str(task["id"]).split(".", 1)[0], [])

    def run_pipeline(self, *extra: str, chat=None, post=None, mailer=None, qq=None):
        args = run._parse_args(
            ["--data-dir", str(self.data_dir), "--force", "--source", self.SOURCE, *extra])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run.run_once(args, chat=chat, post=post, mailer=mailer, qq=qq)
        return code, out.getvalue()

    def db(self):
        conn = store.open_db(self.data_dir / config.DB_FILENAME)
        # Windows 上开着的 SQLite 文件会让临时目录删不掉（WinError 32），
        # 这里登记关闭；addCleanup 是后进先出，所以连接一定先于临时目录被清理。
        self.addCleanup(conn.close)
        return conn

    def events(self) -> list[dict]:
        return [dict(row) for row in self.db().execute(
            "SELECT * FROM events ORDER BY created_at").fetchall()]


class FullChainTests(DeliveryTestCase):
    def test_level_one_is_published_and_pushed(self) -> None:
        chat = FakeChat()
        post = FakePost()
        mailer = FakeMailer()
        qq = FakeQq()
        code, output = self.run_pipeline(chat=chat, post=post, mailer=mailer, qq=qq)

        self.assertEqual(code, 0)
        self.assertIn("判读：成功 1", output)
        events = self.events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertIsNotNone(event["judged_at"])
        self.assertEqual(event["published"], 1)
        self.assertEqual(event["pushed"], 1)
        self.assertEqual(post.payloads[0]["level"], levels.LEVEL_MINOR)
        self.assertEqual(len(mailer.calls), 1)
        # D11：1 级及以上都播报 QQ 群。
        self.assertEqual(len(qq.calls), 1)

    def test_zero_level_is_published_and_leaves_the_notify_queue(self) -> None:
        """第 16 条：0 级只归档不推送，但要标 pushed 离开队列，不能越积越多。"""
        self.outcome = task_outcome("chat.page", "chat", noise_signals())
        self.SOURCE = "chat"
        self.TASK_ID = "chat.page"
        chat = FakeChat()
        post = FakePost()
        mailer = FakeMailer()
        qq = FakeQq()
        code, output = self.run_pipeline(chat=chat, post=post, mailer=mailer, qq=qq)

        self.assertEqual(code, 0)
        self.assertIn("判读：成功 1", output)
        event = self.events()[0]
        self.assertEqual(event["level"], levels.LEVEL_NOISE)
        self.assertEqual(event["published"], 1)
        self.assertEqual(event["pushed"], 1)
        self.assertEqual(post.payloads[0]["level"], levels.LEVEL_NOISE)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])
        self.assertEqual(store.list_undelivered(self.db()), [])

    def test_notify_queue_archives_zero_level_events(self) -> None:
        """第 16 条：待推送队列里的 0 级事件直接归档，不再每轮重新查出来过滤。"""
        conn = self.db()
        store.upsert_event(conn, {"id": "chat:noise-1", "source": "chat",
                                  "kind": "asset", "level": 0,
                                  "title": "标题", "summary": "摘要"})
        store.set_analysis(conn, "chat:noise-1", {"level": 0}, 0)
        store.mark_published(conn, "chat:noise-1")
        mailer, qq = FakeMailer(), FakeQq()

        done, failures = run._notify_pending(conn, mailer=mailer, qq=qq)

        self.assertEqual((done, failures), (0, []))
        self.assertEqual(int(store.get_event(conn, "chat:noise-1")["pushed"]), 1)
        self.assertEqual(store.list_undelivered(conn), [])
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])

    def test_fingerprint_change_bypasses_ai_and_publishes_level_three(self) -> None:
        # 指纹变化不交给模型：即使 chat 可用也一次都不该调用，级别固定 3 级。
        self.outcome = task_outcome(
            "fingerprint.fp", "fingerprint",
            [{"kind": "fingerprint_change",
              "detail": "deepseek-chat 指纹 fp_a18b46594c… → fp_v41f_0908…",
              "before": "fp_a18b46594c", "after": "fp_v41f_0908"}])
        self.SOURCE = "fingerprint"
        self.TASK_ID = "fingerprint.fp"
        chat = FakeChat()
        post = FakePost()
        mailer = FakeMailer()
        qq = FakeQq()
        code, output = self.run_pipeline(chat=chat, post=post, mailer=mailer, qq=qq)

        self.assertEqual(code, 0)
        self.assertIn("判读：成功 1", output)
        self.assertEqual(chat.calls, 0)
        event = self.events()[0]
        self.assertIsNotNone(event["judged_at"])
        self.assertEqual(event["level"], levels.LEVEL_IMPORTANT)
        self.assertEqual(event["published"], 1)
        self.assertEqual(event["pushed"], 1)
        self.assertEqual(post.payloads[0]["level"], levels.LEVEL_IMPORTANT)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(qq.calls), 1)

    def test_ai_failure_keeps_event_unpublished_and_alerts_once(self) -> None:
        chat = FailingChat()
        post = FakePost()
        mailer = FakeMailer()
        code, _output = self.run_pipeline(chat=chat, post=post, mailer=mailer)

        self.assertEqual(code, 0)
        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        self.assertEqual(event["pushed"], 0)
        self.assertEqual(post.payloads, [])
        self.assertEqual(len(mailer.calls), 1)
        self.assertIn("AI 判读失败", mailer.calls[0][0])
        self.assertEqual(chat.calls, 1)
        conn = self.db()
        self.assertTrue(store.state_get(conn, run.JUDGE_INPUT_PREFIX + event["id"], ""))
        self.assertTrue(store.state_get(conn, run.JUDGE_ALERTED_PREFIX + event["id"], ""))

        # 第二次仍然失败：事件已在告警名单里，不再重复发提醒。
        code, _output = self.run_pipeline(chat=chat, post=post, mailer=mailer)
        self.assertEqual(code, 0)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(self.events()), 1)

    def test_alert_marker_only_set_after_mail_succeeds(self) -> None:
        """D5：告警没送出去就不能记「已提醒」，否则这条事件以后不会再提醒。"""

        class FailingMailer:
            def __init__(self) -> None:
                self.calls: list[tuple[str, str, str]] = []

            def __call__(self, subject: str, text: str, html: str) -> bool:
                self.calls.append((subject, text, html))
                return False

        chat = FailingChat()
        mailer = FailingMailer()
        code, _output = self.run_pipeline(chat=chat, post=FakePost(), mailer=mailer)

        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(mailer.calls), 1)
        event = self.events()[0]
        self.assertFalse(
            store.state_get(self.db(), run.JUDGE_ALERTED_PREFIX + event["id"], ""))

    def test_validation_failure_twice_blocks_publish(self) -> None:
        chat = BadChat()
        post = FakePost()
        mailer = FakeMailer()
        code, _output = self.run_pipeline(chat=chat, post=post, mailer=mailer)

        self.assertEqual(code, 0)
        self.assertEqual(chat.calls, 2)
        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        self.assertEqual(post.payloads, [])
        self.assertEqual(len(mailer.calls), 1)
        self.assertIn("AI 判读失败", mailer.calls[0][0])
        error = store.state_get(self.db(), "judge_error:" + event["id"], "")
        self.assertIn("连续两次未通过校验", error)

    def test_validation_failure_then_retry_succeeds(self) -> None:
        class RetryChat:
            def __init__(self) -> None:
                self.calls = 0
                self.prompts: list[str] = []

            def __call__(self, prompt: str) -> str:
                self.calls += 1
                self.prompts.append(prompt)
                answer = valid_answer(package_from_prompt(prompt))
                if self.calls == 1:
                    answer["summary_points"] = ["太短"]
                return json.dumps(answer, ensure_ascii=False)

        chat = RetryChat()
        post = FakePost()
        mailer = FakeMailer()
        code, _output = self.run_pipeline(chat=chat, post=post, mailer=mailer)

        self.assertEqual(code, 0)
        self.assertEqual(chat.calls, 2)
        self.assertIn("上一次答案未通过纯代码校验", chat.prompts[1])
        event = self.events()[0]
        self.assertIsNotNone(event["judged_at"])
        self.assertEqual(event["published"], 1)
        self.assertEqual(event["pushed"], 1)
        self.assertEqual(len(mailer.calls), 1)

    def test_complete_round_without_changes_creates_no_event(self) -> None:
        self.outcome = task_outcome(self.TASK_ID, self.SOURCE, [],
                                    status=compare.STATUS_UNCHANGED)
        self.assertTrue(self.outcome.complete)
        code, output = self.run_pipeline("--no-judge", chat=FakeChat(),
                                         post=FakePost(), mailer=FakeMailer())

        self.assertEqual(code, 0)
        self.assertIn("确实没变化", output)
        self.assertEqual(self.events(), [])
        conn = self.db()
        report = conn.execute(
            "SELECT complete FROM cycle_reports ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(report["complete"], 1)

    def test_incomplete_round_is_not_reported_as_no_change(self) -> None:
        self.outcome = task_outcome(
            self.TASK_ID, self.SOURCE, [], status=compare.STATUS_UNCHANGED,
            extra=[(compare.STATUS_FETCH_FAILED, "403 没抓到")])
        self.assertFalse(self.outcome.complete)
        code, output = self.run_pipeline("--no-judge", chat=FakeChat(),
                                         post=FakePost(), mailer=FakeMailer())

        self.assertEqual(code, 0)
        self.assertIn("不完整", output)
        self.assertNotIn("确实没变化", output)
        self.assertEqual(self.events(), [])
        conn = self.db()
        report = conn.execute(
            "SELECT complete, detail_json FROM cycle_reports ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(report["complete"], 0)
        detail = json.loads(report["detail_json"])
        self.assertIn({"key": "extra", "status": compare.STATUS_FETCH_FAILED,
                       "detail": "403 没抓到"}, detail["objects"])

    def test_incomplete_round_with_signals_still_records_event(self) -> None:
        """D0-1：没比完也不能把已经发现的变化丢掉；只是不许说「没有变化」。"""
        self.outcome = task_outcome(
            self.TASK_ID, self.SOURCE, app_signals(),
            extra=[(compare.STATUS_FETCH_FAILED, "另一个页面 403")])
        self.assertFalse(self.outcome.complete)
        code, output = self.run_pipeline("--no-judge", chat=FakeChat(),
                                         post=FakePost(), mailer=FakeMailer())

        self.assertEqual(code, 0)
        self.assertIn("已发现的变化照常判读、发布", output)
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]["judged_at"])

    def test_cycle_report_has_one_row_per_object(self) -> None:
        self.outcome = task_outcome(
            self.TASK_ID, self.SOURCE, app_signals(),
            extra=[(compare.STATUS_FETCH_FAILED, "README 解析失败")])
        self.run_pipeline("--no-judge", chat=FakeChat(), post=FakePost(),
                          mailer=FakeMailer())
        conn = self.db()
        report = conn.execute(
            "SELECT detail_json FROM cycle_reports ORDER BY id DESC LIMIT 1"
        ).fetchone()
        objects = json.loads(report["detail_json"])["objects"]
        self.assertEqual(len(objects), 2)
        self.assertEqual(objects[0]["key"], self.TASK_ID)
        self.assertEqual(objects[0]["status"], compare.STATUS_CHANGED)
        self.assertEqual(objects[1]["key"], "extra")
        self.assertEqual(objects[1]["status"], compare.STATUS_FETCH_FAILED)
        self.assertEqual(objects[1]["detail"], "README 解析失败")

    def test_no_judge_switch_skips_ai(self) -> None:
        chat = FailingChat()
        post = FakePost()
        mailer = FakeMailer()
        code, output = self.run_pipeline("--no-judge", chat=chat, post=post,
                                         mailer=mailer)

        self.assertEqual(code, 0)
        self.assertIn("跳过：判读（--no-judge）", output)
        self.assertEqual(chat.calls, 0)
        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        self.assertEqual(post.payloads, [])
        self.assertEqual(mailer.calls, [])

    def test_no_publish_switch_keeps_event_off_site(self) -> None:
        chat = FakeChat()
        post = FakePost()
        mailer = FakeMailer()
        code, output = self.run_pipeline("--no-publish", chat=chat, post=post,
                                         mailer=mailer)

        self.assertEqual(code, 0)
        self.assertIn("跳过：发布（--no-publish）", output)
        event = self.events()[0]
        self.assertIsNotNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        self.assertEqual(post.payloads, [])
        self.assertEqual(mailer.calls, [])

    def test_no_notify_switch_keeps_pushed_false(self) -> None:
        chat = FakeChat()
        post = FakePost()
        mailer = FakeMailer()
        code, output = self.run_pipeline("--no-notify", chat=chat, post=post,
                                         mailer=mailer)

        self.assertEqual(code, 0)
        self.assertIn("跳过：通知（--no-notify）", output)
        event = self.events()[0]
        self.assertEqual(event["published"], 1)
        self.assertEqual(event["pushed"], 0)
        self.assertEqual(len(post.payloads), 1)
        self.assertEqual(mailer.calls, [])

    def test_publish_failure_does_not_block_other_events(self) -> None:
        docs = task_outcome("docs.pages", "docs", price_signals())
        app = task_outcome("app.versions", "app", app_signals())

        def outcome_for(task: dict) -> compare.Outcome:
            return docs if task["id"] == "docs.pages" else app

        self.compare_patch.stop()
        self.compare_patch = mock.patch.object(
            compare, "compare_task",
            side_effect=lambda conn, task, **kwargs: outcome_for(task))
        self.compare_patch.start()
        self.addCleanup(self.compare_patch.stop)

        chat = FakeChat()
        post = FakePost({"docs": (400, '{"ok": false, "rejected": [{"reason": "字段不合法"}]}')})
        mailer = FakeMailer()
        qq = FakeQq()
        args = run._parse_args(["--data-dir", str(self.data_dir), "--force",
                                "--source", "docs", "--source", "app"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run.run_once(args, chat=chat, post=post, mailer=mailer, qq=qq)

        self.assertEqual(code, 0)
        by_source = {event["source"]: event for event in self.events()}
        self.assertEqual(by_source["docs"]["published"], 0)
        self.assertEqual(by_source["app"]["published"], 1)
        self.assertEqual(by_source["app"]["pushed"], 1)
        self.assertEqual(len(post.payloads), 2)
        delivery = json.loads(store.state_get(self.db(), run.DELIVERY_STATE_KEY))
        self.assertEqual(len(delivery["publish_failed"]), 1)
        self.assertEqual(delivery["publish_failed"][0]["id"], by_source["docs"]["id"])

    def test_event_storage_failure_does_not_advance_baseline(self) -> None:
        """D0-1：事件没写进库就不许前进基线，否则这次变化会永久消失。"""
        post = FakePost()
        mailer = FakeMailer()
        with mock.patch.object(store, "upsert_event", side_effect=RuntimeError("db down")):
            code, output = self.run_pipeline("--no-judge", chat=FakeChat(),
                                             post=post, mailer=mailer)

        self.assertEqual(code, 0)
        self.assertIn("事件入库失败", output)
        conn = self.db()
        self.assertEqual(store.state_get(conn, "last_run:" + self.TASK_ID, ""), "")
        report = conn.execute(
            "SELECT complete FROM cycle_reports ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(report["complete"], 0)
        status = conn.execute(
            "SELECT status FROM source_status WHERE source = ?", (self.SOURCE,)).fetchone()
        self.assertEqual(status["status"], "error")
        self.assertEqual(self.events(), [])

    def test_dry_run_never_publishes_or_notifies(self) -> None:
        chat = FakeChat()
        post = FakePost()
        mailer = FakeMailer()
        qq = FakeQq()
        code, output = self.run_pipeline("--dry-run", chat=chat, post=post,
                                         mailer=mailer, qq=qq)

        self.assertEqual(code, 0)
        self.assertIn("跳过：发布（--dry-run）", output)
        self.assertIn("跳过：通知（--dry-run）", output)
        event = self.events()[0]
        self.assertEqual(event["published"], 0)
        self.assertEqual(event["pushed"], 0)
        self.assertEqual(post.payloads, [])
        self.assertEqual(mailer.calls, [])
        self.assertEqual(qq.calls, [])

    def test_same_content_reuses_event_across_day_boundary_within_24h(self) -> None:
        """D38 窗口按 created_at 滑动：跨日但不足 24 小时仍复用同一条事件。

        两次运行必须落在不同日期，才会真正走到 store.find_recent_event；
        同一天重复跑只会命中同一个事件 id，保护不到 24 小时去重。
        """
        post = FakePost()
        mailer = FakeMailer()
        anchor = datetime.now().astimezone() - timedelta(seconds=5)
        first_day = anchor.isoformat(timespec="seconds")
        next_day = (anchor + timedelta(days=1)).isoformat(timespec="seconds")
        with mock.patch.object(compare, "now_iso",
                               side_effect=[first_day, next_day]):
            self.run_pipeline(chat=FakeChat(), post=post, mailer=mailer)
            self.run_pipeline(chat=FakeChat(), post=post, mailer=mailer)

        self.assertEqual(len(self.events()), 1)
        self.assertEqual(len(post.payloads), 1)
        self.assertEqual(len(mailer.calls), 1)

    def test_same_content_after_24h_creates_a_new_event(self) -> None:
        """超过 24 小时后再次出现同内容要重新成条（当前实现的滑动窗口语义）。"""
        post = FakePost()
        mailer = FakeMailer()
        anchor = datetime.now().astimezone() - timedelta(seconds=5)
        first_day = anchor.isoformat(timespec="seconds")
        two_days_later = (anchor + timedelta(days=2)).isoformat(timespec="seconds")
        with mock.patch.object(compare, "now_iso",
                               side_effect=[first_day, two_days_later]):
            self.run_pipeline(chat=FakeChat(), post=post, mailer=mailer)
            self.run_pipeline(chat=FakeChat(), post=post, mailer=mailer)

        self.assertEqual(len(self.events()), 2)
        self.assertEqual(len(post.payloads), 2)

    def test_judge_retry_across_runs_uses_persisted_package(self) -> None:
        post = FakePost()
        mailer = FakeMailer()
        self.run_pipeline(chat=FailingChat(), post=post, mailer=mailer)
        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        self.assertEqual(len(mailer.calls), 1)

        # 下一轮：没有新变化也没关系，待解读事件会用落盘的证据包继续重试。
        self.run_pipeline(chat=FakeChat(), post=post, mailer=mailer)
        event = self.events()[0]
        self.assertIsNotNone(event["judged_at"])
        self.assertEqual(event["published"], 1)
        self.assertEqual(event["pushed"], 1)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(len(mailer.calls), 2)
        self.assertNotIn("AI 判读失败", mailer.calls[-1][0])
        conn = self.db()
        self.assertEqual(store.state_get(conn, run.JUDGE_INPUT_PREFIX + event["id"], ""), "")
        self.assertEqual(store.state_get(conn, run.JUDGE_ALERTED_PREFIX + event["id"], ""), "")


class TaskIsolationTests(DeliveryTestCase):
    """第 5 / 6 条：单个任务或报告落盘出意外，不能带崩整轮。"""

    def _patch_outcomes(self, outcomes: dict) -> None:
        def outcome_for(conn, task, **kwargs):
            if task["id"] in outcomes:
                item = outcomes[task["id"]]
                if isinstance(item, Exception):
                    raise item
                return item
            return task_outcome(task["id"], str(task["id"]).split(".", 1)[0], [])

        self.compare_patch.stop()
        self.compare_patch = mock.patch.object(
            compare, "compare_task", side_effect=outcome_for)
        self.compare_patch.start()
        self.addCleanup(self.compare_patch.stop)

    def _run_both(self, **kwargs):
        args = run._parse_args(["--data-dir", str(self.data_dir), "--force",
                                "--source", "docs", "--source", "app"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run.run_once(args, **kwargs)
        return code, out.getvalue()

    def test_one_task_crash_does_not_abort_round(self) -> None:
        app = task_outcome("app.versions", "app", app_signals())
        self._patch_outcomes({"docs.pages": RuntimeError("基线结构异常"),
                              "app.versions": app})
        post = FakePost()
        mailer = FakeMailer()
        qq = FakeQq()

        code, _output = self._run_both(
            chat=FakeChat(), post=post, mailer=mailer, qq=qq)

        self.assertEqual(code, 0)
        events = {event["source"]: event for event in self.events()}
        self.assertEqual(events["app"]["published"], 1)
        self.assertEqual(events["app"]["pushed"], 1)
        status = store.get_task_status(self.db(), "docs.pages")
        self.assertEqual(status["status"], "error")
        self.assertIn("基线结构异常", status["error"])
        report = self.db().execute(
            "SELECT complete FROM cycle_reports WHERE source = 'docs' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(report["complete"], 0, "任务崩了必须留下不完整报告")

    def test_report_write_failure_does_not_abort_round(self) -> None:
        docs = task_outcome("docs.pages", "docs", price_signals())
        app = task_outcome("app.versions", "app", app_signals())
        self._patch_outcomes({"docs.pages": docs, "app.versions": app})
        post = FakePost()
        mailer = FakeMailer()
        qq = FakeQq()

        with mock.patch.object(store, "record_cycle",
                               side_effect=RuntimeError("db busy")):
            code, _output = self._run_both(
                chat=FakeChat(), post=post, mailer=mailer, qq=qq)

        self.assertEqual(code, 0)
        events = {event["source"]: event for event in self.events()}
        self.assertEqual(events["docs"]["published"], 1)
        self.assertEqual(events["app"]["published"], 1)
        self.assertEqual(events["app"]["pushed"], 1)
        self.assertEqual(len(post.payloads), 2, "报告写失败不影响事件上站")


class HeartbeatRunTests(DeliveryTestCase):
    """第 4 条：没有新事件时也要每轮把来源状态 / 模型目录快照推给站点。"""

    def test_round_without_due_tasks_still_sends_heartbeat(self) -> None:
        post = FakePost()
        mailer = FakeMailer()
        qq = FakeQq()
        code, _output = self.run_pipeline(
            chat=FakeChat(), post=post, mailer=mailer, qq=qq)
        self.assertEqual(code, 0)
        self.assertEqual(len(post.payloads), 1)
        self.assertEqual(len(post.heartbeats), 1, "首轮发布事件后要跟一条心跳")

        # 第二轮：app.versions 间隔未到，没有到点任务，心跳仍必须发。
        args = run._parse_args(
            ["--data-dir", str(self.data_dir), "--source", self.SOURCE])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run.run_once(args, chat=FakeChat(), post=post,
                                mailer=mailer, qq=qq)
        self.assertEqual(code, 0)
        self.assertEqual(len(post.payloads), 1, "间隔未到，不应重复发布事件")
        self.assertEqual(len(post.heartbeats), 2, "没有到点任务也要发心跳")
        body = post.heartbeats[-1]
        self.assertEqual(body["events"], [])
        self.assertTrue(any(status["source"] == "app"
                            for status in body["statuses"]))


class SwitchParsingTests(unittest.TestCase):
    def test_new_switches_are_parsed(self) -> None:
        args = run._parse_args(["--no-judge", "--no-publish", "--no-notify"])
        self.assertTrue(args.no_judge)
        self.assertTrue(args.no_publish)
        self.assertTrue(args.no_notify)


if __name__ == "__main__":
    unittest.main()
