"""ledger.py 的测试：差异总账（JSONL）与「被过滤清单」。

要证明：
1. 每轮每个对象一行，一行一个合法 JSON，按天分文件、追加写；
2. 原因分得清「正常变化 / 仅原始哈希变化 / 未变 / 抓取失败」；
3. summarize_day 只列「原始哈希变过但没出事件或没上站」的条目，正常变化不进去；
4. run.py 的接线（_record_ledger）按事件真实的上站状态记账。
"""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path

from pipeline import compare, ledger, levels, run, store

from pipeline.tests.test_run import (DeliveryTestCase, FakeAgent, FakeMailer, FakePost,
                                     FakeQq)


class LedgerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = (Path.cwd() / ".tmp" / "pipeline-ledger-tests"
                         / self._testMethodName)
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def outcome(self, results: list[compare.ObjectResult], *, task_id: str = "docs.pages",
                source: str = "docs") -> compare.Outcome:
        outcome = compare.Outcome(task_id=task_id, source=source,
                                  cycle_at="2026-12-03T10:00:00+08:00")
        outcome.results.extend(results)
        outcome.total = len(results)
        outcome.covered = len(results)
        outcome.finalize()
        return outcome

    def record(self, outcome, cycle_at: str = "2026-12-03T10:00:00+08:00") -> Path:
        return ledger.record_round(self.data_dir, [outcome], events={}, published={},
                                   cycle_at=cycle_at)


def result(key: str, status: str, *, raw: str = "", norm: str = "",
           before_raw: str = "", before_norm: str = "") -> compare.ObjectResult:
    return compare.ObjectResult(key=key, status=status, raw_sha=raw, norm_sha=norm,
                                before_raw_sha=before_raw, before_norm_sha=before_norm)


class RowTests(unittest.TestCase):
    def test_row_reason(self) -> None:
        cases = (
            # 正常变化：原始哈希与归一化哈希都变了，出了事件并上站。
            ("normal_change", result("a", "changed", raw="new", norm="n2",
                                     before_raw="old", before_norm="n1"),
             {"event": "e1", "published": True}, ledger.REASON_CHANGED,
             {"changed": True, "raw_changed": True}),
            # 只变了易变值：归一化后一致 = 判定没变化。
            ("raw_only", result("a", "changed", raw="new", norm="same",
                                before_raw="old", before_norm="same"),
             {"event": "e1", "published": True}, ledger.REASON_RAW_ONLY,
             {"changed": False, "raw_changed": True}),
            ("unchanged", result("a", "unchanged", raw="same", norm="same",
                                 before_raw="same", before_norm="same"),
             {}, ledger.REASON_UNCHANGED, {"raw_changed": False}),
            ("fetch_failed", result("a", "fetch_failed"), {},
             ledger.REASON_FETCH_FAILED, {}),
            ("parse_failed", result("a", "parse_failed"), {},
             ledger.REASON_PARSE_FAILED, {}),
            # 新页面也算正常变化。
            ("new_page", result("a", "new", raw="h1", norm="n1"), {},
             ledger.REASON_CHANGED, {}),
        )
        for name, item, kwargs, reason, flags in cases:
            with self.subTest(case=name):
                row = ledger.row_for(item, source="docs", task_id="docs.pages",
                                     cycle_at="2026-12-03T10:00:00+08:00", **kwargs)
                self.assertEqual(row["reason"], reason)
                for field, expected in flags.items():
                    self.assertEqual(row[field], expected, field)


