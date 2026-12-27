"""run.py 的运维健康测试：整体故障告警（D18）、日志初始化（P1#14）、退出码（P0#8）。

这一层的风险不是「比对算错」，而是「整条链路死了却没人知道」：

- 所有来源同时抓不到时整轮静默死掉 → 冷却窗口必须真的挡住重复信，恢复后必须真的
  清冷却，否则下一轮故障又要等满 6 小时才告警；
- 没有 basicConfig 时 root 停在 WARNING，INFO 级的「发布成功 / 心跳成功」全丢；
- 退出码语义反了会让 systemd 把「正常跳过」记成 failed，把「整轮失败」记成 success。
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import unittest
from pathlib import Path
from unittest import mock

from pipeline import compare, config, notify, run, store
from pipeline.tests.support import cleanup, temp_dir

CYCLE = "2026-12-03T12:00:00+08:00"
# 冷却判断用真实 epoch 秒，测试时间戳必须落在 1970 之后足够远的地方，
# 否则「距今不足 6 小时」会被当成冷却中。
BASE_TS = 1_800_000_000.0


def outcome_of(task_id: str, source: str, *results: compare.ObjectResult) -> compare.Outcome:
    outcome = compare.Outcome(task_id=task_id, source=source, cycle_at=CYCLE)
    outcome.results.extend(results)
    outcome.total = len(results)
    outcome.covered = len(results)
    outcome.finalize()
    return outcome


def failed_outcome(task_id: str = "docs.pages", source: str = "docs",
                   detail: str = "页面抓取失败：HTTP 503") -> compare.Outcome:
    """一项都没比成的任务：只有硬失败结果，没有任何真正比过的对象。"""
    return outcome_of(task_id, source, compare.ObjectResult(
        key=task_id, status=compare.STATUS_FETCH_FAILED, detail=detail))


def ok_outcome(task_id: str = "app.versions", source: str = "app") -> compare.Outcome:
    return outcome_of(task_id, source, compare.ObjectResult(
        key=task_id, status=compare.STATUS_UNCHANGED))


class RecordingMailer:
    def __init__(self, result: bool = True) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.result = result

    def __call__(self, subject: str, text: str, html: str) -> bool:
        self.calls.append((subject, text, html))
        return self.result


class RoundFailureDetectionTests(unittest.TestCase):
    """「全部任务失败」的判定口径：一项都没比成才算，部分失败不算。"""

    def test_round_hard_failure(self) -> None:
        cases = (
            # 两项全挂 → 整轮硬失败，失败来源是全部来源。
            ("every_task_hard_failed",
             [failed_outcome("docs.pages", "docs"), failed_outcome("app.versions", "app")],
             True, {"docs", "app"}),
            # 有一项正常 → 不是整轮硬失败。
            ("one_healthy_task", [failed_outcome("docs.pages", "docs"), ok_outcome()],
             False, {"docs"}),
            # 一项都没跑（空轮）→ 不算失败。
            ("empty_round", [], False, set()),
        )
        for name, outcomes, hard, failed_sources in cases:
            with self.subTest(case=name):
                self.assertEqual(run._round_hard_failure(outcomes), hard)
                self.assertEqual(run._failed_sources(outcomes), failed_sources)

    def test_partial_task_failure_is_not_a_hard_task(self) -> None:
        """一个对象抓不到、另一个对象正常比过：属单点故障，不是整轮硬失败。"""
        outcome = outcome_of(
            "docs.pages", "docs",
            compare.ObjectResult(key="a", status=compare.STATUS_UNCHANGED),
            compare.ObjectResult(key="b", status=compare.STATUS_FETCH_FAILED,
                                 detail="403 没抓到"))

        self.assertFalse(run._task_hard_failed(outcome))
        self.assertFalse(run._round_hard_failure([outcome]))

    def test_task_hard_failure_by_status(self) -> None:
        cases = (
            # 解析失败算硬失败（HTML 结构不对也是抓取侧的故障）。
            ("parse_failed", compare.STATUS_PARSE_FAILED, True),
            # 预算到点（truncated）和未启用（disabled）/ 跳过不是抓取故障，不该告警。
            ("truncated", compare.STATUS_TRUNCATED, False),
            ("skipped", compare.STATUS_SKIPPED, False),
            ("disabled", compare.STATUS_DISABLED, False),
        )
        for name, status, hard in cases:
            with self.subTest(case=name):
                outcome = compare.Outcome(task_id="docs.pages", source="docs", cycle_at=CYCLE)
                outcome.results.append(compare.ObjectResult(key="p", status=status))
                outcome.finalize()
                self.assertEqual(run._task_hard_failed(outcome), hard)


class HealthTestBase(unittest.TestCase):
    """每个用例一份独立的 data 目录 + 一个只记录不发信的 mailer。"""

    def setUp(self) -> None:
        self.tmp = temp_dir("run-health-")
        self.addCleanup(cleanup, self.tmp)
        self.data_dir = self.tmp
        self.mailer = RecordingMailer()


class FailureAlertCooldownTests(HealthTestBase):
    """D18：同一故障 6 小时内只发一次；恢复后清冷却；影子运行不发也不写冷却。"""

    def alert(self, outcomes, now_ts: float, *, dry_run: bool = False,
              mailer=None) -> bool:
        return run._alert_round_health(
            outcomes, data_dir=self.data_dir, cycle_at=CYCLE,
            mailer=mailer if mailer is not None else self.mailer,
            dry_run=dry_run, now_ts=now_ts)

    def health_file(self) -> Path:
        return run._health_path(self.data_dir)

    def test_first_failed_round_sends_one_alert(self) -> None:
        self.assertTrue(self.alert([failed_outcome()], BASE_TS))

        self.assertEqual(len(self.mailer.calls), 1)
        subject, body, _html = self.mailer.calls[0]
        self.assertIn("整轮失败", subject)
        self.assertIn("docs", body)
        self.assertIn("503", body)
        self.assertTrue(self.health_file().is_file(), "冷却状态必须落盘")

    def test_second_round_inside_window_stays_silent(self) -> None:
        self.alert([failed_outcome()], BASE_TS)
        self.alert([failed_outcome()], BASE_TS + run.FAILURE_ALERT_COOLDOWN_SECONDS - 1)

        self.assertEqual(len(self.mailer.calls), 1)

    def test_alert_repeats_after_window(self) -> None:
        self.alert([failed_outcome()], BASE_TS)
        self.alert([failed_outcome()], BASE_TS + run.FAILURE_ALERT_COOLDOWN_SECONDS)

        self.assertEqual(len(self.mailer.calls), 2)

    def test_recovery_clears_cooldown_so_next_failure_alerts_at_once(self) -> None:
        self.alert([failed_outcome()], BASE_TS)
        # 中间一轮恢复：冷却必须清掉，否则下一次故障要白等 6 小时。
        self.alert([ok_outcome()], BASE_TS + 1)
        self.alert([failed_outcome()], BASE_TS + 2)

        self.assertEqual(len(self.mailer.calls), 2)

    def test_dry_run_neither_sends_nor_writes_cooldown(self) -> None:
        self.assertTrue(self.alert([failed_outcome()], BASE_TS, dry_run=True))

        self.assertEqual(self.mailer.calls, [])
        self.assertFalse(self.health_file().exists(),
                         "影子运行不能写冷却，否则会压掉正式跑的第一封告警")

        # 影子跑过之后，正式跑第一轮仍要发信。
        self.alert([failed_outcome()], BASE_TS + 1)
        self.assertEqual(len(self.mailer.calls), 1)

    def test_failed_write_keeps_old_cooldown_file(self) -> None:
        """写冷却状态中途失败不能留半截 JSON：旧文件原样保留，否则冷却丢失重发信。"""
        self.alert([failed_outcome()], BASE_TS)
        path = self.health_file()
        before = path.read_text(encoding="utf-8")
        with mock.patch("pipeline.fsutil.os.replace", side_effect=OSError("模拟断电")):
            self.alert([failed_outcome()], BASE_TS + run.FAILURE_ALERT_COOLDOWN_SECONDS)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual([name for name in path.parent.iterdir()
                          if name.name.endswith(".tmp")], [])

    def test_failed_send_does_not_start_the_cooldown(self) -> None:
        """邮件没发出去就记冷却，等于把故障静音 6 小时（二次故障）。"""
        broken = RecordingMailer(result=False)
        with mock.patch.object(notify, "RETRY_DELAYS", (0.0, 0.0)):
            self.alert([failed_outcome()], BASE_TS, mailer=broken)
            self.alert([failed_outcome()], BASE_TS + 1, mailer=broken)
        self.assertGreaterEqual(len(broken.calls), 2, "发不出去时下一轮必须重试")

        self.alert([failed_outcome()], BASE_TS + 2)
        self.assertEqual(len(self.mailer.calls), 1, "换成能发的邮件后要立刻补发")

    def test_single_source_streak_alerts_after_threshold(self) -> None:
        """整轮没全挂，但同一个来源连续 N 轮全灭，也要单独告警。"""
        for round_no in range(run.FAILURE_ALERT_STREAK_THRESHOLD - 1):
            self.alert([failed_outcome("harness.page", "harness"), ok_outcome()],
                       BASE_TS + round_no)
        self.assertEqual(self.mailer.calls, [], "没到阈值不该打扰人")

        self.alert([failed_outcome("harness.page", "harness"), ok_outcome()],
                   BASE_TS + run.FAILURE_ALERT_STREAK_THRESHOLD)
        self.assertEqual(len(self.mailer.calls), 1)
        self.assertIn("连续", self.mailer.calls[0][0])
        self.assertIn("harness", self.mailer.calls[0][0])

    def test_broken_health_file_does_not_crash_the_round(self) -> None:
        self.health_file().write_text("{ 不是 JSON", encoding="utf-8")
        self.assertTrue(self.alert([failed_outcome()], BASE_TS))
        self.assertEqual(len(self.mailer.calls), 1)


class ExitCodeTests(HealthTestBase):
    """A4：抢锁跳过 = 0；整轮硬失败 ≠ 0；单个任务失败仍 = 0。"""

    def _args(self, *sources: str, extra: tuple = ()):
        argv = ["--data-dir", str(self.data_dir), "--force", "--no-judge",
                "--no-publish", "--no-notify", *extra]
        for source in sources or ("docs",):
            argv += ["--source", source]
        return run._parse_args(argv)

    def _run(self, outcomes: dict[str, compare.Outcome], *sources: str,
             extra: tuple = ()) -> int:
        def outcome_for(conn, task, **kwargs):
            return outcomes.get(task["id"]) or ok_outcome(
                task["id"], str(task["id"]).split(".", 1)[0])

        with mock.patch.object(compare, "compare_task", side_effect=outcome_for), \
                contextlib.redirect_stdout(io.StringIO()):
            return run.run_once(self._args(*sources, extra=extra), mailer=self.mailer)

    def db(self):
        conn = store.open_db(self.data_dir / config.DB_FILENAME)
        self.addCleanup(conn.close)
        return conn

    def test_lock_held_means_normal_skip_with_exit_zero(self) -> None:
        run._acquire_lock(self.data_dir)
        try:
            code = self._run({}, "docs")
        finally:
            run._release_lock()

        self.assertEqual(code, run.EXIT_OK, "撞车是调度重叠，不是故障")
        self.assertEqual(store.state_get(self.db(), "last_run:docs.pages", ""), "",
                         "跳过的轮次不能推进任何状态")

    def test_every_task_failed_returns_nonzero(self) -> None:
        code = self._run({"docs.pages": failed_outcome()}, "docs")

        self.assertEqual(code, run.EXIT_ROUND_FAILED)
        self.assertEqual(len(self.mailer.calls), 1, "整轮失败必须发一封告警")

    def test_single_task_failure_with_healthy_source_returns_zero(self) -> None:
        code = self._run({"docs.pages": failed_outcome("docs.pages", "docs")},
                         "docs", "app")

        self.assertEqual(code, run.EXIT_OK, "状态已记，不该让 systemd 报警")
        self.assertEqual(self.mailer.calls, [])

    def test_partial_object_failure_returns_zero(self) -> None:
        outcome = outcome_of(
            "docs.pages", "docs",
            compare.ObjectResult(key="a", status=compare.STATUS_UNCHANGED),
            compare.ObjectResult(key="b", status=compare.STATUS_FETCH_FAILED,
                                 detail="403 没抓到"))

        self.assertEqual(self._run({"docs.pages": outcome}, "docs"), run.EXIT_OK)

    def test_dry_run_does_not_send_the_failure_alert(self) -> None:
        """影子运行照常判失败、照常非零退出，但绝不发信、也不写冷却。"""
        code = self._run({"docs.pages": failed_outcome()}, "docs", extra=("--dry-run",))

        self.assertEqual(code, run.EXIT_ROUND_FAILED)
        self.assertEqual(self.mailer.calls, [], "影子运行不许发信")
        self.assertFalse(run._health_path(self.data_dir).exists())

    def test_uncaught_exception_from_main_returns_nonzero(self) -> None:
        argv = ["--data-dir", str(self.data_dir), "--force", "--no-judge",
                "--no-publish", "--no-notify", "--source", "docs"]
        with mock.patch.object(run, "_configure_logging"), \
                mock.patch.object(store, "open_db", side_effect=RuntimeError("db down")), \
                contextlib.redirect_stdout(io.StringIO()):
            code = run.main(argv)

        self.assertEqual(code, run.EXIT_ROUND_FAILED, "数据库打不开必须非零")


class LoggingConfigTests(unittest.TestCase):
    """A3：入口必须 basicConfig（时间 + 级别 + 消息，走 stderr），且不泄露密钥。"""

    def setUp(self) -> None:
        root = logging.getLogger()
        self.saved_handlers = root.handlers[:]
        self.saved_level = root.level
        root.handlers.clear()

        def restore() -> None:
            root.handlers.clear()
            root.handlers.extend(self.saved_handlers)
            root.setLevel(self.saved_level)

        self.addCleanup(restore)

    def _capture(self, *, env: dict | None = None, level: int = logging.INFO,
                 message: str = "发布成功：事件 x") -> str:
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stderr(buf):
            run._configure_logging()
            logging.getLogger("pipeline.publish").log(level, message)
        return buf.getvalue()

    def test_info_messages_reach_stderr_with_time_and_level(self) -> None:
        text = self._capture()
        self.assertIn("INFO", text)
        self.assertIn("pipeline.publish", text)
        self.assertIn("发布成功", text)
        self.assertRegex(text, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

    def test_level_can_be_overridden_by_env(self) -> None:
        text = self._capture(env={"PIPELINE_LOG_LEVEL": "DEBUG"},
                             level=logging.DEBUG, message="调试细节")
        self.assertIn("DEBUG", text)

    def test_unknown_level_falls_back_to_info(self) -> None:
        text = self._capture(env={"PIPELINE_LOG_LEVEL": "NOT-A-LEVEL"}, message="仍然输出")
        self.assertIn("仍然输出", text)
        self.assertIn("NOT-A-LEVEL", text, "写错的级别要提示，不能静默")

    def test_secrets_never_land_in_the_log(self) -> None:
        text = self._capture(env={"INGEST_TOKEN": "super-secret-token"})
        self.assertNotIn("super-secret-token", text)

    def test_main_initialises_logging(self) -> None:
        with mock.patch.object(run, "_configure_logging") as configure, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run.main(["--list"]), run.EXIT_OK)
        configure.assert_called_once_with()


class BalanceAlertTests(unittest.TestCase):
    """余额日消耗告警：旧链路 webwatch 的能力，切换后不能丢。

    与故障告警同属运维出口：不受 --no-notify 影响，但影子运行不发信、也不写
    「今天已告」——否则影子跑会压掉正式跑当天的第一封。
    """

    def setUp(self) -> None:
        self.tmp = temp_dir("run-balance-")
        self.addCleanup(cleanup, self.tmp)
        self.db = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.db.close)
        self.mailer = RecordingMailer()

    def summary(self, spend: float, *, day: str = "2026-12-06") -> dict:
        return {"currency": "CNY", "amount": 8.0, "today": day,
                "today_spend": spend, "today_spend_since_watch": spend,
                "yesterday_spend": 0.0, "last7_spend": spend, "points": 3}

    def outcomes(self, summary: dict | None) -> list:
        outcome = ok_outcome("fingerprint.balance", "fingerprint")
        if summary is not None:
            outcome.observations["balance"] = summary
        return [outcome]

    def alert(self, summary: dict | None, *, dry_run: bool = False) -> None:
        run._maybe_balance_alert(self.outcomes(summary), conn=self.db,
                                 cycle_at=CYCLE, mailer=self.mailer,
                                 dry_run=dry_run)

    def test_spend_above_threshold_sends_one_mail(self) -> None:
        self.alert(self.summary(0.02))
        self.assertEqual(len(self.mailer.calls), 1)
        subject, body, _html = self.mailer.calls[0]
        self.assertIn("余额消耗超过", subject)
        self.assertIn("开始监控后今日消耗", body)
        self.assertIn("2026-12-06", body)

    def test_same_day_never_alerts_twice(self) -> None:
        self.alert(self.summary(0.02))
        self.alert(self.summary(0.05))
        self.assertEqual(len(self.mailer.calls), 1)

    def test_next_day_alerts_again(self) -> None:
        self.alert(self.summary(0.02))
        self.alert(self.summary(0.02, day="2026-12-07"))
        self.assertEqual(len(self.mailer.calls), 2)

    def test_spend_below_threshold_stays_silent(self) -> None:
        self.alert(self.summary(0.001))
        self.assertEqual(self.mailer.calls, [])

    def test_dry_run_does_not_send_or_mark_the_day(self) -> None:
        self.alert(self.summary(0.02), dry_run=True)
        self.assertEqual(self.mailer.calls, [])
        self.assertEqual(store.state_get(self.db, run.BALANCE_ALERT_DAY_KEY, ""), "")
        self.alert(self.summary(0.02))
        self.assertEqual(len(self.mailer.calls), 1, "影子跑过之后正式跑仍然要发")

    def test_failed_send_does_not_mark_the_day(self) -> None:
        self.mailer.result = False
        with mock.patch.object(notify, "time", wraps=notify.time) as clock:
            clock.sleep.return_value = None
            self.alert(self.summary(0.02))
        self.assertEqual(clock.sleep.call_args_list, [mock.call(2.0), mock.call(5.0)])
        self.assertEqual(len(self.mailer.calls), notify.MAX_ATTEMPTS)
        self.assertEqual(store.state_get(self.db, run.BALANCE_ALERT_DAY_KEY, ""), "")
        self.mailer.result = True
        self.mailer.calls.clear()
        self.alert(self.summary(0.02))
        self.assertEqual(len(self.mailer.calls), 1, "没发出去不能沉默一整天")
        self.assertEqual(store.state_get(self.db, run.BALANCE_ALERT_DAY_KEY, ""),
                         "2026-12-06")

    def test_no_balance_observation_is_a_noop(self) -> None:
        self.alert(None)
        self.assertEqual(self.mailer.calls, [])


if __name__ == "__main__":
    unittest.main()
