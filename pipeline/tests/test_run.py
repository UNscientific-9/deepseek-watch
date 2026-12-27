"""run.py 的接线测试：信号怎么接进判读、每轮报告里到底存了什么。

这一层的风险不是「算错级别」（级别由判读给），而是「信号没交给判读」或
「把整段正文塞进每轮报告」——前者让影子运行看不出新旧差异，后者会把库撑爆。
后半部分是全链路测试：比对 → 事件 → AI 终审 → 校验 → 上站 → 通知，
全部使用注入的假 chat / post / mailer / qq，不碰真实网络。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from pipeline import (compare, config, evidence, judge, judge_agent, levels, notify,
                       publish, run, store)
from pipeline.tests.support import cleanup, temp_dir


def _capture_run(func, *args, **kwargs):
    """跑一个会打印的函数，返回 (返回值, stdout 文本)——测试只关心输出时用。"""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = func(*args, **kwargs)
    return result, out.getvalue()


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


def docs_signals() -> list[dict]:
    """普通 docs 页面的正文变化：不是 direct 任务，仍走 AI 判读。"""
    return [{
        "kind": "page_text",
        "page": "https://api-docs.deepseek.com/zh-cn/guide/faq/",
        "before": "旧版说明文字",
        "after": "新版说明文字",
    }]


def noise_signals() -> list[dict]:
    return [{
        "kind": "asset_url",
        "asset": "https://chat.deepseek.com/static/a.9ab31f02.js",
        "action": "rename",
        "ref_kind": "script",
        "content_verified": True,
    }]


# 80~220 字的结论（口径 D34 2026-12-03 版），让假答案能直接过 validate。
CONCLUSION = (
    "这是一次页面内容变化：正文措辞与配置项有更新，不涉及价格或计费口径调整。"
    "变化面限于被巡检的页面与前端资源，没有新增或下线接口，也没有新的硬性限制。"
    "本轮比对完整，所有对象都抓到并逐字核对过，变化内容以证据原文为准。"
)


def answer_for_level(level: int) -> dict:
    """造一份能通过形状校验的答案；级别是假模型自己给的。"""
    level = max(0, min(3, int(level or 0)))
    return {
        "level": level,
        "title": "价格页输入价格从每百万 1 元上调到 2 元",
        "summary_points": ["页面内容出现更新，具体变化见分析"],
        "conclusion": CONCLUSION,
        "analysis": {"sections": [{"title": "价格页", "text": "已按原文核对变化内容。"}]},
        "impacts": ["调用方按新价格核对预算"],
        "evidence": [{"claim": "页面内容出现更新", "quote": "x", "locator": "new/a.js:1"}],
        "no_change_check": {"answer": "本轮有实际变化，依据见证据位置。",
                            "basis": ["new/a.js:1"]},
        "major_topic": {"hit": False, "kind": "none", "why": "已逐条复核重大主题。"},
    }


class FakeAgent:
    """把 judge_agent 换成假的：build_workspace 只建目录，run_pi 依次吐出预设答案。

    接缝落在 judge_agent（真实边界是「拉起 judge_agent 拿 analysis.json」），而不是 judge
    内部——这样 validate / 引文核对 / 落库这些真实逻辑仍然被测到。
    级别已经不由代码给，所以「模型判几级」变成这个假 agent 的入参。
    """

    def __init__(self, *answers, level: int = levels.LEVEL_NOTABLE) -> None:
        self.calls = 0
        self.prompts: list[str] = []
        self.level = int(level)
        self._queue = list(answers)

    def build(self, workdir, **kwargs) -> None:
        # 不真的建目录：工作区路径由 config.JUDGE_WORK_ROOT 决定，测试机器上那个
        # POSIX 绝对路径不存在。级别不从这里来（代码不再给级别）。
        return None

    def run_pi(self, workdir, **kwargs) -> dict:
        self.calls += 1
        self.prompts.append(str(kwargs.get("prompt") or ""))
        if self._queue:
            item = self._queue.pop(0)
            return item(self.level) if callable(item) else item
        return answer_for_level(self.level)

    def patches(self):
        return [
            # 全链路测试关心的是「判读之后」：材料配对与 systemd 检查有各自的专项测试，
            # 这里直接放行，否则在 Windows 上没有 systemd-run 一条都判不出来。
            mock.patch.object(judge, "_agent_ready", return_value=True),
            mock.patch.object(judge_agent, "build_workspace", side_effect=self.build),
            mock.patch.object(judge_agent, "run_pi", side_effect=self.run_pi),
        ]


class BadAgent(FakeAgent):
    """每次都交一份标题为空、结构完整的答案：agent 口径下也会被校验打回。"""

    def run_pi(self, workdir, **kwargs) -> dict:
        self.calls += 1
        self.prompts.append(str(kwargs.get("prompt") or ""))
        answer = answer_for_level(self.level)
        answer["title"] = ""
        return answer


class FailingAgent(FakeAgent):
    """判读失败：run_pi 抛异常（judge_agent 起不来 / 超时），由 judge 记错误后返回 None。"""

    def run_pi(self, workdir, **kwargs) -> dict:
        self.calls += 1
        raise RuntimeError("judge_agent 起不来")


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

    def test_decision_leaves_level_to_the_judge(self) -> None:
        """代码不再给级别：level / reasons / by_level 只是「尚未判读」的占位。

        真级别由判读落库时写入（FullChainTests 断言事件行与上站 payload 的 level）。
        """
        outcome = outcome_with([{"kind": "page_text", "page": self.KEY,
                                "before": "13.5 元", "after": "15 元"}])
        decision = run._decision(outcome)
        self.assertEqual(decision["level"], 0)
        self.assertEqual(decision["reasons"], [])
        self.assertEqual(decision["by_level"], {})
        # 事实一条不少：信号数与能定位的字段都要在。
        self.assertEqual(decision["signals_total"], 1)
        self.assertEqual(decision["signals"][0]["kind"], "page_text")
        self.assertEqual(decision["signals"][0]["page"], self.KEY)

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

    def test_signal_view_carries_only_facts(self) -> None:
        """视图里只有事实字段：级别要等判读，这里不能再出现 level。"""
        outcome = outcome_with([{"kind": "asset_url", "asset": "https://x/a.9ab31f02.js",
                                "action": "rename", "ref_kind": "script",
                                "content_verified": True}])
        view = run._decision(outcome)["signals"][0]
        self.assertNotIn("level", view)
        self.assertEqual(view["kind"], "asset_url")
        self.assertEqual(view["asset"], "https://x/a.9ab31f02.js")
        self.assertEqual(view["action"], "rename")

    def test_view_is_capped_but_total_stays_true(self) -> None:
        signals = [{"kind": "new_page", "page": "https://api-docs.deepseek.com/p/%d/" % i}
                   for i in range(45)]
        outcome = outcome_with(signals)
        decision = run._decision(outcome)
        self.assertEqual(len(decision["signals"]), 40)
        self.assertEqual(decision["signals_total"], 45)

    def test_empty_signals_keep_the_placeholder(self) -> None:
        outcome = compare.Outcome(task_id="t", source="docs", cycle_at="now")
        outcome.results.append(compare.ObjectResult(key="k", status=compare.STATUS_UNCHANGED))
        outcome.finalize()
        decision = run._decision(outcome)
        self.assertEqual(decision["signals_total"], 0)
        self.assertEqual(decision["signals"], [])
        self.assertEqual(decision["level"], 0)


class EvidenceWiringTests(unittest.TestCase):
    """事件行保留信号的种类和差异；证据落盘统一见 test_evidence_retention。"""

    def test_event_kind_prefers_banner_signal_over_task_kind(self) -> None:
        """平台公告不能被任务默认的 asset 盖成「前端资源」；没有公告时仍按任务种类走。"""
        # 每行：名称 / 信号 / 期望 kind。
        cases = [
            ("banner_signal_overrides_task_kind",
             {"kind": "banner", "detail": "公告变化"}, "banner"),
            ("asset_signal_keeps_task_kind",
             {"kind": "asset_content", "asset": "https://x/a.js",
              "detail": "内容变化"}, "asset"),
        ]
        for name, signal, kind in cases:
            with self.subTest(case=name):
                outcome = task_outcome("platform.page", "platform", [signal])
                row = run._event_row(
                    "event-1", outcome, {"level": 2},
                    {"id": "platform.page", "label": "平台", "compare": "asset"})
                self.assertEqual(row["kind"], kind)

    def test_event_row_carries_signal_diff(self) -> None:
        outcome = outcome_with([{
            "kind": "page_text", "page": "https://example.test/p",
            "before": "旧价格 1 元", "after": "新价格 2 元",
            "detail": "价格页正文变化",
        }])
        row = run._event_row(
            "event-1", outcome, {"level": 2},
            {"id": "docs.pages", "label": "文档站", "compare": "page"})
        changes = json.loads(row["changes_json"])
        self.assertEqual(len(changes), 1)
        self.assertIn("-旧价格 1 元", changes[0]["diff"])
        self.assertIn("+新价格 2 元", changes[0]["diff"])

    def test_event_row_fills_missing_diff_from_evidence_refs(self) -> None:
        outcome = outcome_with([{"kind": "file_change", "page": "https://example.test/p",
                                  "path": "page.html", "before_sha": "a", "after_sha": "b"}])
        outcome.evidence_refs = {"task": "docs.pages", "source": "docs",
                                  "round": "2026-12-01T00-00-00", "base_version": "2026-11-30T00-00-00"}
        filled = [{"page": "https://example.test/p", "diff": "-旧\n+新"}]
        with mock.patch.object(publish, "fill_change_diffs_from_evidence",
                               return_value=filled) as fill:
            row = run._event_row(
                "event-1", outcome, {"level": 2},
                {"id": "docs.pages", "label": "文档站", "compare": "page"})
        self.assertEqual(fill.call_args.kwargs["refs"]["task"], "docs.pages")
        self.assertEqual(json.loads(row["changes_json"]), filled)


class DryRunGuardTests(unittest.TestCase):
    """R9：演练轮绝不能落到生产数据目录，也不能默认落到任何目录。"""

    def test_dry_run_without_data_dir_is_refused(self) -> None:
        args = mock.Mock(data_dir=None)
        with self.assertRaises(SystemExit):
            run._guard_dry_run(args, config.DEFAULT_DATA_DIR)

    def test_dry_run_on_production_dir_is_refused(self) -> None:
        args = mock.Mock(data_dir=str(config.DEFAULT_DATA_DIR))
        with self.assertRaises(SystemExit):
            run._guard_dry_run(args, config.DEFAULT_DATA_DIR)

    def test_dry_run_on_other_dir_is_allowed(self) -> None:
        other = temp_dir("pipeline-dryrun-")
        self.addCleanup(cleanup, other)
        args = mock.Mock(data_dir=str(other))
        run._guard_dry_run(args, other)  # 不抛异常即通过


class EvidenceBlockingStatusTests(unittest.TestCase):
    """R10：跳过（skipped）的轮次不能拿去转正证据快照。"""

    def test_promotion_follows_final_outcome(self) -> None:
        for status, expected in ((compare.STATUS_SKIPPED, False),
                                 (compare.STATUS_DISABLED, True),
                                 (compare.STATUS_CHANGED, True)):
            with self.subTest(status=status):
                outcome = task_outcome("docs.pages", "docs", [], status=status)
                self.assertEqual(run._evidence_complete_by_source([outcome])["docs"], expected)
                outcome.complete = False  # 抓取成功后事件入库失败，不能二次判成完整
                self.assertFalse(run._evidence_complete_by_source([outcome])["docs"])


class IncompleteStreakAlertTests(unittest.TestCase):
    """R12：连续两轮不完整发一封告警，恢复后自动停。"""

    def setUp(self) -> None:
        self.dir = temp_dir("pipeline-incomplete-alert-")
        self.addCleanup(cleanup, self.dir)

    def _make(self, complete: bool, task_id: str = "docs.pages") -> compare.Outcome:
        outcome = compare.Outcome(task_id=task_id, source="docs",
                                  cycle_at="2026-12-11T15:00:00+08:00")
        if complete:
            outcome.results.append(compare.ObjectResult(
                key="k", status=compare.STATUS_UNCHANGED))
        else:
            outcome.results.append(compare.ObjectResult(
                key="https://x/asset.js", status=compare.STATUS_FETCH_FAILED,
                detail="http: 503"))
            outcome.notes.append("时间预算用完，停在 425/660")
        outcome.finalize()   # complete 由 finalize 定案，不调就永远是 False
        return outcome

    def _run(self, complete: bool) -> list:
        with mock.patch.object(run.notify, "alert", return_value=True) as alert:
            run._incomplete_streak_alerts(
                [self._make(complete)], data_dir=self.dir,
                cycle_at="2026-12-11T15:00:00+08:00", mailer=object(),
                dry_run=False)
        return alert.call_args_list

    def test_first_incomplete_round_is_silent(self) -> None:
        self.assertEqual(self._run(False), [])

    def test_second_incomplete_round_alerts_once(self) -> None:
        self._run(False)
        calls = self._run(False)
        self.assertEqual(len(calls), 1, calls)
        subject, body = calls[0].args
        self.assertIn("docs.pages", subject)
        self.assertIn("https://x/asset.js", body)
        self.assertIn("时间预算用完", body)

    def test_third_incomplete_round_does_not_alert_again(self) -> None:
        self._run(False)
        self._run(False)
        self.assertEqual(self._run(False), [])

    def test_recovery_resets_the_streak(self) -> None:
        self._run(False)
        self._run(False)
        self._run(True)          # 恢复：清空计数与已告标记
        self.assertEqual(self._run(False), [])   # 重新从第 1 轮算
        self.assertEqual(len(self._run(False)), 1)

    def test_dry_run_sends_nothing(self) -> None:
        for _ in range(3):
            with mock.patch.object(run.notify, "alert", return_value=True) as alert:
                run._incomplete_streak_alerts(
                    [self._make(False)], data_dir=self.dir,
                    cycle_at="2026-12-11T15:00:00+08:00", mailer=object(),
                    dry_run=True)
            self.assertEqual(alert.call_args_list, [])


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

    def test_complete_change_says_pending_judgment(self) -> None:
        """有变化就只说「待判读」：报任何数字级别都是代码在替模型下结论。"""
        outcome = outcome_with([{"kind": "fingerprint_change", "detail": "指纹变了"}])
        line = run._format_report(outcome, run._decision(outcome))
        self.assertIn("有变化，待判读", line)
        self.assertNotRegex(line, r"\d 级")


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

    # 2026-12-10 判读分级后 app.versions 走 direct（不调模型），全链路测试的默认任务
    # 改成普通 docs 页面：它不是 direct，仍走 AI 判读，才测得到判读 / 校验 / 重试链路。
    SOURCE = "docs"
    TASK_ID = "docs.pages"
    SIGNALS = docs_signals()

    def setUp(self) -> None:
        self.tmp = temp_dir("run-delivery-")
        self.addCleanup(cleanup, self.tmp)
        self.data_dir = self.tmp
        env = mock.patch.dict(os.environ, {"INGEST_TOKEN": "test-token"})
        env.start()
        self.addCleanup(env.stop)
        # 通知重试的等待在测试里没有意义：邮件失败用例会真睡 2+5 秒。
        self.enterContext(mock.patch.object(notify, "RETRY_DELAYS", (0, 0)))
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

    def run_pipeline(self, *extra: str, agent=None, post=None, mailer=None, qq=None):
        args = run._parse_args(
            ["--data-dir", str(self.data_dir), "--force", "--source", self.SOURCE, *extra])
        with contextlib.ExitStack() as stack:
            for patch in (agent or FakeAgent()).patches():
                stack.enter_context(patch)
            code, output = _capture_run(
                run.run_once, args, post=post, mailer=mailer, qq=qq)
        return code, output

    def agent_rails(self, agent=None):
        """把 judge_agent 换成假实现；直接调 run.run_once 的用例用这个包一层。"""
        stack = contextlib.ExitStack()
        for patch in (agent or FakeAgent()).patches():
            stack.enter_context(patch)
        return stack

    def db(self):
        conn = store.open_db(self.data_dir / config.DB_FILENAME)
        # Windows 上开着的 SQLite 文件会让临时目录删不掉（WinError 32），
        # 这里登记关闭；addCleanup 是后进先出，所以连接一定先于临时目录被清理。
        # 临时目录用 setUp 里的 support.cleanup（rmtree ignore_errors）兜底删除，
        # 但顺序不能反：先关连接、再删目录，否则句柄占着还是删不掉。
        self._tracked_conns = getattr(self, "_tracked_conns", [])
        self._tracked_conns.append(conn)
        self.addCleanup(conn.close)
        return conn

    def fresh_round(self) -> None:
        """表驱动用例每行从空数据目录开始；先关旧连接再删，避免 Windows 文件锁。"""
        for conn in getattr(self, "_tracked_conns", []):
            with contextlib.suppress(Exception):
                conn.close()
        self._tracked_conns = []
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def events(self) -> list[dict]:
        return [dict(row) for row in self.db().execute(
            "SELECT * FROM events ORDER BY created_at").fetchall()]


class FullChainTests(DeliveryTestCase):
    def test_level_one_is_published_and_pushed(self) -> None:
        agent = FakeAgent(level=levels.LEVEL_MINOR)
        post, mailer, qq = FakePost(), FakeMailer(), FakeQq()
        code, output = self.run_pipeline(agent=agent, post=post, mailer=mailer, qq=qq)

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
        """第 16 条：没有群收 0 级时只归档，但要标 pushed 离开队列，不能越积越多。"""
        self.outcome = task_outcome("chat.page", "chat", noise_signals())
        self.SOURCE = "chat"
        self.TASK_ID = "chat.page"
        agent = FakeAgent(level=levels.LEVEL_NOISE)
        post, mailer = FakePost(), FakeMailer()
        code, output = self.run_pipeline(agent=agent, post=post, mailer=mailer, qq=None)

        self.assertEqual(code, 0)
        self.assertIn("判读：成功 1", output)
        event = self.events()[0]
        self.assertEqual(event["level"], levels.LEVEL_NOISE)
        self.assertEqual(event["published"], 1)
        self.assertEqual(event["pushed"], 1)
        self.assertEqual(post.payloads[0]["level"], levels.LEVEL_NOISE)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(store.list_undelivered(self.db()), [])

    def test_notify_queue_archives_zero_level_events(self) -> None:
        """第 16 条：没有群收 0 级时，队列里的 0 级事件归档离开，不每轮重新查。"""
        conn = self.db()
        store.upsert_event(conn, {"id": "chat:noise-1", "source": "chat",
                                  "kind": "asset", "level": 0,
                                  "title": "标题", "summary": "摘要"})
        store.set_analysis(conn, "chat:noise-1", {"level": 0}, 0)
        store.mark_published(conn, "chat:noise-1")
        mailer = FakeMailer()

        done, failures = run._notify_pending(conn, mailer=mailer, qq=None)

        # 0 级事件照样走一次通知流程（由群门槛决定推不推），算处理成功 1 条。
        self.assertEqual((done, failures), (1, []))
        self.assertEqual(int(store.get_event(conn, "chat:noise-1")["pushed"]), 1)
        self.assertEqual(store.list_undelivered(conn), [])
        self.assertEqual(mailer.calls, [])

    def test_notify_queue_calls_qq_card_prepass(self) -> None:
        """qq=None 的生产路径：先批量发卡片，再逐条补邮件并标 pushed。"""
        conn = self.db()
        store.upsert_event(conn, {"id": "chat:card-1", "source": "chat",
                                  "kind": "asset", "level": 1,
                                  "title": "标题", "summary": "摘要"})
        store.set_analysis(conn, "chat:card-1", {
            "level": 1,
            "summary_points": ["页面内容出现更新"],
            "analysis": {"sections": [{"title": "变化", "text": "文案从 A 变成 B。"}]},
            "impacts": ["调用方需要核对"],
        }, 1)
        store.mark_published(conn, "chat:card-1")
        mailer = FakeMailer()

        with mock.patch.object(notify, "notify_qq_cards", return_value=1) as cards:
            done, failures = run._notify_pending(conn, mailer=mailer, qq=None)

        self.assertEqual((done, failures), (1, []))
        cards.assert_called_once()
        self.assertEqual(int(store.get_event(conn, "chat:card-1")["pushed"]), 1)

    def test_notify_queue_can_be_limited_to_given_events(self) -> None:
        """判读服务每分钟一轮：只能发本轮判完的，不能顺手重发整条队列。

        重发整条队列会把通知的 5 次重试上限在 5 分钟内烧完（同上站队列）。
        """
        conn = self.db()
        for event_id in ("chat:keep-1", "chat:skip-1"):
            store.upsert_event(conn, {"id": event_id, "source": "chat",
                                      "kind": "asset", "level": 1,
                                      "title": "标题", "summary": "摘要"})
            store.set_analysis(conn, event_id, {
                "level": 1,
                "summary_points": ["页面内容出现更新"],
                "analysis": {"sections": [{"title": "变化", "text": "文案从 A 变成 B。"}]},
                "impacts": ["调用方需要核对"],
            }, 1)
            store.mark_published(conn, event_id)
        mailer = FakeMailer()

        with mock.patch.object(notify, "notify_qq_cards", return_value=0):
            done, failures = run._notify_pending(
                conn, mailer=mailer, qq=None, event_ids=["chat:keep-1"])

        self.assertEqual((done, failures), (1, []))
        self.assertEqual(int(store.get_event(conn, "chat:keep-1")["pushed"]), 1)
        self.assertEqual(int(store.get_event(conn, "chat:skip-1")["pushed"]), 0)

    def test_fingerprint_change_bypasses_ai_and_publishes_level_three(self) -> None:
        # 指纹变化不交给模型：即使 chat 可用也一次都不该调用，级别固定 3 级。
        self.outcome = task_outcome(
            "fingerprint.fp", "fingerprint",
            [{"kind": "fingerprint_change",
              "detail": "deepseek-chat 指纹 fp_a18b46594c… → fp_v41f_0908…",
              "before": "fp_a18b46594c", "after": "fp_v41f_0908"}])
        self.SOURCE = "fingerprint"
        self.TASK_ID = "fingerprint.fp"
        agent = FakeAgent()
        post, mailer, qq = FakePost(), FakeMailer(), FakeQq()
        with mock.patch.object(run, "_agent_material_for_event") as material, \
                mock.patch.object(run.evidence_gaps, "evidence_token") as token:
            code, output = self.run_pipeline(agent=agent, post=post, mailer=mailer, qq=qq)
        material.assert_not_called()
        token.assert_not_called()

        self.assertEqual(code, 0)
        self.assertIn("判读：成功 1", output)
        self.assertEqual(agent.calls, 0)
        event = self.events()[0]
        self.assertIsNotNone(event["judged_at"])
        self.assertEqual(event["level"], levels.LEVEL_IMPORTANT)
        self.assertEqual(event["published"], 1)
        self.assertEqual(event["pushed"], 1)
        self.assertEqual(post.payloads[0]["level"], levels.LEVEL_IMPORTANT)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(qq.calls), 1)

    def test_ai_failure_keeps_event_unpublished_and_alerts_once(self) -> None:
        agent = FailingAgent()
        post, mailer = FakePost(), FakeMailer()
        code, _output = self.run_pipeline(agent=agent, post=post, mailer=mailer)

        self.assertEqual(code, 0)
        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        self.assertEqual(event["pushed"], 0)
        self.assertEqual(post.payloads, [])
        self.assertEqual(len(mailer.calls), 1)
        self.assertIn("AI 判读失败", mailer.calls[0][0])
        self.assertEqual(agent.calls, 1)
        conn = self.db()
        self.assertTrue(store.state_get(conn, run.JUDGE_INPUT_PREFIX + event["id"], ""))
        self.assertTrue(store.state_get(conn, run.JUDGE_ALERTED_PREFIX + event["id"], ""))

        # 第二次仍然失败：事件已在告警名单里，不再重复发提醒。
        code, _output = self.run_pipeline(agent=agent, post=post, mailer=mailer)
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

        agent = FailingAgent()
        mailer = FailingMailer()
        code, _output = self.run_pipeline(agent=agent, post=FakePost(), mailer=mailer)

        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(mailer.calls), 1)
        event = self.events()[0]
        self.assertFalse(
            store.state_get(self.db(), run.JUDGE_ALERTED_PREFIX + event["id"], ""))

    def test_validation_failure_blocks_publish_without_retry(self) -> None:
        """答案格式不合格：本轮不上站，事件留在待判读队列等下一轮。

        2026-12-10 用户拍板删掉「同轮带校验意见再跑一次」：同材料同模型重来一遍
        必然犯同一个错，只会白花一次调用。
        """
        agent = BadAgent()
        post, mailer = FakePost(), FakeMailer()
        code, _output = self.run_pipeline(agent=agent, post=post, mailer=mailer)

        self.assertEqual(code, 0)
        self.assertEqual(agent.calls, 1)
        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        self.assertEqual(event["published"], 0)
        self.assertEqual(post.payloads, [])
        self.assertEqual(len(mailer.calls), 1)
        self.assertIn("AI 判读失败", mailer.calls[0][0])
        error = store.state_get(self.db(), "judge_error:" + event["id"], "")
        self.assertIn("答案格式不合格", error)

    def test_complete_round_without_changes_creates_no_event(self) -> None:
        self.outcome = task_outcome(self.TASK_ID, self.SOURCE, [],
                                    status=compare.STATUS_UNCHANGED)
        self.assertTrue(self.outcome.complete)
        code, output = self.run_pipeline("--no-judge", post=FakePost(), mailer=FakeMailer())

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
        code, output = self.run_pipeline("--no-judge", post=FakePost(), mailer=FakeMailer())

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
        code, output = self.run_pipeline("--no-judge", post=FakePost(), mailer=FakeMailer())

        self.assertEqual(code, 0)
        self.assertIn("已发现的变化照常判读、发布", output)
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]["judged_at"])

    def test_cycle_report_has_one_row_per_object(self) -> None:
        self.outcome = task_outcome(
            self.TASK_ID, self.SOURCE, app_signals(),
            extra=[(compare.STATUS_FETCH_FAILED, "README 解析失败")])
        self.run_pipeline("--no-judge", post=FakePost(),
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

    def test_switches_skip_the_expected_stage(self) -> None:
        """--no-judge / --no-publish / --no-notify / --dry-run 各自只关掉对应阶段。"""
        # 每行：名称 / 参数 / chat 类 / 跳过提示 / chat 次数 / 是否已判读 /
        #        published / pushed / post 数 / mail 数 / qq 数（None=不查）。
        cases = [
            ("no_judge", ("--no-judge",), FailingAgent, ["跳过：判读（--no-judge）"],
             0, False, 0, 0, 0, 0, None),
            ("no_publish", ("--no-publish",), FakeAgent, ["跳过：发布（--no-publish）"],
             1, True, 0, 0, 0, 0, None),
            ("no_notify", ("--no-notify",), FakeAgent, ["跳过：通知（--no-notify）"],
             1, True, 1, 0, 1, 0, None),
            ("dry_run", ("--dry-run",), FakeAgent,
             ["跳过：发布（--dry-run）", "跳过：通知（--dry-run）"],
             1, True, 0, 0, 0, 0, 0),
        ]
        for (name, args, agent_cls, skips, agent_calls, judged, published,
             pushed, post_count, mail_count, qq_count) in cases:
            with self.subTest(case=name):
                self.fresh_round()
                agent = agent_cls()
                post, mailer, qq = FakePost(), FakeMailer(), FakeQq()
                code, output = self.run_pipeline(
                    *args, agent=agent, post=post, mailer=mailer, qq=qq)

                self.assertEqual(code, 0)
                for fragment in skips:
                    self.assertIn(fragment, output)
                self.assertEqual(agent.calls, agent_calls)
                event = self.events()[0]
                if judged:
                    self.assertIsNotNone(event["judged_at"])
                else:
                    self.assertIsNone(event["judged_at"])
                self.assertEqual(event["published"], published)
                self.assertEqual(event["pushed"], pushed)
                self.assertEqual(len(post.payloads), post_count)
                self.assertEqual(len(mailer.calls), mail_count)
                if qq_count is not None:
                    self.assertEqual(len(qq.calls), qq_count)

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

        agent = FakeAgent()
        post = FakePost({"docs": (400, '{"ok": false, "rejected": [{"reason": "字段不合法"}]}')})
        mailer = FakeMailer()
        qq = FakeQq()
        args = run._parse_args(["--data-dir", str(self.data_dir), "--force",
                                "--source", "docs", "--source", "app"])
        with self.agent_rails(agent):
            code, _output = _capture_run(
                run.run_once, args, post=post, mailer=mailer, qq=qq)

        # D30：上站失败必须让整轮退出码非零，否则 systemd 永远 success。
        self.assertEqual(code, run.EXIT_ROUND_FAILED)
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
        post, mailer = FakePost(), FakeMailer()
        with mock.patch.object(store, "upsert_event", side_effect=RuntimeError("db down")):
            code, output = self.run_pipeline("--no-judge", post=post, mailer=mailer)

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

    def test_same_content_dedup_window(self) -> None:
        """D38 滑动 24 小时窗口：跨日但不足 24 小时复用同一条，超过 24 小时重新成条。

        两次运行必须落在不同日期，才会真正走到 store.find_recent_event；
        同一天重复跑只会命中同一个事件 id，保护不到 24 小时去重。
        """
        # 每行：名称 / 第二次相隔天数 / 期望事件数 / 期望上站数 / 期望邮件数（None=不查）。
        cases = [
            ("within_24h_across_day_boundary", 1, 1, 1, 1),
            ("after_24h", 2, 2, 2, None),
        ]
        for name, days, event_count, payload_count, mail_count in cases:
            with self.subTest(case=name):
                self.fresh_round()
                post, mailer = FakePost(), FakeMailer()
                anchor = datetime.now().astimezone() - timedelta(seconds=5)
                first_day = anchor.isoformat(timespec="seconds")
                later = (anchor + timedelta(days=days)).isoformat(timespec="seconds")
                with mock.patch.object(compare, "now_iso",
                                       side_effect=[first_day, later]):
                    self.run_pipeline(post=post, mailer=mailer)
                    self.run_pipeline(post=post, mailer=mailer)

                self.assertEqual(len(self.events()), event_count)
                self.assertEqual(len(post.payloads), payload_count)
                if mail_count is not None:
                    self.assertEqual(len(mailer.calls), mail_count)

    def test_judge_retry_across_runs_uses_persisted_package(self) -> None:
        post, mailer = FakePost(), FakeMailer()
        self.run_pipeline(agent=FailingAgent(), post=post, mailer=mailer)
        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        self.assertEqual(len(mailer.calls), 1)

        # 下一轮：没有新变化也没关系，待解读事件会用落盘的证据包继续重试。
        self.run_pipeline(post=post, mailer=mailer)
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


class PublishRetryTests(DeliveryTestCase):
    """D30：上站失败要重试、要告警、到上限转死信，退出码不能静默。"""

    def setUp(self) -> None:
        super().setUp()
        # 发布重试的退避在测试里没有意义：3 次尝试会真睡 2+5 秒。
        self.enterContext(mock.patch.object(publish, "RETRY_DELAYS", (0, 0)))

    def _fail_post(self) -> FakePost:
        return FakePost({self.SOURCE: (500, '{"ok": false, "error": "server down"}')})

    def test_failure_keeps_event_and_returns_non_zero(self) -> None:
        post = self._fail_post()
        code, output = self.run_pipeline(post=post,
                                         mailer=FakeMailer(), qq=FakeQq())
        self.assertEqual(code, run.EXIT_ROUND_FAILED)
        self.assertIn("发布：成功 0，失败 1", output)
        event = self.events()[0]
        self.assertEqual(event["published"], 0)
        conn = self.db()
        self.assertEqual(
            store.state_get(conn, run.PUBLISH_ATTEMPTS_PREFIX + event["id"]), "1")
        self.assertEqual(store.state_get(conn, run.PUBLISH_DEAD_PREFIX + event["id"]), "")

    def test_retries_stop_after_max_attempts_and_mark_dead(self) -> None:
        post = self._fail_post()
        mailer = FakeMailer()
        for _ in range(config.PUBLISH_MAX_ATTEMPTS):
            code, _output = self.run_pipeline(post=post,
                                              mailer=mailer, qq=FakeQq())
            self.assertEqual(code, run.EXIT_ROUND_FAILED)
        event = self.events()[0]
        conn = self.db()
        self.assertEqual(
            store.state_get(conn, run.PUBLISH_ATTEMPTS_PREFIX + event["id"]),
            str(config.PUBLISH_MAX_ATTEMPTS))
        self.assertTrue(store.state_get(conn, run.PUBLISH_DEAD_PREFIX + event["id"]))

        # 死信后不再打站点，也不再让整轮失败；状态页能看到「死信 1 条」。
        before = len(post.payloads)
        code, output = self.run_pipeline(post=post,
                                         mailer=FakeMailer(), qq=FakeQq())
        self.assertEqual(code, run.EXIT_OK)
        self.assertEqual(len(post.payloads), before)
        self.assertIn("死信：1 条", output)

        # 死信只告警一次，不每轮重复发信。
        subjects = [subject for subject, _text, _html in mailer.calls]
        self.assertEqual(sum("已达重试上限" in subject for subject in subjects), 1)

    def test_success_clears_attempts_and_dead_state(self) -> None:
        self.run_pipeline(post=self._fail_post(),
                          mailer=FakeMailer(), qq=FakeQq())
        code, _output = self.run_pipeline(post=FakePost(),
                                          mailer=FakeMailer(), qq=FakeQq())
        self.assertEqual(code, run.EXIT_OK)
        event = self.events()[0]
        self.assertEqual(event["published"], 1)
        conn = self.db()
        self.assertEqual(store.state_get(conn, run.PUBLISH_ATTEMPTS_PREFIX + event["id"]), "")
        self.assertEqual(store.state_get(conn, run.PUBLISH_DEAD_PREFIX + event["id"]), "")

    def test_heartbeat_counts_rejected_and_dead(self) -> None:
        post = self._fail_post()
        self.run_pipeline(post=post, mailer=FakeMailer(), qq=FakeQq())
        conn = self.db()
        meta = publish.build_heartbeat(conn, self.data_dir)["meta"]
        self.assertEqual(meta["rejected_count"], 1)
        self.assertEqual(meta["dead_letter_count"], 0)
        self.assertEqual(meta["backlog_count"], 1)
        for _ in range(config.PUBLISH_MAX_ATTEMPTS - 1):
            self.run_pipeline(post=post, mailer=FakeMailer(), qq=FakeQq())
        meta = publish.build_heartbeat(conn, self.data_dir)["meta"]
        self.assertEqual(meta["rejected_count"], 0)
        self.assertEqual(meta["dead_letter_count"], 1)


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
        return _capture_run(run.run_once, args, **kwargs)

    def test_one_task_crash_does_not_abort_round(self) -> None:
        app = task_outcome("app.versions", "app", app_signals())
        self._patch_outcomes({"docs.pages": RuntimeError("基线结构异常"),
                              "app.versions": app})
        post, mailer, qq = FakePost(), FakeMailer(), FakeQq()

        code, _output = self._run_both(
            post=post, mailer=mailer, qq=qq)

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
        post, mailer, qq = FakePost(), FakeMailer(), FakeQq()

        with self.agent_rails(), mock.patch.object(
                store, "record_cycle", side_effect=RuntimeError("db busy")):
            code, _output = self._run_both(
                post=post, mailer=mailer, qq=qq)

        self.assertEqual(code, 0)
        events = {event["source"]: event for event in self.events()}
        self.assertEqual(events["docs"]["published"], 1)
        self.assertEqual(events["app"]["published"], 1)
        self.assertEqual(events["app"]["pushed"], 1)
        self.assertEqual(len(post.payloads), 2, "报告写失败不影响事件上站")


class HeartbeatRunTests(DeliveryTestCase):
    """第 4 条：没有新事件时也要每轮把来源状态 / 模型目录快照推给站点。"""

    def test_round_without_due_tasks_still_sends_heartbeat(self) -> None:
        post, mailer, qq = FakePost(), FakeMailer(), FakeQq()
        code, _output = self.run_pipeline(
            post=post, mailer=mailer, qq=qq)
        self.assertEqual(code, 0)
        self.assertEqual(len(post.payloads), 1)
        self.assertEqual(len(post.heartbeats), 1, "首轮发布事件后要跟一条心跳")

        # 第二轮：docs.pages 间隔未到，没有到点任务，心跳仍必须发。
        args = run._parse_args(
            ["--data-dir", str(self.data_dir), "--source", self.SOURCE])
        code, _output = _capture_run(
            run.run_once, args, post=post, mailer=mailer, qq=qq)
        self.assertEqual(code, 0)
        self.assertEqual(len(post.payloads), 1, "间隔未到，不应重复发布事件")
        self.assertEqual(len(post.heartbeats), 2, "没有到点任务也要发心跳")
        body = post.heartbeats[-1]
        self.assertEqual(body["events"], [])
        self.assertTrue(any(status["source"] == self.SOURCE
                            for status in body["statuses"]))


class AppPlatformEventSplitTests(unittest.TestCase):
    """D31：App 的 iOS / Android 同一轮都变化时，必须各自成一条事件。"""

    CYCLE = "2026-12-02T10:00:00+08:00"

    def setUp(self) -> None:
        self._tmp = temp_dir("run-db-")
        self.addCleanup(cleanup, self._tmp)
        self.conn = store.open_db(self._tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)
        self.task = {"id": "app.versions", "compare": "app", "label": "手机 App 版本"}

    def store_outcome(self, signal: dict) -> None:
        outcome = compare.Outcome(task_id="app.versions", source="app",
                                  cycle_at=self.CYCLE)
        outcome.results.append(compare.ObjectResult(key=signal["platform"], status=compare.STATUS_CHANGED,
                                                   signals=[signal]))
        outcome.total = 1
        outcome.covered = 1
        outcome.finalize()
        with mock.patch.object(run.judge, "build_package", return_value={}):
            run._store_events(self.conn, outcome, {"level": 1}, self.task, self.CYCLE)

    def test_two_platforms_are_stored_as_two_events(self) -> None:
        outcome = compare.Outcome(task_id="app.versions", source="app",
                                  cycle_at=self.CYCLE)
        # 与 _compare_app 的真实形状一致：两个渠道各一条结果，信号挂在 summary 上。
        outcome.results.append(compare.ObjectResult(
            key="ios/app-store", status=compare.STATUS_CHANGED))
        outcome.results.append(compare.ObjectResult(
            key="android/tencent", status=compare.STATUS_CHANGED))
        outcome.results.append(compare.ObjectResult(key="summary", status=compare.STATUS_CHANGED, signals=[
            {"kind": "app_version", "platform": "ios", "version": "2.1.0",
             "sources": ["ios/app-store"], "detail": "iOS App Store → 2.1.0"},
            {"kind": "app_version", "platform": "android", "version": "2.1.0",
             "sources": ["android/tencent"], "detail": "Android 应用宝 → 2.1.0"},
        ]))
        outcome.total = 3
        outcome.covered = 3
        outcome.finalize()
        with mock.patch.object(run.judge, "build_package", return_value={}):
            run._store_events(self.conn, outcome, {"level": 1}, self.task, self.CYCLE)

        rows = [dict(row) for row in self.conn.execute(
            "SELECT * FROM events ORDER BY id").fetchall()]
        self.assertEqual(len(rows), 2)
        platforms = sorted(json.loads(row["structured_json"]).get("platform") for row in rows)
        self.assertEqual(platforms, ["android", "ios"])
        for row in rows:
            payload = json.loads(row["structured_json"])
            self.assertEqual(len(payload["sources"]), 1)

    def test_single_platform_stays_one_event(self) -> None:
        self.store_outcome({"kind": "app_version", "platform": "ios",
                            "version": "2.1.0", "sources": ["ios/app-store"],
                            "detail": "iOS App Store → 2.1.0"})
        rows = self.conn.execute("SELECT * FROM events").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["structured_json"])["platform"], "ios")


class EvidencePointerTests(unittest.TestCase):
    """D39 补口（2026-12-09）：事件要能回查「当时那份原件」和「当时给了模型什么」。"""

    CYCLE = "2026-12-09T10:00:00+08:00"

    def setUp(self) -> None:
        self._tmp = temp_dir("run-evidence-")
        self.addCleanup(cleanup, self._tmp)
        self.conn = store.open_db(self._tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)
        self.task = {"id": "docs.pages", "compare": "page", "label": "文档页面"}
        evidence.configure(str(self._tmp))
        self.addCleanup(evidence.configure, config.DEFAULT_DATA_DIR)

    def _make_outcome(self):
        # 不能叫 _outcome：unittest.TestCase 自己用这个名字存执行结果。
        outcome = compare.Outcome(task_id="docs.pages", source="docs",
                                  cycle_at=self.CYCLE)
        outcome.results.append(compare.ObjectResult(
            key="https://api-docs.deepseek.com/zh-cn/a/", status=compare.STATUS_CHANGED,
            signals=[{"kind": "page_text",
                      "page": "https://api-docs.deepseek.com/zh-cn/a/",
                      "before": "旧正文", "after": "新正文"}]))
        outcome.total = 1
        outcome.covered = 1
        outcome.evidence_blobs = [{"path": "docs.pages/page/a.json",
                                  "data": b'{"text": "x"}'}]
        outcome.finalize()
        return outcome

    def _store(self, outcome):
        package = {"task_id": "docs.pages", "source": "docs", "complete": True,
                   "signals": [{"kind": "page_text"}], "rule": {"level": 1},
                   "notes": [], "incomplete": []}
        with mock.patch.object(run.judge, "build_package", return_value=package):
            return run._store_events(self.conn, outcome, {"level": 1},
                                     self.task, self.CYCLE)

    def test_pointer_and_bundle_path_are_recorded(self) -> None:
        outcome = self._make_outcome()
        self.assertTrue(run._save_evidence(outcome, full=False, cycle_at=self.CYCLE))
        event_ids = self._store(outcome)
        self.assertEqual(len(event_ids), 1)
        event = store.get_event(self.conn, event_ids[0])
        ref = json.loads(event["evidence_json"])
        self.assertEqual(ref["source"], "docs")
        self.assertEqual(ref["stage"], "pending")
        self.assertEqual(ref["task"], "docs.pages")
        self.assertEqual(len(ref["files"]), 1)
        self.assertEqual(len(ref["files"][0]["sha256"]), 64)
        # 事件包路径只由事件 id 决定；包本身要等判读成功（工作区存在）才落盘，
        # 事件刚建时还不能有文件。
        self.assertEqual(ref["bundle"], evidence.bundle_rel(event_ids[0]))
        self.assertTrue(ref["bundle"].startswith("bundles/"))
        self.assertFalse(evidence.bundle_path(event_ids[0]).exists())
        # 指针能解析到当时那份原件
        resolved = evidence.resolve_ref(ref)
        self.assertTrue(resolved[0]["found"])

    def test_cli_prints_pointer_and_bundle(self) -> None:
        outcome = self._make_outcome()
        run._save_evidence(outcome, full=False, cycle_at=self.CYCLE)
        event_ids = self._store(outcome)
        # 判读成功后事件包才存在：这里手工存一份，模拟判读完成
        workdir = self._tmp / "judge-work"
        (workdir / "old").mkdir(parents=True)
        (workdir / "old" / "a.txt").write_text("旧正文", encoding="utf-8")
        evidence.save_bundle(event_ids[0], workdir)
        code, text = _capture_run(
            run._print_evidence_event, self.conn, event_ids[0])
        self.assertEqual(code, 0)
        self.assertIn("原件轮次", text)
        self.assertIn("事件包：", text)
        self.assertIn("硬链接", text)
        self.assertIn("✓", text)

    def test_cli_reports_missing_event(self) -> None:
        code, _output = _capture_run(run._print_evidence_event, self.conn, "nope")
        self.assertEqual(code, 2)

    def test_full_round_pointer_uses_candidate_stage(self) -> None:
        outcome = self._make_outcome()
        self.assertTrue(run._save_evidence(outcome, full=True, cycle_at=self.CYCLE))
        event_ids = self._store(outcome)
        ref = json.loads(store.get_event(self.conn, event_ids[0])["evidence_json"])
        self.assertEqual(ref["stage"], "candidate")
        # 候选还没转正，但候选目录里的原件已经能解析到
        self.assertTrue(ref["round"])
        resolved = evidence.resolve_ref(ref)
        self.assertTrue(resolved[0]["found"])

    def test_backup_cli_creates_then_skips(self) -> None:
        outcome = self._make_outcome()
        run._save_evidence(outcome, full=False, cycle_at=self.CYCLE)
        first, text = _capture_run(run._print_backup, evidence.snapshot())
        self.assertEqual(first, 0)
        self.assertIn("证据快照已生成", text)
        second, text = _capture_run(run._print_backup, evidence.snapshot())
        self.assertEqual(second, 0)
        self.assertIn("已经拍过", text)


class ReleaseBackfillTests(unittest.TestCase):
    """D2：官方先发版本、后补说明时，回填同一条事件，不新建同版本事件。"""

    CYCLE = "2026-12-02T10:00:00+08:00"
    LATE = "2026-12-02T11:00:00+08:00"
    TASK = {"id": "harness.release", "compare": "release",
            "label": "DSH 发版（GitHub release）"}
    NOTES = {"blocks": [{"type": "heading", "text": "新功能"},
                        {"type": "bullet", "text": "支持更长的上下文"}]}

    def setUp(self) -> None:
        self._tmp = temp_dir("run-db-")
        self.addCleanup(cleanup, self._tmp)
        self.conn = store.open_db(self._tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)

    def store_signal(self, signal: dict, cycle_at: str) -> mock.MagicMock:
        outcome = compare.Outcome(task_id="harness.release", source="harness",
                                  cycle_at=cycle_at)
        outcome.results.append(compare.ObjectResult(
            key="releases", status=compare.STATUS_CHANGED, signals=[signal]))
        outcome.total = 1
        outcome.covered = 1
        outcome.finalize()
        with mock.patch.object(run.judge, "build_package", return_value={}) as builder:
            run._store_events(self.conn, outcome, {"level": 3}, self.TASK, cycle_at)
        return builder

    def rows(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM events ORDER BY created_at").fetchall()]

    def test_late_notes_backfill_the_same_event(self) -> None:
        self.store_signal({"kind": "release", "tag": "dsh-v0.3.0",
                           "detail": "新版本 dsh-v0.3.0"}, self.CYCLE)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        event_id = str(rows[0]["id"])
        self.assertNotIn("release_note", json.loads(rows[0]["structured_json"]))
        # 第一轮判读 + 上站完成：回填时这些结论都不能被动到。
        store.set_analysis(self.conn, event_id,
                           {"summary_points": ["0.3.0 已发布"]}, 3)
        store.mark_published(self.conn, event_id)
        store.mark_pushed(self.conn, event_id)
        judged_at = store.get_event(self.conn, event_id)["judged_at"]

        builder = self.store_signal(
            {"kind": "release", "tag": "dsh-v0.3.0",
             "detail": "新版本 dsh-v0.3.0", "release_note": self.NOTES}, self.LATE)

        rows = self.rows()
        self.assertEqual(len(rows), 1, "补说明不能多出一条同版本事件")
        row = store.get_event(self.conn, event_id)
        self.assertEqual(row["id"], event_id)
        self.assertEqual(row["published"], 0, "回填后要重新上站（站点 upsert 更新原事件）")
        self.assertEqual(row["judged_at"], judged_at, "判读结论不动，不重新判读")
        self.assertEqual(row["analysis_json"],
                         json.dumps({"summary_points": ["0.3.0 已发布"]},
                                    ensure_ascii=False))
        self.assertEqual(row["pushed"], 1, "已经播报过的不重复推送")
        structured = json.loads(row["structured_json"])
        self.assertEqual(structured["tag"], "dsh-v0.3.0")
        self.assertEqual(structured["release_note"], self.NOTES)
        builder.assert_not_called()

    def test_backfill_stays_inside_the_24_hour_window(self) -> None:
        """超过 24 小时的旧事件不回填：窗口外的补充说明算一条新变化。

        created_at 是真实写入时间，所以用「晚两天的 cycle_at」把 since 推到未来，
        等价于「旧事件已经出了 24 小时窗口」（和 find_recent_event 既有用法一致）。
        """
        anchor = datetime.now().astimezone() - timedelta(seconds=5)
        self.store_signal({"kind": "release", "tag": "dsh-v0.3.0",
                           "detail": "新版本 dsh-v0.3.0"},
                          anchor.isoformat(timespec="seconds"))
        self.store_signal(
            {"kind": "release", "tag": "dsh-v0.3.0",
             "detail": "新版本 dsh-v0.3.0", "release_note": self.NOTES},
            (anchor + timedelta(days=2)).isoformat(timespec="seconds"))
        self.assertEqual(len(self.rows()), 2)

    def test_unrelated_tag_is_not_backfilled(self) -> None:
        self.store_signal({"kind": "release", "tag": "dsh-v0.3.0",
                           "detail": "新版本 dsh-v0.3.0"}, self.CYCLE)
        self.store_signal({"kind": "release", "tag": "dsh-v0.3.1",
                           "detail": "新版本 dsh-v0.3.1", "release_note": self.NOTES},
                          self.LATE)
        rows = self.rows()
        self.assertEqual(len(rows), 2, "不同版本是两条独立事件")
        self.assertEqual(
            sorted(json.loads(row["structured_json"])["tag"] for row in rows),
            ["dsh-v0.3.0", "dsh-v0.3.1"])


class SwitchParsingTests(unittest.TestCase):
    def test_new_switches_are_parsed(self) -> None:
        args = run._parse_args(["--no-judge", "--no-publish", "--no-notify"])
        self.assertTrue(args.no_judge)
        self.assertTrue(args.no_publish)
        self.assertTrue(args.no_notify)


class OrphanJudgeInputTests(unittest.TestCase):
    """F-07 防护：判读材料还在、events 行缺失时要发现并只告警一次。"""

    def setUp(self) -> None:
        self.tmp = temp_dir("run-orphan-")
        self.addCleanup(cleanup, self.tmp)
        self.data_dir = self.tmp
        self.conn = store.open_db(self.data_dir / config.DB_FILENAME)
        self.addCleanup(self.conn.close)

    def _add_event(self, event_id: str = "pipeline:chat:x:1") -> str:
        store.upsert_event(self.conn, {"id": event_id, "source": "chat",
                                       "kind": "page", "level": 1,
                                       "title": "t", "summary": "s"})
        return event_id

    def test_orphan_is_detected_and_alerted_once(self) -> None:
        event_id = "pipeline:chat:x:1"
        store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + event_id, "{}")
        with mock.patch.object(run.logger, "warning") as warn:
            self.assertEqual(
                run._report_orphan_judge_inputs(self.conn, cycle_at="c1"), 1)
        self.assertEqual(warn.call_count, 1, "第一次发现孤儿必须告警")
        with mock.patch.object(run.logger, "warning") as warn:
            self.assertEqual(
                run._report_orphan_judge_inputs(self.conn, cycle_at="c2"), 1)
        self.assertEqual(warn.call_count, 0, "同一孤儿不能每轮重复刷日志")
        self.assertTrue(store.state_get(
            self.conn, run.ORPHAN_ALERTED_PREFIX + event_id, ""))

        # 事件行回来（人工恢复）后告警标记要清掉，下次再丢还能再报。
        self._add_event(event_id)
        self.assertEqual(
            run._report_orphan_judge_inputs(self.conn, cycle_at="c3"), 0)
        self.assertEqual(store.state_get(
            self.conn, run.ORPHAN_ALERTED_PREFIX + event_id, ""), "")

    def test_present_event_is_not_orphan(self) -> None:
        event_id = self._add_event()
        store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + event_id, "{}")
        self.assertEqual(run._scan_orphan_judge_inputs(self.conn), [])
        self.assertEqual(
            run._report_orphan_judge_inputs(self.conn, cycle_at="c"), 0)

    def test_scan_and_cleanup_are_confined_to_literal_prefixes(self) -> None:
        for key in ("judge-input:wrong", "JUDGE_INPUT:wrong", run.JUDGE_INPUT_PREFIX,
                    "orphan-alerted:keep", "ORPHAN_ALERTED:keep",
                    run.ORPHAN_ALERTED_PREFIX + "stale"):
            store.state_set(self.conn, key, "1")
        for event_id in ("z", "a", "汉&[1]"):
            store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + event_id, "{}")
        # SQLite TEXT 可含 NUL，不能因数据库按文本截取时中断而把一个已有事件报成孤儿。
        self._add_event("a\0b")
        store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + "a\0b", "{}")
        self.assertEqual(run._scan_orphan_judge_inputs(self.conn), ["a", "z", "汉&[1]"])
        with self.assertLogs(run.logger, level="WARNING") as logs:
            self.assertEqual(run._report_orphan_judge_inputs(self.conn, cycle_at="c1"), 3)
        self.assertEqual(len(logs.records), 3)
        for key in ("orphan-alerted:keep", "ORPHAN_ALERTED:keep"):
            self.assertEqual(store.state_get(self.conn, key), "1")
        self.assertEqual(store.state_get(self.conn, run.ORPHAN_ALERTED_PREFIX + "stale"), "")

    def test_scan_supports_all_sqlite_encodings_and_python_sort_order(self) -> None:
        for encoding in ("UTF-8", "UTF-16le", "UTF-16be"):
            with self.subTest(encoding=encoding), contextlib.closing(sqlite3.connect(":memory:")) as db:
                db.row_factory = sqlite3.Row
                db.execute(f"PRAGMA encoding = '{encoding}'")
                db.executescript(store.SCHEMA)
                missing = ["😀", "一", "a\0x", "\ue000", "Ω", "a"]
                present = ["样例", "😀ok", "a\0b"]
                for event_id in present:
                    store.upsert_event(db, {"id": event_id, "source": "chat", "kind": "page", "level": 1})
                for event_id in missing + present:
                    store.state_set(db, run.JUDGE_INPUT_PREFIX + event_id, "{}")
                self.assertEqual(run._scan_orphan_judge_inputs(db), sorted(missing))

    def test_repeated_orphan_report_reads_inputs_and_alerts_once_each(self) -> None:
        for n in range(20):
            event_id = f"orphan-{n}"
            store.state_set(self.conn, run.JUDGE_INPUT_PREFIX + event_id, "{}")
            store.state_set(self.conn, run.ORPHAN_ALERTED_PREFIX + event_id, "old" if n else "")
        with self.assertLogs(run.logger, level="WARNING") as logs:
            self.assertEqual(run._report_orphan_judge_inputs(self.conn, cycle_at="now"), 20)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(store.state_get(self.conn, run.ORPHAN_ALERTED_PREFIX + "orphan-0"), "now")
        statements = []
        self.conn.set_trace_callback(statements.append)
        with self.assertNoLogs(run.logger, level="WARNING"):
            self.assertEqual(run._report_orphan_judge_inputs(self.conn, cycle_at="next"), 20)
        self.assertEqual(len(statements), 2)

    def test_print_delivery_shows_orphan_count(self) -> None:
        stats = {"judged": 0, "judge_failed": [], "published": 0,
                 "publish_failed": [], "heartbeat": None, "notified": 0,
                 "notify_failed": [], "skipped": [], "orphans": 2}
        _code, output = _capture_run(run._print_delivery, stats)
        self.assertIn("孤儿判读材料：2 条", output)


class DeliveryStateCleanupTests(unittest.TestCase):
    """成功清理：一次参数化删除；失败时逐键兜底并留痕，不留下未结束事务。"""

    PUBLISH_KEYS = ("publish_attempts:e1", "publish_dead:e1", "delivery_exhausted:publish:e1",
                    "delivery_alert:publish:e1", "delivery_error:publish:e1")
    NOTIFY_KEYS = ("delivery_attempts:notify:e1", "delivery_dead:notify:e1",
                   "delivery_exhausted:notify:e1", "delivery_alert:notify:e1",
                   "delivery_error:notify:e1")

    def setUp(self) -> None:
        self.tmp = temp_dir("run-cleanup-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)

    def _seed(self, *keys) -> None:
        for key in keys:
            store.state_set(self.conn, key, "1")

    def _remaining(self) -> set[str]:
        return {row[0] for row in self.conn.execute("SELECT key FROM state")}

    def test_success_cleanup_is_one_delete_for_publish_and_notify(self) -> None:
        for kind, keys in (("publish", self.PUBLISH_KEYS), ("notify", self.NOTIFY_KEYS)):
            with self.subTest(kind=kind):
                self.conn.execute("DELETE FROM state")
                self.conn.commit()
                extra = keys[0] + "0"
                self._seed(*keys, extra)
                statements: list[str] = []
                self.conn.set_trace_callback(statements.append)
                if kind == "publish":
                    run._clear_delivery_state(self.conn, kind, "e1")
                else:
                    self.assertEqual(run._deliver_queue(
                        self.conn, [{"id": "e1"}], kind=kind, action=lambda _id: True),
                        (1, []))
                self.conn.set_trace_callback(None)
                self.assertEqual(self._remaining(), {extra})
                self.assertEqual(sum(sql.lstrip().upper().startswith("DELETE")
                                     for sql in statements), 1)
                self.assertEqual(sum(sql.strip().upper() == "COMMIT"
                                     for sql in statements), 1)
                self.assertFalse(self.conn.in_transaction)

    def test_single_key_failure_falls_back_to_remaining_keys_and_logs(self) -> None:
        self._seed(*self.PUBLISH_KEYS)
        self.conn.execute(
            "CREATE TRIGGER refuse_alert BEFORE DELETE ON state "
            "WHEN OLD.key = 'delivery_alert:publish:e1' "
            "BEGIN SELECT RAISE(ABORT, 'refuse'); END")
        self.conn.commit()
        with self.assertLogs(run.logger, level="DEBUG") as captured:
            run._clear_delivery_state(self.conn, "publish", "e1")
        self.assertEqual(self._remaining(), {"delivery_alert:publish:e1"})
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(len(captured.records), 2)
        self.assertTrue(any(all(text in line for text in
                                ("批量清理", "publish", "e1", "IntegrityError"))
                            for line in captured.output))
        self.assertTrue(any("delivery_alert:publish:e1" in line and "IntegrityError" in line
                            for line in captured.output))

    def test_lock_failure_leaves_no_open_transaction(self) -> None:
        self._seed(*self.PUBLISH_KEYS)
        self.conn.execute("PRAGMA busy_timeout=0")
        blocker = sqlite3.connect(str(self.tmp / config.DB_FILENAME))
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        blocker.execute("INSERT INTO state (key, value) VALUES ('held', '1')")
        with self.assertLogs(run.logger, level="DEBUG") as captured:
            run._clear_delivery_state(self.conn, "publish", "e1")
        self.assertFalse(self.conn.in_transaction)
        self.assertTrue(any("OperationalError" in line for line in captured.output))
        blocker.commit()
        run._clear_delivery_state(self.conn, "publish", "e1")
        self.assertEqual(self._remaining(), {"held"})


class EvidencePruneLoggingTests(unittest.TestCase):
    """prune_all 把单来源失败收进返回值；汇总层必须把它报出来，不能无声无息。"""

    def test_prune_errors_are_warned_and_removals_logged(self) -> None:
        results = {
            "docs": {"source": "docs", "error": "PermissionError"},
            "_blobs": {"removed": 0, "bytes": 0},
        }
        with mock.patch.object(run.evidence, "prune_all", return_value=results):
            with self.assertLogs(run.logger, level="WARNING") as captured:
                run._prune_evidence(None)
        self.assertEqual(len(captured.records), 1)
        self.assertIn("docs", captured.output[0])
        self.assertIn("PermissionError", captured.output[0])

        results = {"docs": {"removed_versions": 2}, "chat": {"removed_versions": 1}}
        with mock.patch.object(run.evidence, "prune_all", return_value=results):
            with self.assertLogs(run.logger, level="INFO") as captured:
                run._prune_evidence(None)
        self.assertTrue(any("删除 3 个旧版本" in line for line in captured.output))


class RoundObservabilityTests(unittest.TestCase):
    """F-15 / F-09：每轮报告留下实际探测值，汇总直接给出到点来源比例。"""

    def setUp(self) -> None:
        # 系统临时目录在沙箱里删不掉（WinError 5），与 test_compare 同口径用仓库内目录。
        self.data_dir = Path.cwd() / ".tmp" / "pipeline-run-tests" / self._testMethodName
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.conn = store.open_db(self.data_dir / config.DB_FILENAME)

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def test_persist_records_round_observations(self) -> None:
        outcome = task_outcome("fingerprint.fp", "fingerprint", [])
        outcome.observations["fingerprints"] = {"deepseek-flash": "fp-abc"}
        run._persist(self.conn, outcome, "fingerprint", config.task("fingerprint.fp"),
                     "2026-12-04T00:00:00+08:00", full=False,
                     decision={"level": 0, "signals_total": 0, "signals": []})
        row = self.conn.execute(
            "SELECT detail_json FROM cycle_reports ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("fp-abc", row["detail_json"])
        self.assertIn("fingerprints", row["detail_json"])

    def test_persist_fingerprint_change_opens_hot_window(self) -> None:
        cycle_at = "2026-12-02T10:00:00+08:00"
        outcome = task_outcome("fingerprint.fp", "fingerprint",
                               [{"kind": "fingerprint_change", "detail": "fp"}])
        run._persist(self.conn, outcome, "fingerprint", config.task("fingerprint.fp"),
                     cycle_at, full=False,
                     decision={"level": 0, "signals_total": 1, "signals": []})
        self.assertEqual(store.state_get(self.conn, run.FINGERPRINT_HOT_UNTIL_KEY),
                         "2026-12-02T12:00:00+08:00")

    def test_round_summary_shows_arrived_over_expected(self) -> None:
        docs = task_outcome("docs.pages", "docs", [])
        chat = task_outcome("chat.page", "chat", [])
        _code, output = _capture_run(
            run._print_verdicts, self.conn, [docs, chat],
            "2026-12-04T00:00:00+08:00", expected=tuple(config.SOURCE_ORDER))
        self.assertIn("2/6 个到点来源", output)


class RunTaskTests(unittest.TestCase):
    """P-08：单任务函数脱离 run_once 也能单独跑——落盘照旧，比对异常不外抛。"""

    def setUp(self) -> None:
        self.data_dir = temp_dir("run-task-")
        # 前置条件（见 _run_task docstring）：证据根由调用方切到本轮数据目录。
        evidence.configure(self.data_dir)
        self.addCleanup(evidence.configure, config.DEFAULT_DATA_DIR)
        self.conn = store.open_db(self.data_dir / config.DB_FILENAME)

    def tearDown(self) -> None:
        # 先关连接再删目录：Windows 上开着的 SQLite 文件会让临时目录删不掉。
        self.conn.close()
        cleanup(self.data_dir)

    def _count(self, table: str) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])

    def test_run_task_persists_and_swallows_compare_error(self) -> None:
        task = config.task("docs.pages")
        outcome = task_outcome("docs.pages", "docs", price_signals())
        # 证据 blob 得真给一份：_save_evidence 遇到空列表会直接 return True，
        # 那样「证据也落了盘」就成了一句空话。
        outcome.evidence_blobs.append({"path": "docs.pages/assets/js/app.js",
                                       "data": b"bundle-bytes"})
        cycle_at = "2026-12-02T10:00:00+08:00"

        # 正常路径：证据 / 事件 / 报告 / 基线 / 任务状态都落盘，事件 id 交回编排层。
        with mock.patch.object(compare, "compare_task", return_value=outcome) as patched:
            got, decision, event_ids, evidence_ok = run._run_task(
                self.conn, "docs", task, data_dir=self.data_dir,
                cycle_at=cycle_at, full=False)
        # run.py 独占落盘：比对函数不许自己写状态（write=False 是硬契约）。
        self.assertIs(patched.call_args.kwargs["write"], False)
        self.assertIs(patched.call_args.kwargs["dry_run"], False)
        self.assertIs(got, outcome)
        self.assertTrue(evidence_ok)
        # 本函数只留占位：级别由判读写入，代码不再算（见 DecisionTests）。
        self.assertEqual(decision["level"], 0)
        self.assertEqual(decision["signals_total"], len(outcome.signals))
        self.assertEqual(len(event_ids), 1)
        self.assertEqual(self._count("cycle_reports"), 1)
        self.assertEqual(self._count("events"), 1)
        self.assertEqual(store.state_get(self.conn, "last_run:docs.pages", ""), cycle_at)
        # 证据真的写进了本轮数据目录，不是「返回 True 但一个字节没写」。
        written = list((self.data_dir / "evidence").rglob("app.js"))
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0].read_bytes(), b"bundle-bytes")

        # 比对入口抛异常：不外抛、造一份「本轮不完整」的结果，本轮不建事件。
        with mock.patch.object(compare, "compare_task",
                               side_effect=ValueError("基线结构异常")):
            got, decision, event_ids, evidence_ok = run._run_task(
                self.conn, "docs", task, data_dir=self.data_dir,
                cycle_at="2026-12-02T10:05:00+08:00", full=False)
        self.assertFalse(got.complete)
        self.assertEqual(decision["signals_total"], 0)
        self.assertIsNone(event_ids, "没入库就不能假装写了个空列表")
        self.assertEqual(got.results[0].status, compare.STATUS_PARSE_FAILED)
        self.assertTrue(got.notes[0].startswith("比对异常：ValueError"))
        # 异常轮也要留一份「不完整」的报告，任务状态记 error（来源状态靠它聚合）。
        self.assertEqual(self._count("cycle_reports"), 2)
        latest = self.conn.execute(
            "SELECT complete FROM cycle_reports ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(latest[0], 0)
        self.assertEqual(store.get_task_status(self.conn, "docs.pages")["status"], "error")
        self.assertEqual(self._count("events"), 1)


class DuplicateTaskLedgerTests(unittest.TestCase):
    """同一 task_id 一轮出现两次时，第二次无信号不能把第一次的事件 id 抹掉。"""

    def test_second_no_signal_keeps_first_event_ids(self) -> None:
        data_dir = temp_dir("run-dup-ledger-")
        self.addCleanup(cleanup, data_dir)
        args = run._parse_args(["--data-dir", str(data_dir), "--force",
                                "--source", "app", "--no-judge",
                                "--no-publish", "--no-notify"])
        task = config.task("app.versions")
        first = task_outcome("app.versions", "app", app_signals())
        second = task_outcome("app.versions", "app", [])
        calls = {"n": 0}

        def fake_run_task(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return first, run._decision(first), ["evt-a"], True
            return second, run._decision(second), None, True

        events_seen: dict[str, list[str]] = {}

        def fake_record_ledger(_conn, _outcomes, events, _cycle_at, _data_dir):
            events_seen.update(events)

        stats = {"judged": 0, "judge_failed": [], "published": 0,
                 "publish_failed": [], "heartbeat": None, "notified": 0,
                 "notify_failed": [], "skipped": [], "orphans": 0}
        with mock.patch.object(run, "_due_tasks",
                               return_value=[("app", task), ("app", task)]), \
                mock.patch.object(run, "_run_task", side_effect=fake_run_task), \
                mock.patch.object(run, "_record_ledger", side_effect=fake_record_ledger), \
                mock.patch.object(run, "_run_delivery", return_value=stats), \
                mock.patch.object(run, "_record_delivery"), \
                mock.patch.object(run, "_print_delivery"), \
                mock.patch.object(run, "_alert_round_health", return_value=False), \
                mock.patch.object(run, "_prune_evidence"), \
                mock.patch.object(run, "_prune_cycle_reports"), \
                contextlib.redirect_stdout(io.StringIO()):
            code = run.run_once(args)

        self.assertEqual(code, 0)
        self.assertEqual(events_seen, {"app.versions": ["evt-a"]})


class JudgeOnlyTests(DeliveryTestCase):
    """判读独立服务（--only-judge）：2026-12-10 把判读从 5 分钟一轮里拆出来。

    背景：判读一条实测 36~210 秒。串在流水线里时，一轮只要有 2 条待判读就会把
    下一次采集检查堵死（systemd oneshot 不并发，堵住时下一轮根本起不来）。
    拆开之后判读慢只影响自己的队列，采集照常跑。
    """

    def run_judge(self, *extra: str, agent=None, mailer=None, post=None, qq=None):
        args = run._parse_args(
            ["--data-dir", str(self.data_dir), "--only-judge", *extra])
        with contextlib.ExitStack() as stack:
            for patch in (agent or FakeAgent()).patches():
                stack.enter_context(patch)
            code, output = _capture_run(
                run.run_judge_only, args, mailer=mailer, post=post, qq=qq)
        return code, output

    def test_backlog_alert_fires_without_explicit_mailer(self) -> None:
        """生产路径就是不传 mailer（main → run_judge_only(args)）：不能因此静默不发。

        2026-12-10 的写法是 `if pending < ... or mailer is None: return`，而 notify.alert
        本来就会在 mailer=None 时回落默认 mailer——结果积压告警在生产永远不会发出。
        """
        conn = self.db()
        calls: list[int] = []

        def fake_alert(*args, **kwargs):
            calls.append(1)

        with mock.patch.object(run, "_try_alert", side_effect=fake_alert), \
                mock.patch.object(config, "JUDGE_BACKLOG_ALERT", 5):
            run._alert_judge_backlog(
                conn, pending=9, cycle_at="2026-12-10T12:00:00+08:00", mailer=None)
        self.assertEqual(len(calls), 1)

    def seed_pending_event(self) -> str:
        """先跑一轮 --no-judge，制造一条「事件已入库、还没判读」的积压。"""
        code, _ = self.run_pipeline("--no-judge", "--no-publish")
        self.assertEqual(code, run.EXIT_OK)
        pending = store.list_unjudged(self.db())
        self.assertEqual(len(pending), 1)
        return str(pending[0]["id"])

    def judged_at(self, event_id: str):
        row = self.db().execute(
            "SELECT judged_at FROM events WHERE id = ?", (event_id,)).fetchone()
        return row["judged_at"]

    def test_parse_args_accepts_only_judge(self) -> None:
        args = run._parse_args(["--only-judge"])
        self.assertTrue(args.only_judge)
        self.assertFalse(args.no_judge)

    def test_empty_queue_exits_without_calling_the_model(self) -> None:
        agent = FakeAgent()
        code, _ = self.run_judge(agent=agent, )
        self.assertEqual(code, run.EXIT_OK)
        self.assertEqual(agent.calls, 0)

    def test_judges_the_backlog_the_pipeline_left_behind(self) -> None:
        event_id = self.seed_pending_event()
        agent = FakeAgent()
        code, output = self.run_judge("--no-publish", agent=agent)
        self.assertEqual(code, run.EXIT_OK)
        self.assertEqual(agent.calls, 1)
        self.assertIsNotNone(self.judged_at(event_id))
        self.assertIn("判读队列", output)

        # 同一轮应只有一条成功判读的耗时记录。
        rows = store.metrics_since(self.db(), "2000-01-01T00:00:00+08:00", "judge")
        self.assertEqual(len(rows), 1)
        detail = json.loads(rows[0]["detail_json"])
        self.assertEqual(detail["mode"], "model")
        self.assertTrue(detail["ok"])

    def test_judge_pending_can_skip_events_already_tried(self) -> None:
        """同一轮不重试刚失败的事件：跳过等于不碰它，也不会多调一次模型。"""
        event_id = self.seed_pending_event()
        agent = FakeAgent()
        with self.agent_rails(agent):
            judged, failures = run._judge_pending(self.db(), skip_ids=[event_id])
        self.assertEqual((judged, failures), ([], []))
        self.assertEqual(agent.calls, 0)

    def test_judge_input_changed_is_not_a_failure(self) -> None:
        """判读期间采集合并了新一轮：旧结论作废，不算失败、不消耗重试次数。"""
        event_id = self.seed_pending_event()
        conn = self.db()
        with self.agent_rails(FakeAgent()), \
                mock.patch.object(run.judge, "finalize",
                                  side_effect=store.JudgeInputChanged(event_id)):
            judged, failures = run._judge_pending(conn)
        self.assertEqual((judged, failures), ([], []))
        self.assertIsNone(self.judged_at(event_id))
        self.assertTrue(store.state_get(conn, run.JUDGE_INPUT_PREFIX + event_id),
                        "新材料要留着下一轮重判")
        self.assertEqual(store.state_get(conn, run.JUDGE_ATTEMPTS_PREFIX + event_id), "")

    def test_drains_events_that_arrive_during_judging(self) -> None:
        """新到事件也在本轮处理；其中一条通知失败时只上报告警一次。"""
        event_id = self.seed_pending_event()
        batches = [([event_id], []), (["late-event"], []), ([], [])]
        failed = [{"id": "late-event", "reason": "模拟通知失败"}]
        with mock.patch.object(run, "_judge_pending", side_effect=batches) as pending, \
                mock.patch.object(run, "_notify_pending", return_value=(1, failed)) as notify, \
                mock.patch.object(run, "_try_alert") as alert:
            code, output = self.run_judge(post=FakePost())
        self.assertEqual(code, run.EXIT_OK)
        self.assertEqual(pending.call_count, 3, "判完一批要再看一眼队列")
        self.assertIn("成功 2 条", output)
        self.assertEqual(notify.call_args.kwargs["event_ids"], [event_id, "late-event"])
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[1:], ("notify", failed))

    def test_publishes_then_notifies_right_after_judging(self) -> None:
        """同一轮判完即上站并通知，不等下一次采集。"""
        event_id = self.seed_pending_event()
        post, mailer, qq = FakePost(), FakeMailer(), FakeQq()
        code, output = self.run_judge(post=post, mailer=mailer, qq=qq)
        self.assertEqual(code, run.EXIT_OK)
        self.assertIn("上站：1 条", output)
        self.assertIn("通知：1 条", output)
        event = store.get_event(self.db(), event_id)
        self.assertEqual((event["published"], event["pushed"]), (1, 1))
        self.assertEqual((len(post.payloads), len(mailer.calls), len(qq.calls)), (1, 1, 1))

    def _run_failed_publish(self, post, *options, **kwargs):
        """保留真实重试与退避计算，只替换发布模块的等待。"""
        with mock.patch.object(publish, "time", wraps=publish.time) as clock:
            clock.sleep.return_value = None
            result = self.run_judge(*options, post=post, **kwargs)
        self.assertEqual(clock.sleep.call_args_list, [mock.call(2.0), mock.call(5.0)])
        self.assertEqual(len(post.payloads), publish.MAX_ATTEMPTS)
        return result

    def test_notify_skips_events_that_did_not_publish(self) -> None:
        """上站失败的不能提前标已推送：它下一轮还要走流水线的发布重试。"""
        event_id = self.seed_pending_event()
        post, mailer = FakePost({"docs": (500, "站点 502")}), FakeMailer()
        code, output = self._run_failed_publish(post, mailer=mailer)
        self.assertEqual(code, run.EXIT_OK)
        self.assertIn("通知：0 条", output)
        row = self.db().execute(
            "SELECT published, pushed FROM events WHERE id = ?", (event_id,)).fetchone()
        self.assertEqual((row["published"], row["pushed"]), (0, 0))
        # 邮件只允许有「上站失败」告警，不能有事件通知本身。
        self.assertTrue(all("告警" in subject or "失败" in subject
                            for subject, _text, _html in mailer.calls))

    def test_backlog_counts_only_actionable_events(self) -> None:
        """判读死信不算积压：它已经停止自动重试，等人工处理。

        死信算进队列会让 1 分钟一轮的判读服务永远不空闲，每轮都去跑发布重试。
        """
        event_id = self.seed_pending_event()
        conn = self.db()
        self.assertEqual(run._judge_backlog(conn), 1)
        for raw, expected in (("bad", 1), ("-1", 1), (str(config.JUDGE_MAX_ATTEMPTS), 0)):
            with self.subTest(attempts=raw):
                store.state_set(conn, run.JUDGE_ATTEMPTS_PREFIX + event_id, raw)
                self.assertEqual(run._judge_backlog(conn), expected)

    def seed_dead_letter(self) -> str:
        """写一条没有判读材料的事件，判读失败到上限后就是设计内的终态死信。"""
        event_id = "pipeline:docs:docs.pages:deadletter:20261211"
        store.upsert_event(self.db(), {
            "id": event_id, "source": self.SOURCE, "kind": "page", "level": 0,
            "title": "死信样例", "summary": "没有判读材料",
        })
        return event_id

    def test_dead_letter_does_not_trigger_publish_retries(self) -> None:
        """有判读死信、没有可判读事件时：既不调模型，也不碰上站队列。

        死信是设计内的终态。把它算作积压，判读服务每分钟都会重扫待上站事件：
        站点 ingest 抖动约 5 分钟，5 次发布上限就用光，所有事件转发布死信
        （发布死信没有冷却），站点长期缺事件。
        """
        event_id = self.seed_pending_event()
        dead_id = self.seed_dead_letter()
        agent = FakeAgent()
        for _ in range(config.JUDGE_MAX_ATTEMPTS):
            code, _ = self.run_judge("--no-publish", "--no-notify", agent=agent)
            self.assertEqual(code, run.EXIT_OK)
        conn = self.db()
        self.assertIsNotNone(self.judged_at(event_id))
        self.assertIsNone(self.judged_at(dead_id))
        self.assertEqual(store.state_get(
            conn, run.JUDGE_ATTEMPTS_PREFIX + dead_id, ""),
            str(config.JUDGE_MAX_ATTEMPTS))

        post = FakePost({"docs": (500, "站点 502")})
        agent = FakeAgent()
        for _ in range(3):
            code, output = self.run_judge("--no-notify", agent=agent, post=post)
            self.assertEqual(code, run.EXIT_OK)
            self.assertNotIn("上站", output)
        self.assertEqual(post.payloads, [], "死信不该让判读服务每分钟重试发布")
        self.assertEqual(
            store.state_get(conn, run.PUBLISH_ATTEMPTS_PREFIX + event_id, ""), "")
        self.assertEqual(agent.calls, 0)

    def test_publishes_only_events_judged_this_round(self) -> None:
        """本轮只推刚判完的事件：上一轮没推成的留给 5 分钟一轮的流水线重试。"""
        event_a = self.seed_pending_event()
        post = FakePost({"docs": (500, "站点 502")})
        code, _ = self._run_failed_publish(post, "--no-notify")
        self.assertEqual(code, run.EXIT_OK)
        self.assertEqual({item["id"] for item in post.payloads}, {event_a},
                         "判完就该推一次")
        conn = self.db()
        self.assertEqual(
            store.state_get(conn, run.PUBLISH_ATTEMPTS_PREFIX + event_a, ""), "1")

        # 第二轮：换一份信号，再造一条待判读事件；判完只该推它自己。
        self.outcome = task_outcome(self.TASK_ID, self.SOURCE, price_signals())
        code, _ = self.run_pipeline("--no-judge", "--no-publish")
        self.assertEqual(code, run.EXIT_OK)
        pending = store.list_unjudged(conn)
        self.assertEqual(len(pending), 1)
        event_c = str(pending[0]["id"])
        post = FakePost({"docs": (500, "站点 502")})
        code, _ = self._run_failed_publish(post, "--no-notify")
        self.assertEqual(code, run.EXIT_OK)
        self.assertEqual(store.state_get(conn, run.PUBLISH_ATTEMPTS_PREFIX + event_c, ""), "1")
        self.assertEqual({item["id"] for item in post.payloads}, {event_c},
                         "只推本轮判完的那条")
        self.assertEqual(
            store.state_get(conn, run.PUBLISH_ATTEMPTS_PREFIX + event_a, ""), "1",
            "上一轮没推成的事件不能被 1 分钟一轮的判读服务反复重试")

    def test_never_collects_or_compares(self) -> None:
        """判读服务只碰队列：采集 / 比对一次都不能跑。"""
        self.seed_pending_event()
        with mock.patch.object(compare, "compare_task") as spy:
            self.run_judge("--no-publish")
        self.assertEqual(spy.call_count, 0)

    def test_takes_the_judge_lock_not_the_round_lock(self) -> None:
        """必须用自己的 judge.lock：抢 run.lock 会变成「流水线不跑才能判读」。"""
        names: list[str] = []
        real = run._acquire_lock

        def spy(data_dir, **kwargs):
            names.append(kwargs.get("name"))
            return real(data_dir, **kwargs)

        with mock.patch.object(run, "_acquire_lock", side_effect=spy):
            self.run_judge("--no-publish")
        self.assertEqual(names, [run.JUDGE_LOCK_NAME])

    def test_skips_quietly_when_another_judge_is_running(self) -> None:
        """上一次判读没跑完：跳过、退出码 0，不能记成 failed，更不能重复判同一条。"""
        event_id = self.seed_pending_event()
        agent = FakeAgent()
        with mock.patch.object(run, "_acquire_lock",
                               side_effect=SystemExit(run.EXIT_OK)):
            code, _ = self.run_judge(agent=agent, )
        self.assertEqual(code, run.EXIT_OK)
        self.assertEqual(agent.calls, 0)
        self.assertIsNone(self.judged_at(event_id))

    def test_backlog_alert_fires_above_threshold_and_cools_down(self) -> None:
        conn = self.db()
        calls: list[int] = []
        mailer = object()

        def fake_alert(*args, **kwargs):
            calls.append(1)

        with mock.patch.object(run, "_try_alert", side_effect=fake_alert), \
                mock.patch.object(config, "JUDGE_BACKLOG_ALERT", 5):
            run._alert_judge_backlog(
                conn, pending=4, cycle_at="2026-12-10T12:00:00+08:00", mailer=mailer)
            self.assertEqual(calls, [])
            run._alert_judge_backlog(
                conn, pending=5, cycle_at="2026-12-10T12:00:00+08:00", mailer=mailer)
            self.assertEqual(len(calls), 1)
            # 同一小时内再积压也不重复发信，否则每分钟一封。
            run._alert_judge_backlog(
                conn, pending=9, cycle_at="2026-12-10T12:30:00+08:00", mailer=mailer)
            self.assertEqual(len(calls), 1)
            # 过了冷却时间还没消化完，再报一次。
            run._alert_judge_backlog(
                conn, pending=9, cycle_at="2026-12-10T13:30:00+08:00", mailer=mailer)
            self.assertEqual(len(calls), 2)
            # 积压恢复后再积压：冷却键故意不清，1 小时内不重复发信（防阈值抖动刷屏）。
            run._alert_judge_backlog(
                conn, pending=0, cycle_at="2026-12-10T13:40:00+08:00", mailer=mailer)
            run._alert_judge_backlog(
                conn, pending=9, cycle_at="2026-12-10T13:50:00+08:00", mailer=mailer)
            self.assertEqual(len(calls), 2)
            # 冷却过了仍积压，再报一次。
            run._alert_judge_backlog(
                conn, pending=9, cycle_at="2026-12-10T14:40:00+08:00", mailer=mailer)
            self.assertEqual(len(calls), 3)


class JudgeWakeTests(unittest.TestCase):
    """有新事件时立刻叫判读服务，不等 1 分钟 tick（2026-12-13）。

    判读是独立 oneshot，原来只靠 timer 每分钟轮询；事件入库后直接 start 一次，
    正常情况判读 1~2 秒内开始。唤醒只是加速，失败不影响本轮，timer 仍是兜底。
    """

    def run_round(self, extra: list[str], event_ids, dry_run=False):
        data_dir = temp_dir("run-wake-")
        self.addCleanup(cleanup, data_dir)
        args = run._parse_args(["--data-dir", str(data_dir), "--force",
                                "--source", "app", *extra])
        task = config.task("app.versions")
        outcome = task_outcome("app.versions", "app", app_signals())

        def fake_run_task(*_args, **_kwargs):
            return outcome, run._decision(outcome), event_ids, True

        stats = {"judged": 0, "judge_failed": [], "published": 0,
                 "publish_failed": [], "heartbeat": None, "notified": 0,
                 "notify_failed": [], "skipped": [], "orphans": 0}
        with mock.patch.object(run, "_due_tasks", return_value=[("app", task)]), \
                mock.patch.object(run, "_run_task", side_effect=fake_run_task), \
                mock.patch.object(run, "_run_delivery", return_value=stats), \
                mock.patch.object(run, "_record_delivery"), \
                mock.patch.object(run, "_print_delivery"), \
                mock.patch.object(run, "_record_ledger"), \
                mock.patch.object(run, "_alert_round_health", return_value=False), \
                mock.patch.object(run, "_guard_dry_run"), \
                mock.patch.object(run, "_prune_evidence"), \
                mock.patch.object(run, "_prune_cycle_reports"), \
                mock.patch.object(run, "_wake_judge_service") as wake, \
                contextlib.redirect_stdout(io.StringIO()):
            code = run.run_once(args)
        return code, wake

    def test_wakes_judge_when_only_collecting_and_events_created(self) -> None:
        code, wake = self.run_round(
            ["--no-judge", "--no-publish", "--no-notify"], ["evt-a"])
        self.assertEqual(code, run.EXIT_OK)
        wake.assert_called_once()

    def test_does_not_wake_when_this_round_judges_inline(self) -> None:
        code, wake = self.run_round(["--no-publish", "--no-notify"], ["evt-a"])
        self.assertEqual(code, run.EXIT_OK)
        wake.assert_not_called()

    def test_does_not_wake_without_new_events(self) -> None:
        code, wake = self.run_round(
            ["--no-judge", "--no-publish", "--no-notify"], None)
        self.assertEqual(code, run.EXIT_OK)
        wake.assert_not_called()

    def test_wake_can_be_switched_off_by_env(self) -> None:
        with mock.patch.dict(os.environ, {run.JUDGE_WAKE_ENV: "0"}), \
                mock.patch.object(run.subprocess, "run") as spawn:
            run._wake_judge_service()
        spawn.assert_not_called()

    def test_wake_starts_the_judge_unit(self) -> None:
        with mock.patch.dict(os.environ, {run.JUDGE_WAKE_ENV: "1"}), \
                mock.patch.object(run.subprocess, "run") as spawn:
            run._wake_judge_service()
        self.assertEqual(spawn.call_args.args[0][:2], ["systemctl", "start"])


class MergePageRoundRefsTests(unittest.TestCase):
    """合并补抓轮次时，空的 base_version 不能把事件原有的旧版指针冲掉。"""

    def setUp(self) -> None:
        self.tmp = temp_dir("run-merge-refs-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)

    def page_round(self, task_id, page, before, after, extra=()):
        self.addCleanup(setattr, evidence, "ROOT", evidence.ROOT)
        evidence.configure(self.tmp)
        source = task_id.split(".")[0]
        base = "2026-12-01T00-00-00"
        current = "2026-12-03T00-00-00"
        spec = config.task(task_id)
        rel = "page.html" if spec["compare"] == "asset" else compare._page_evidence_base(page) + ".html"
        root = evidence.source_dir(source)
        old = root / base / "files" / task_id / rel
        new = root / "pending" / current / "files" / task_id / rel
        for path, raw in ((old, before), (new, after)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        fact = compare._file_fact(page, action="change", page=page, path="page.html",
                                  before_sha=hashlib.sha256(before).hexdigest(),
                                  after_sha=hashlib.sha256(after).hexdigest())
        outcome = task_outcome(task_id, source, [*extra, fact])
        outcome.evidence_refs = {"task": task_id, "source": source, "stage": "pending",
                                 "round": current, "base_version": base}
        return outcome, old, new

    def test_public_diff_uses_verified_sanitized_html_and_merges_once(self):
        prefix = b'<script>client_ip="192.0.2.1";csrf_token="sensitive123"</script>'
        before, after = prefix + b"<p>128</p>", prefix + b"<p>10000</p>"
        outcome, old, new = self.page_round("docs.pages", "https://example.test/p", before, after)
        event_id = "pipeline:docs:docs.pages:abc:20261205"
        row = run._event_row(event_id, outcome, {"level": 2}, config.task("docs.pages"))
        store.upsert_event(self.conn, row)
        run._merge_page_round(self.conn, event_id, outcome, {"level": 2})
        groups = json.loads(store.get_event(self.conn, event_id)["changes_json"])
        self.assertEqual(len(groups), 1)
        diff = groups[0]["diff"]
        self.assertIn("128", diff)
        self.assertIn("10000", diff)
        self.assertNotIn("192.0.2.1", diff)
        self.assertNotIn("sensitive123", diff)
        self.assertEqual((old.read_bytes(), new.read_bytes()), (before, after))

    def test_pending_page_not_replaced_by_older_or_unverified_copy(self):
        outcome, old, new = self.page_round("docs.pages", "https://example.test/p", b"128", b"10000")
        def diff():
            row = run._event_row("evt", outcome, {"level": 2}, config.task("docs.pages"))
            return json.loads(row["changes_json"])[0]["diff"]
        old.write_bytes(b"64")
        self.assertFalse(diff())
        previous = new.parents[4] / "2026-12-02T00-00-00" / "files" / "docs.pages" / "pages" / old.name
        previous.parent.mkdir(parents=True)
        previous.write_bytes(b"128")
        self.assertIn("-128", diff())
        new.write_bytes(b"wrong")
        self.assertFalse(diff())
        new.unlink()
        self.assertFalse(diff())

    def test_chat_page_after_js_only_gets_one_paired_excerpt(self):
        page = "https://chat.deepseek.com/"
        js = "https://example.test/client.js"
        prefix = b"x" * 25000
        outcome, _, _ = self.page_round("chat.page", page, prefix + b"128", prefix + b"10000", [
            compare._file_fact(js, action="change", page=page, path="client.js"),
            {"kind": "raw_only_change", "asset": js, "detail": "JS"}])
        row = run._event_row("evt", outcome, {"level": 2}, config.task("chat.page"))
        html, asset = json.loads(row["changes_json"])
        self.assertFalse(html["is_asset"])
        self.assertIn("节选", html["note"])
        self.assertIn("128", html["diff"])
        self.assertIn("10000", html["diff"])
        self.assertFalse(asset["diff"])

    def test_merge_inherits_base_version_from_existing_event(self) -> None:
        event_id = "pipeline:docs:docs.pages:abc:20261205"
        old_refs = {"source": "docs", "round": "2026-12-05T10-00-00",
                    "base_version": "2026-12-01T00-00-00", "stage": "pending",
                    "task": "docs.pages"}
        store.upsert_event(self.conn, {
            "id": event_id, "source": "docs", "kind": "page", "level": 1,
            "title": "t", "summary": "s", "changes_json": "[]",
            "evidence_json": json.dumps(old_refs, ensure_ascii=False),
        })
        outcome = compare.Outcome(task_id="docs.pages", source="docs",
                                  cycle_at="2026-12-05T11:00:00+08:00")
        outcome.evidence_refs = {"source": "docs", "round": "2026-12-05T11-00-00",
                                 "base_version": "", "stage": "pending",
                                 "task": "docs.pages"}
        with mock.patch.object(run.judge, "build_package", return_value={}):
            run._merge_page_round(self.conn, event_id, outcome, {"level": 1})
        refs = json.loads(store.get_event(self.conn, event_id)["evidence_json"])
        self.assertEqual(refs["base_version"], "2026-12-01T00-00-00")


if __name__ == "__main__":
    unittest.main()