class AppendTests(LedgerTestBase):
    def test_rows_are_appended_to_daily_file_and_each_line_parses(self) -> None:
        path = self.record(self.outcome([result("a", "unchanged", raw="h", norm="n")]))
        self.assertEqual(path, ledger.ledger_path(self.data_dir, "2026-12-03"))
        self.record(self.outcome([result("b", "changed", raw="h2", norm="n2",
                                         before_raw="h1", before_norm="n1")]),
                    "2026-12-03T10:05:00+08:00")
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2, "追加写，不能覆盖上一轮")
        rows = [json.loads(line) for line in lines]
        self.assertEqual([row["key"] for row in rows], ["a", "b"])
        self.assertEqual(rows[0]["task_id"], "docs.pages")
        self.assertEqual(rows[0]["source"], "docs")
        self.assertEqual(rows[1]["reason"], ledger.REASON_CHANGED)

    def test_old_days_are_compressed_but_still_readable(self) -> None:
        """跨天之后前一天的明文会被压成 .gz（B-11），读的时候两种都认。"""
        outcome = self.outcome([result("a", "unchanged")])
        self.record(outcome, "2026-12-03T23:59:00+08:00")
        self.record(outcome, "2026-12-04T00:01:00+08:00")
        self.assertFalse(ledger.ledger_path(self.data_dir, "2026-12-03").exists())
        self.assertTrue(ledger.packed_path(self.data_dir, "2026-12-03").exists())
        self.assertEqual([row["key"] for row in ledger.read_day(self.data_dir, "2026-12-03")],
                         ["a"])
        # 当天文件还在追加写，不能被压。
        self.assertTrue(ledger.ledger_path(self.data_dir, "2026-12-04").exists())

    def test_compressed_ledger_keeps_summarize_day_working(self) -> None:
        outcome = self.outcome([result("a", "changed")])
        self.record(outcome, "2026-12-03T10:00:00+08:00")
        self.record(outcome, "2026-12-04T10:00:00+08:00")
        self.assertIn("2026-12-03", ledger.summarize_day(self.data_dir, "2026-12-03"))

    def test_ledger_objects_are_included(self) -> None:
        outcome = self.outcome([result("page", "unchanged")])
        outcome.ledger_objects.append(result("asset.js", "unchanged", raw="h2",
                                             norm="n", before_raw="h1",
                                             before_norm="n"))
        self.record(outcome)
        rows = ledger.read_day(self.data_dir, "2026-12-03")
        self.assertEqual([row["key"] for row in rows], ["page", "asset.js"])
        self.assertEqual(rows[1]["reason"], ledger.REASON_RAW_ONLY)

    def test_no_rows_means_no_file(self) -> None:
        self.assertIsNone(ledger.append_rows(self.data_dir, [], cycle_at="2026-12-03"))
        self.assertFalse(ledger.ledger_path(self.data_dir, "2026-12-03").exists())

    def test_broken_line_is_skipped(self) -> None:
        path = ledger.ledger_path(self.data_dir, "2026-12-03")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"key": "ok"}\n不是 JSON\n', encoding="utf-8")
        self.assertEqual([row["key"] for row in ledger.read_day(self.data_dir, "2026-12-03")],
                         ["ok"])


