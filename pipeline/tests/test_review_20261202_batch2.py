"""2026-12-02 影子上线前审核修复的回归用例（第 2 批）。

覆盖：
- 第 9 条：判读失败达到上限后停止自动重试，并单独告警
- 第 10 条：sensitive_text 留给 D42 校验，但不进提示词
- 第 16 条：判读期间保持运行锁（OS 锁随进程存活，刷新钩子为 no-op）
- 第 17 条：来源状态按所有任务最后一次结果聚合，短周期成功不洗掉长周期失败
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from pipeline import compare, config, judge, run, store, validate
from pipeline.tests.test_judge import make_answer, make_decision, make_outcome, multi_page_package
from pipeline.tests.test_run import DeliveryTestCase, FakeChat, FakeMailer, FakePost, FailingChat


class D42SensitiveTextTests(unittest.TestCase):
    def _package(self) -> dict:
        lines = ["第 %d 行普通内容" % index for index in range(1, 26)]
        lines[24] = "我们将调整 API 的计费方式"
        signal = {
            "kind": "page_text",
            "page": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
            "before": "旧正文",
            "after": "新正文",
            "added_lines": lines[:20],
            "removed_lines": [],
            "sensitive_text": "\n".join(lines),
        }
        return judge.build_package(make_outcome([signal]), make_decision(2))

    def test_package_keeps_sensitive_text_for_validation(self) -> None:
        package = self._package()
        self.assertIn("sensitive_text", package["signals"][0])

    def test_prompt_strips_sensitive_text(self) -> None:
        package = self._package()
        # 单批路径会把整包原样交给 render_prompt，这里必须也剥掉。
        self.assertIs(judge.plan_batches(package)[0], package)
        prompt = judge.render_prompt(package)
        self.assertNotIn("sensitive_text", prompt)
        self.assertNotIn("我们将调整 API 的计费方式", prompt)

    def test_judge_event_prompt_strips_sensitive_text(self) -> None:
        package = self._package()
        prompts: list[str] = []

        def chat(prompt: str) -> str:
            prompts.append(prompt)
            return json.dumps(make_answer(), ensure_ascii=False)

        judge.judge_event(package, chat=chat)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("sensitive_text", prompts[0])
        self.assertNotIn("我们将调整 API 的计费方式", prompts[0])

    def test_d42_gate_sees_keyword_beyond_first_20_lines(self) -> None:
        package = self._package()
        answer = make_answer()
        answer["major_topic"] = {"hit": False, "kind": "", "why": ""}
        reasons = validate.validate(answer, package=package, rule_level=2)
        self.assertTrue(
            any("major_topic.hit 必须为 true" in reason for reason in reasons), reasons)


class JudgeAttemptLimitTests(DeliveryTestCase):
    def test_stops_after_max_attempts_and_alerts_once(self) -> None:
        chat = FailingChat()
        post = FakePost()
        mailer = FakeMailer()
        for _ in range(config.JUDGE_MAX_ATTEMPTS):
            code, _output = self.run_pipeline(chat=chat, post=post, mailer=mailer)
            self.assertEqual(code, 0)
        self.assertEqual(chat.calls, config.JUDGE_MAX_ATTEMPTS)

        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        exhausted = [call for call in mailer.calls if "重试上限" in call[0]]
        self.assertEqual(len(exhausted), 1)

        # 第 6 轮不再调用付费网关，也不再发新告警。
        code, _output = self.run_pipeline(chat=chat, post=post, mailer=mailer)
        self.assertEqual(code, 0)
        self.assertEqual(chat.calls, config.JUDGE_MAX_ATTEMPTS)
        self.assertEqual(
            len([call for call in mailer.calls if "重试上限" in call[0]]), 1)
        attempts = store.state_get(
            self.db(), run.JUDGE_ATTEMPTS_PREFIX + event["id"], "")
        self.assertEqual(attempts, str(config.JUDGE_MAX_ATTEMPTS))

    def test_success_clears_attempt_counter(self) -> None:
        failing = FailingChat()
        self.run_pipeline(chat=failing, post=FakePost(), mailer=FakeMailer())
        self.run_pipeline(chat=failing, post=FakePost(), mailer=FakeMailer())
        conn = self.db()
        event_row = self.events()[0]
        self.assertTrue(store.state_get(
            conn, run.JUDGE_ATTEMPTS_PREFIX + event_row["id"], ""))

        code, _output = self.run_pipeline(chat=FakeChat(), post=FakePost(),
                                          mailer=FakeMailer())
        self.assertEqual(code, 0)
        self.assertIsNotNone(self.events()[0]["judged_at"])
        self.assertEqual(store.state_get(
            conn, run.JUDGE_ATTEMPTS_PREFIX + event_row["id"], ""), "")

    def test_raising_limit_clears_exhausted_marker(self) -> None:
        chat = FailingChat()
        for _ in range(config.JUDGE_MAX_ATTEMPTS):
            self.run_pipeline(chat=chat, post=FakePost(), mailer=FakeMailer())
        event = self.events()[0]
        marker = run.JUDGE_EXHAUSTED_PREFIX + event["id"]
        self.assertTrue(store.state_get(self.db(), marker, ""))

        # 上限调高后，事件重新进入重试；旧的「已告警」标记必须清掉，
        # 否则下一次真正耗尽时不会再发「需人工处理」邮件。
        retry_chat = FailingChat()
        with mock.patch.object(config, "JUDGE_MAX_ATTEMPTS",
                               config.JUDGE_MAX_ATTEMPTS + 5):
            code, _output = self.run_pipeline(
                chat=retry_chat, post=FakePost(), mailer=FakeMailer())
        self.assertEqual(code, 0)
        self.assertEqual(retry_chat.calls, 1, "清标记后必须真的重新重试")
        self.assertEqual(store.state_get(self.db(), marker, ""), "")


class TaskStatusAggregationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = store.open_db(Path(self.tmp.name) / "t.sqlite3")
        self.addCleanup(self.conn.close)

    def _make_outcome(self, task_id: str) -> compare.Outcome:
        outcome = compare.Outcome(task_id=task_id, source=task_id.split(".", 1)[0],
                                  cycle_at="2026-12-02T12:00:00+08:00")
        outcome.results.append(compare.ObjectResult(key=task_id,
                                                   status=compare.STATUS_UNCHANGED))
        outcome.total = 1
        outcome.covered = 1
        outcome.complete = True
        return outcome

    def _source_row(self, source: str):
        return self.conn.execute(
            "SELECT * FROM source_status WHERE source = ?", (source,)).fetchone()

    def test_short_task_success_does_not_erase_long_task_error(self) -> None:
        for task in config.SOURCES["harness"]["tasks"]:
            if task["id"] == "harness.page":
                store.set_task_status(self.conn, task["id"], "error",
                                      error="页面抓取失败")
            else:
                store.set_task_status(self.conn, task["id"], "ok")
        run._report_source_status(self.conn, [self._make_outcome("harness.release")])
        row = self._source_row("harness")
        self.assertEqual(row["status"], "error")
        self.assertIn("页面抓取失败", row["last_error"])

    def test_all_tasks_ok_means_ok(self) -> None:
        for task in config.SOURCES["harness"]["tasks"]:
            store.set_task_status(self.conn, task["id"], "ok")
        run._report_source_status(self.conn, [self._make_outcome("harness.release")])
        self.assertEqual(self._source_row("harness")["status"], "ok")

    def test_never_run_task_is_not_ok(self) -> None:
        store.set_task_status(self.conn, "harness.release", "ok")
        run._report_source_status(self.conn, [self._make_outcome("harness.release")])
        self.assertEqual(self._source_row("harness")["status"], "warn")


class LockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        run._LOCK_PATH = None
        run._LOCK_HANDLE = None

    def tearDown(self) -> None:
        if run._LOCK_HANDLE is not None:
            run._release_lock(run._LOCK_PATH)
        run._LOCK_PATH = None
        run._LOCK_HANDLE = None

    def test_second_acquire_is_rejected_while_held(self) -> None:
        path = run._acquire_lock(self.dir, 240)
        with self.assertRaises(SystemExit):
            run._acquire_lock(self.dir, 240)
        run._release_lock(path)

    def test_stale_lock_file_does_not_block(self) -> None:
        # 操作系统锁随进程退出自动释放，旧锁文件（哪怕 mtime 很旧）不应挡住下一轮。
        path = self.dir / run.LOCK_NAME
        path.write_text("old-owner", encoding="utf-8")
        old = time.time() - 10000
        os.utime(path, (old, old))
        acquired = run._acquire_lock(self.dir, 240)
        self.assertTrue(acquired.exists())
        run._release_lock(acquired)

    def test_release_allows_reacquire(self) -> None:
        path = run._acquire_lock(self.dir, 240)
        run._release_lock(path)
        again = run._acquire_lock(self.dir, 240)
        run._release_lock(again)


class JudgeTouchTests(unittest.TestCase):
    def test_touch_called_for_each_batch(self) -> None:
        package = multi_page_package(6)
        touches: list[int] = []
        chat = lambda prompt: json.dumps(make_answer(), ensure_ascii=False)  # noqa: E731
        with mock.patch.object(judge, "PACKAGE_MAX_CHARS", 2000):
            batches = judge.plan_batches(package)
            self.assertGreater(len(batches), 1)
            judge.judge_event(package, chat=chat, touch=lambda: touches.append(1))
        self.assertGreaterEqual(len(touches), len(batches))


class JudgeTouchWiringTests(DeliveryTestCase):
    def test_judge_pending_passes_lock_touch(self) -> None:
        seen: dict = {}

        def fake_finalize(conn, outcome, rule, *, chat=None, touch=None):
            seen["touch"] = touch
            return None

        with mock.patch.object(judge, "finalize", side_effect=fake_finalize):
            self.run_pipeline(chat=FakeChat(), post=FakePost(), mailer=FakeMailer())
        self.assertIs(seen.get("touch"), run._touch_lock)


if __name__ == "__main__":
    unittest.main()
