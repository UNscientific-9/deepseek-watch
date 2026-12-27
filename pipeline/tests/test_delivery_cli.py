"""--delivery 查询命令：每条事件的上站 / 推送状态（D30）。

只读本地库，不改状态、不发请求；不碰站点页面。覆盖三种状态：
已推送、已上站未推送、未上站，以及最近一次失败原因。
"""

from __future__ import annotations

import contextlib
import io
import sqlite3
import unittest

from pipeline import config, run, store
from pipeline.tests.support import cleanup, temp_dir


class DeliveryQueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = temp_dir("delivery-")
        # 清理按后进先出跑：先关库再删目录，否则 Windows 上 sqlite 文件还占着。
        self.addCleanup(cleanup, self.dir)
        self.db_path = config.data_paths(self.dir).db
        self.conn = store.open_db(self.db_path)
        self.addCleanup(self.conn.close)
        self._add("e1", published=True, pushed=True)
        self._add("e2", published=True, pushed=False)
        self._add("e3", published=False, pushed=False)
        store.upsert_event(self.conn, {
            "id": "e4", "source": "docs", "kind": "page_text",
            "level": 2, "title": "还没判读", "summary": "",
        })
        for key, reason in (("notify:e2", "通知失败（详见日志）"),
                            ("publish:e3", "发布失败（详见日志）")):
            store.state_set(self.conn, run.DELIVERY_ERROR_PREFIX + key, reason)

    def _add(self, event_id: str, *, published: bool, pushed: bool) -> None:
        store.upsert_event(self.conn, {
            "id": event_id, "source": "docs", "kind": "page_text",
            "level": 2, "title": "标题 " + event_id, "summary": "摘要",
        })
        store.set_analysis(self.conn, event_id, {
            "level": 2,
            "summary_points": ["页面内容出现更新"],
            "analysis": {"sections": [{"title": "变化", "text": "文案从 A 变成 B。"}]},
            "impacts": ["调用方需要核对"],
        }, 2)
        if published:
            store.mark_published(self.conn, event_id)
        if pushed:
            store.mark_pushed(self.conn, event_id)

    def _cli(self, func, *args, code: int = 0) -> str:
        """跑一个 CLI 入口，顺带断言退出码，返回它打印的内容。"""
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(func(*args), code)
        return buffer.getvalue()

    def _deliver(self, event, action) -> tuple:
        return run._deliver_queue(self.conn, [event], kind="notify", action=action)

    def test_single_event_shows_all_states_and_reason(self) -> None:
        for event_id, expected in (
                ("e2", ("上站：已上站", "推送：未推送",
                        "最近一次通知失败：通知失败（详见日志）")),
                ("e3", ("上站：未上站", "最近一次发布失败：发布失败（详见日志）")),
                ("e1", ("上站：已上站", "推送：已推送"))):
            with self.subTest(event=event_id):
                output = self._cli(run._print_delivery_event, self.conn, event_id)
                for text in expected:
                    self.assertIn(text, output)

    def test_unjudged_event_explains_d5(self) -> None:
        output = self._cli(run._print_delivery_event, self.conn, "e4")
        self.assertIn("尚未判读", output)
        self.assertIn("按 D5 不上站、不推送", output)

    def test_unknown_event_returns_nonzero(self) -> None:
        output = self._cli(run._print_delivery_event, self.conn, "missing", code=2)
        self.assertIn("未找到事件", output)

    def test_recent_list_contains_all_events(self) -> None:
        output = self._cli(run._print_recent_delivery, self.conn)
        for event_id in ("e1", "e2", "e3", "e4"):
            self.assertIn(event_id, output)
        for text in ("[已上站 / 已推送]", "[已上站 / 未推送]", "[未上站 / 未推送]"):
            self.assertIn(text, output)

    def test_deliver_queue_records_and_clears_failure_reason(self) -> None:
        event = store.get_event(self.conn, "e2")
        done, failures = self._deliver(event, lambda _event_id: False)
        self.assertEqual(done, 0)
        self.assertEqual(len(failures), 1)
        self.assertEqual(run._delivery_error(store.get_delivery_event(self.conn, "e2"), "notify"),
                         "通知失败（详见日志）")

        done, failures = self._deliver(event, lambda _event_id: True)
        self.assertEqual((done, failures), (1, []))
        self.assertEqual(run._delivery_error(store.get_delivery_event(self.conn, "e2"), "notify"), "")

    def test_notify_failures_stop_after_max_attempts(self) -> None:
        """C-05：永久失败的收件人 / 群不能每 5 分钟重试一次，到上限转死信。"""
        event = store.get_event(self.conn, "e2")
        for _ in range(config.NOTIFY_MAX_ATTEMPTS - 1):
            done, failures = self._deliver(event, lambda _event_id: False)
            self.assertEqual(done, 0)
            self.assertNotIn("exhausted", failures[0], "还没到上限，应继续重试")
        # 第 N 次失败：这次既算失败，也立刻转死信
        done, failures = self._deliver(event, lambda _event_id: False)
        self.assertTrue(failures[0].get("exhausted"))

        # 之后不再调用发送：坏收件人不会把每轮都拖成一次失败
        calls = {"n": 0}

        def never(_event_id: str) -> bool:
            calls["n"] += 1
            return False

        done, failures = self._deliver(event, never)
        self.assertEqual(calls["n"], 0, "死信之后不许再重试")
        self.assertTrue(failures[0].get("exhausted"))

        # 冷却期没过之前继续按死信处理，不会每轮重试
        done, failures = self._deliver(event, never)
        self.assertEqual(calls["n"], 0)
        self.assertTrue(failures[0].get("exhausted"))

        # 冷却期过了自动给一次新机会（不需要人工改库）
        store.state_set(
            self.conn, run.DELIVERY_DEAD_PREFIX + "notify:e2",
            (store.parse_iso(store.now_iso()) - run.NOTIFY_DEAD_COOLDOWN * 2).isoformat())
        done, failures = self._deliver(event, lambda _event_id: True)
        self.assertEqual((done, failures), (1, []))
        self.assertEqual(
            run._attempts(self.conn, run.DELIVERY_ATTEMPTS_PREFIX + "notify:", "e2"), 0)
        self.assertEqual(
            store.state_get(self.conn, run.DELIVERY_DEAD_PREFIX + "notify:e2", ""), "")

    def test_cli_single_and_list(self) -> None:
        output = self._cli(run.main, ["--data-dir", str(self.dir), "--delivery", "e2"])
        self.assertIn("上站：已上站", output)

        output = self._cli(run.main, ["--data-dir", str(self.dir), "--delivery"])
        self.assertIn("最近", output)
        self.assertIn("e1", output)

    def _single_event_reads(self, event_id: str, code: int = 0):
        statements: list[str] = []
        columns: set[tuple[str, str]] = set()

        def authorizer(action, table, column, _db, _trigger):
            if action == sqlite3.SQLITE_READ:
                columns.add((table, column))
            return sqlite3.SQLITE_OK

        self.conn.set_trace_callback(statements.append)
        self.conn.set_authorizer(authorizer)
        try:
            output = self._cli(run._print_delivery_event, self.conn, event_id, code=code)
        finally:
            self.conn.set_trace_callback(None)
            self.conn.set_authorizer(None)
        return output, statements, columns

    def test_single_event_skips_body_and_uses_at_most_two_queries(self) -> None:
        big = "正文" * 50_000
        self.conn.execute(
            "UPDATE events SET summary = ?, analysis_json = ?, changes_json = ? WHERE id = 'e2'",
            (big, big, big),
        )
        self.conn.commit()
        store.state_set(self.conn, run.PUBLISH_ATTEMPTS_PREFIX + "e2", "3")
        store.state_set(self.conn, run.PUBLISH_DEAD_PREFIX + "e2", "1")
        store.state_set(self.conn, run.DELIVERY_ERROR_PREFIX + "publish:e2", " 发布失败 ")
        store.state_set(self.conn, run.DELIVERY_ERROR_PREFIX + "notify:e2", "\t通知失败\n")

        output, statements, columns = self._single_event_reads("e2")
        self.assertLessEqual(len(statements), 2)
        body = {"summary", "analysis_json", "changes_json", "structured_json", "evidence_json"}
        self.assertFalse({column for table, column in columns if table == "events"} & body)
        for text in ("上站：已上站", "推送：未推送", "发布重试：已达上限 3 次，转死信",
                     "最近一次发布失败：发布失败", "最近一次通知失败：通知失败"):
            self.assertIn(text, output)
        self.assertLess(output.index("最近一次发布失败"), output.index("最近一次通知失败"))
        row = store.get_event(self.conn, "e2")
        self.assertEqual((row["summary"], row["analysis_json"]), (big, big))

        for key in (run.DELIVERY_ERROR_PREFIX + "publish:e2",
                    run.DELIVERY_ERROR_PREFIX + "notify:e2"):
            store.state_set(self.conn, key, " \n\t")
        output = self._cli(run._print_delivery_event, self.conn, "e2")
        self.assertNotIn("最近一次发布失败", output)
        self.assertNotIn("最近一次通知失败", output)

        output, statements, _ = self._single_event_reads("missing", code=2)
        self.assertIn("未找到事件：missing", output)
        self.assertLessEqual(len(statements), 2)

    def test_single_event_preserves_dead_letter_truthiness_and_bad_attempts(self) -> None:
        attempts_key = run.PUBLISH_ATTEMPTS_PREFIX + "e3"
        dead_key = run.PUBLISH_DEAD_PREFIX + "e3"
        for attempts, dead, expected, absent in (
                ("2", "", "发布重试：已失败 2 次，下一轮继续重试", "转死信"),
                ("2", " ", "发布重试：已达上限 2 次，转死信", ""),
                ("abc", "1", "发布重试：已达上限 0 次，转死信", ""),
                ("-3", "", "", "发布重试：")):
            with self.subTest(attempts=attempts, dead=dead):
                store.state_set(self.conn, attempts_key, attempts)
                store.state_set(self.conn, dead_key, dead)
                output = self._cli(run._print_delivery_event, self.conn, "e3")
                if expected:
                    self.assertIn(expected, output)
                if absent:
                    self.assertNotIn(absent, output)


if __name__ == "__main__":
    unittest.main()