class SummarizeTests(LedgerTestBase):
    def _round(self, results, *, events, published, task_id="chat.page",
               source="chat") -> None:
        ledger.record_round(self.data_dir, [self.outcome(results, task_id=task_id,
                                                         source=source)],
                            events=events, published=published,
                            cycle_at="2026-12-03T10:00:00+08:00")

    def test_lists_filtered_entries_and_skips_normal_changes(self) -> None:
        # 只变了易变值、而且没出事件（任务级没事件）→ 必须出现在被过滤清单里
        raw_only = result("https://chat.deepseek.com/", "changed",
                          raw="aaaaaaaaaaaaaaaaaaaa", norm="nnnnnnnnnnnnnnnnnnnn",
                          before_raw="bbbbbbbbbbbbbbbbbbbb", before_norm="nnnnnnnnnnnnnnnnnnnn")
        # 正常变化：出了事件并上站 —— 不在「被过滤清单」里
        normal = result("https://platform.deepseek.com/app.js", "changed",
                        raw="cccccccccccccccccccc", norm="dddddddddddddddddddd",
                        before_raw="eeeeeeeeeeeeeeeeeeee", before_norm="ffffffffffffffffffff")
        self._round([raw_only], events={}, published={})
        self._round([normal], events={"platform.page": ["evt-1"]},
                    published={"platform.page": True},
                    task_id="platform.page", source="platform")
        text = ledger.summarize_day(self.data_dir, "2026-12-03")
        self.assertIn("被过滤清单", text)
        self.assertIn("1 / 2 条", text)
        self.assertIn("https://chat.deepseek.com/", text)
        self.assertIn("仅原始哈希变化", text)
        self.assertNotIn("app.js", text, "正常变化不该出现在被过滤清单里")
        self.assertIn("aaaaaaaaaaaa", text, "要带哈希前后对比")
        self.assertIn("bbbbbbbbbbbb", text)

    def test_filtered_reasons_are_listed(self) -> None:
        cases = (
            # 出了事件但没上站。
            ("event_without_publish", {"chat.page": ["evt-2"]}, {"chat.page": False},
             ("已出事件未上站", "evt-2")),
            # 根本没出事件。
            ("no_event", {}, {}, ("未出事件",)),
        )
        for name, events, published, needles in cases:
            with self.subTest(case=name):
                row = result("https://chat.deepseek.com/", "changed",
                             raw="new", norm="n2", before_raw="old", before_norm="n1")
                self._round([row], events=events, published=published)
                text = ledger.summarize_day(self.data_dir, "2026-12-03")
                for needle in needles:
                    self.assertIn(needle, text)

    def test_groups_by_task(self) -> None:
        self._round([result("a", "changed", raw="n2", norm="m2",
                            before_raw="n1", before_norm="m1")],
                    events={}, published={})
        self._round([result("b", "changed", raw="n4", norm="m4",
                            before_raw="n3", before_norm="m3")],
                    events={}, published={}, task_id="platform.page",
                    source="platform")
        text = ledger.summarize_day(self.data_dir, "2026-12-03")
        self.assertIn("- chat.page（chat）：1 条", text)
        self.assertIn("- platform.page（platform）：1 条", text)

    def test_empty_day_says_so(self) -> None:
        text = ledger.summarize_day(self.data_dir, "2026-12-03")
        self.assertIn("没有差异总账", text)

    def test_all_normal_changes_says_nothing_filtered(self) -> None:
        row = result("a", "changed", raw="new", norm="n2",
                     before_raw="old", before_norm="n1")
        self._round([row], events={"chat.page": ["evt-9"]},
                    published={"chat.page": True})
        text = ledger.summarize_day(self.data_dir, "2026-12-03")
        self.assertIn("没有需要解释的条目", text)


RAW_ONLY_SIGNAL = {
    "kind": "raw_only_change",
    "page": "https://chat.deepseek.com/",
    "before_sha": "a" * 64,
    "after_sha": "b" * 64,
    "detail": "页面外壳原始哈希变化，归一化后与上一版一致"
              "（访客 IP / CSRF / 请求时间戳之外没有差异）",
}


