"""2026-12-02 影子上线前审核修复的回归用例（第 2 批）。

覆盖：
- 第 9 条：判读失败达到上限后停止自动重试，并单独告警
- 第 10 条：sensitive_text 留给 D42 校验，但不进提示词
- 第 17 条：来源状态按所有任务最后一次结果聚合，短周期成功不洗掉长周期失败
"""

from __future__ import annotations

import errno
import os
import time
import unittest
from unittest import mock

from pipeline import compare, config, run, store
from pipeline.tests.support import cleanup, temp_dir
from pipeline.tests.test_run import (DeliveryTestCase, FakeMailer, FakePost,
                                      FailingAgent, docs_signals)


class JudgeAttemptLimitTests(DeliveryTestCase):
    # 2026-12-10 判读分级后 app.versions 走 direct（不调模型）；这里显式改用普通
    # docs 页面，确保这些用例测的仍是 AI 判读的重试 / 上限逻辑。
    SOURCE = "docs"
    TASK_ID = "docs.pages"
    SIGNALS = docs_signals()

    def test_stops_after_max_attempts_and_alerts_once(self) -> None:
        agent, post, mailer = FailingAgent(), FakePost(), FakeMailer()
        for _ in range(config.JUDGE_MAX_ATTEMPTS):
            self.assertEqual(self.run_pipeline(agent=agent, post=post, mailer=mailer)[0], 0)
        self.assertEqual(agent.calls, config.JUDGE_MAX_ATTEMPTS)

        event = self.events()[0]
        self.assertIsNone(event["judged_at"])
        exhausted = [call for call in mailer.calls if "重试上限" in call[0]]
        self.assertEqual(len(exhausted), 1)

        # 第 6 轮不再调用付费网关，也不再发新告警。
        self.assertEqual(self.run_pipeline(agent=agent, post=post, mailer=mailer)[0], 0)
        self.assertEqual(agent.calls, config.JUDGE_MAX_ATTEMPTS)
        self.assertEqual(len([c for c in mailer.calls if "重试上限" in c[0]]), 1)
        attempts = store.state_get(self.db(), run.JUDGE_ATTEMPTS_PREFIX + event["id"], "")
        self.assertEqual(attempts, str(config.JUDGE_MAX_ATTEMPTS))

    def test_success_clears_attempt_counter(self) -> None:
        agent = FailingAgent()
        self.run_pipeline(agent=agent, post=FakePost(), mailer=FakeMailer())
        self.run_pipeline(agent=agent, post=FakePost(), mailer=FakeMailer())
        conn = self.db()
        event_row = self.events()[0]
        self.assertTrue(store.state_get(conn, run.JUDGE_ATTEMPTS_PREFIX + event_row["id"], ""))

        self.assertEqual(self.run_pipeline(post=FakePost(), mailer=FakeMailer())[0], 0)
        self.assertIsNotNone(self.events()[0]["judged_at"])
        self.assertEqual(store.state_get(conn, run.JUDGE_ATTEMPTS_PREFIX + event_row["id"], ""), "")

    def test_raising_limit_clears_exhausted_marker(self) -> None:
        agent = FailingAgent()
        for _ in range(config.JUDGE_MAX_ATTEMPTS):
            self.run_pipeline(agent=agent, post=FakePost(), mailer=FakeMailer())
        event = self.events()[0]
        marker = run.JUDGE_EXHAUSTED_PREFIX + event["id"]
        self.assertTrue(store.state_get(self.db(), marker, ""))

        # 上限调高后，事件重新进入重试；旧的「已告警」标记必须清掉，
        # 否则下一次真正耗尽时不会再发「需人工处理」邮件。
        retry_agent = FailingAgent()
        with mock.patch.object(config, "JUDGE_MAX_ATTEMPTS", config.JUDGE_MAX_ATTEMPTS + 5):
            code = self.run_pipeline(agent=retry_agent, post=FakePost(), mailer=FakeMailer())[0]
        self.assertEqual(code, 0)
        self.assertEqual(retry_agent.calls, 1, "清标记后必须真的重新重试")
        self.assertEqual(store.state_get(self.db(), marker, ""), "")


class TaskStatusAggregationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir("review-batch2-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / "t.sqlite3")
        self.addCleanup(self.conn.close)

    def _make_outcome(self, task_id: str) -> compare.Outcome:
        outcome = compare.Outcome(task_id=task_id, source=task_id.split(".", 1)[0],
                                  cycle_at="2026-12-02T12:00:00+08:00")
        outcome.results.append(compare.ObjectResult(key=task_id,
                                                   status=compare.STATUS_UNCHANGED))
        outcome.total = outcome.covered = 1
        outcome.complete = True
        return outcome

    def _source_row(self, source: str):
        return self.conn.execute(
            "SELECT * FROM source_status WHERE source = ?", (source,)).fetchone()

    def test_short_task_success_does_not_erase_long_task_error(self) -> None:
        for task in config.SOURCES["harness"]["tasks"]:
            if task["id"] == "harness.page":
                store.set_task_status(self.conn, task["id"], "error", error="页面抓取失败")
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
        self.dir = temp_dir("review-batch2-")
        self.addCleanup(cleanup, self.dir)
        run._LOCK_HANDLE = None

    def tearDown(self) -> None:
        if run._LOCK_HANDLE is not None:
            run._release_lock()
        run._LOCK_HANDLE = None

    def test_second_acquire_is_rejected_while_held(self) -> None:
        run._acquire_lock(self.dir)
        with self.assertRaises(SystemExit):
            run._acquire_lock(self.dir)
        run._release_lock()

    def test_stale_lock_file_does_not_block(self) -> None:
        # 操作系统锁随进程退出自动释放，旧锁文件（哪怕 mtime 很旧）不应挡住下一轮。
        path = self.dir / run.LOCK_NAME
        path.write_text("old-owner", encoding="utf-8")
        os.utime(path, (time.time() - 10000,) * 2)
        acquired = run._acquire_lock(self.dir)
        self.assertTrue(acquired.exists())
        run._release_lock()

    def test_release_allows_reacquire(self) -> None:
        run._acquire_lock(self.dir)
        run._release_lock()
        run._acquire_lock(self.dir)
        run._release_lock()

    def test_acquire_lock_waits_then_takes_over(self) -> None:
        """全量轮撞上轻量轮持锁时先等，锁一放开就接手（F-03）。"""
        attempts = {"n": 0}

        def fake_try(handle):
            attempts["n"] += 1
            return attempts["n"] >= 3

        with mock.patch.object(run, "_try_lock", side_effect=fake_try), \
                mock.patch.object(run, "_LOCK_WAIT_STEP", 0.0):
            acquired = run._acquire_lock(self.dir, wait_seconds=60)
        self.assertTrue(acquired.exists())
        self.assertEqual(attempts["n"], 3, "应该重试到拿到锁为止")
        run._release_lock()

    def test_acquire_lock_gives_up_after_deadline(self) -> None:
        """等不到锁时仍然退出 0，由调用方决定要不要记成失败（全量轮才记）。"""
        with mock.patch.object(run, "_try_lock", return_value=False):
            with self.assertRaises(SystemExit) as ctx:
                run._acquire_lock(self.dir, wait_seconds=0)
        self.assertEqual(ctx.exception.code, run.EXIT_OK)
        self.assertIsNone(run._LOCK_HANDLE)

    def test_lock_contention_and_broken_mechanism(self) -> None:
        """真争用按「上一轮在跑」退出 0；锁机制坏了必须非零退出。"""
        for exc in (BlockingIOError(errno.EAGAIN, "busy"),
                    OSError(errno.EACCES, "denied")):
            self.assertTrue(run._lock_is_contention(exc), exc)
        for exc in (OSError(errno.ENOLCK, "no locks available"),
                    OSError(errno.EBADF, "bad file descriptor")):
            self.assertFalse(run._lock_is_contention(exc), exc)
        with mock.patch.object(run, "_try_lock",
                               side_effect=OSError(errno.ENOLCK, "no locks")):
            with self.assertRaises(SystemExit) as ctx:
                run._acquire_lock(self.dir)
        self.assertEqual(ctx.exception.code, run.EXIT_ROUND_FAILED)
        self.assertIsNone(run._LOCK_HANDLE)


if __name__ == "__main__":
    unittest.main()