class RunOnceLedgerTests(DeliveryTestCase):
    """整轮跑下来：raw_only_change 只留痕（判读给 0 级），账本按真实上站状态写。"""

    SOURCE = "chat"
    TASK_ID = "chat.page"
    SIGNALS = [RAW_ONLY_SIGNAL]

    def setUp(self) -> None:
        super().setUp()
        # 真实的 compare 会把双哈希写进 ObjectResult；这里的假 outcome 也要带上，
        # 否则账本只能按状态猜原因。
        self.outcome = compare.Outcome(task_id=self.TASK_ID, source=self.SOURCE,
                                       cycle_at="2026-12-02T10:00:00+08:00")
        self.outcome.results.append(compare.ObjectResult(
            key="https://chat.deepseek.com/", status=compare.STATUS_CHANGED,
            signals=[dict(RAW_ONLY_SIGNAL)],
            raw_sha="b" * 64, norm_sha="n" * 64,
            before_raw_sha="a" * 64, before_norm_sha="n" * 64))
        self.outcome.total = 1
        self.outcome.covered = 1
        self.outcome.finalize()

    def _ledger_rows(self) -> list[dict]:
        """当天账本的行（日期由 run_once 自己的 cycle_at 决定，不取假 outcome 的）。"""
        files = sorted((self.data_dir / "ledger").glob("*.jsonl"))
        self.assertTrue(files, "每轮必须写差异总账")
        return [json.loads(line) for line in
                files[-1].read_text(encoding="utf-8").splitlines() if line.strip()]

    def _summary(self) -> str:
        files = sorted((self.data_dir / "ledger").glob("*.jsonl"))
        self.assertTrue(files, "每轮必须写差异总账")
        return ledger.summarize_day(self.data_dir, files[-1].stem)

    def test_raw_only_round_is_archived_and_recorded_in_ledger(self) -> None:
        # 级别由判读给：这里让假模型判 0 级（只变了易变值 = 噪音）。
        code, output = self.run_pipeline(agent=FakeAgent(level=levels.LEVEL_NOISE),
                                         post=FakePost(), mailer=FakeMailer(), qq=FakeQq())
        self.assertEqual(code, 0)
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["level"], levels.LEVEL_NOISE)
        self.assertEqual(events[0]["published"], 1, "0 级照常上站归档")
        self.assertEqual(events[0]["pushed"], 1, "0 级不推送，但要离开待推送队列")
        rows = self._ledger_rows()
        raw_only_rows = [row for row in rows if row["reason"] == ledger.REASON_RAW_ONLY]
        self.assertEqual(len(raw_only_rows), 1, rows)
        self.assertTrue(raw_only_rows[0]["raw_changed"])
        self.assertFalse(raw_only_rows[0]["changed"])
        self.assertTrue(raw_only_rows[0]["event"], "0 级事件也要记事件 id")
        self.assertTrue(raw_only_rows[0]["published"])
        # 已经留痕并上站的变化不算「被过滤」
        self.assertIn("没有需要解释的条目", self._summary())

    def test_without_judge_the_round_shows_up_as_filtered(self) -> None:
        """判读被跳过 = 没上站：账本要把这条明确列进「被过滤清单」。"""
        code, _output = self.run_pipeline("--no-judge", post=FakePost(), mailer=FakeMailer(),
                                          qq=FakeQq())
        self.assertEqual(code, 0)
        text = self._summary()
        self.assertIn("仅原始哈希变化", text)
        self.assertIn("已出事件未上站", text)


class RunWiringTests(LedgerTestBase):
    """run.py 的接线：按事件真实的上站状态写账。"""

    def setUp(self) -> None:
        super().setUp()
        self.conn = store.open_db(self.data_dir / "t.sqlite3")

    def tearDown(self) -> None:
        self.conn.close()
        super().tearDown()

    def _event(self, event_id: str, *, published: bool) -> None:
        store.upsert_event(self.conn, {"id": event_id, "source": "docs",
                                       "kind": "page", "level": 0, "title": "t",
                                       "summary": ""})
        if published:
            store.mark_published(self.conn, event_id)

    def test_published_flag_comes_from_store(self) -> None:
        cases = (("evt-a", True, "2026-12-03"), ("evt-b", False, "2026-12-04"))
        for event_id, published, day in cases:
            with self.subTest(event=event_id):
                self._event(event_id, published=published)
                outcome = self.outcome([result("a", "changed", raw="new", norm="n2",
                                               before_raw="old", before_norm="n1")])
                run._record_ledger(self.conn, [outcome], {"docs.pages": [event_id]},
                                   day + "T10:00:00+08:00", self.data_dir)
                rows = ledger.read_day(self.data_dir, day)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["published"], published)
                self.assertEqual(rows[0]["event"], event_id)
                summary = ledger.summarize_day(self.data_dir, day)
                if published:
                    self.assertIn("没有需要解释的条目", summary)
                else:
                    self.assertIn("已出事件未上站", summary)

    def test_ledger_cli_prints_summary(self) -> None:
        self._event("evt-c", published=False)
        outcome = self.outcome([result("a", "changed", raw="new", norm="n2",
                                       before_raw="old", before_norm="n1")])
        run._record_ledger(self.conn, [outcome], {"docs.pages": ["evt-c"]},
                           "2026-12-03T10:00:00+08:00", self.data_dir)
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = run.main(["--ledger", "2026-12-03",
                             "--data-dir", str(self.data_dir)])
        self.assertEqual(code, run.EXIT_OK)
        self.assertIn("被过滤清单", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
