"""每日日报的自测：轮次 / 事件 / 状态 / 疑似噪音都要能落进 markdown。"""

from __future__ import annotations

import datetime
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

from pipeline import daily_report, ledger, store


def _seed(conn, *, chat_detail: str, title: str) -> None:
    """灌两条轮次 + 一条事件：日报 / 邮件用例共用的固定素材。"""
    conn.execute(
        "INSERT INTO cycle_reports (cycle_at, source, checked, changed, unchanged, "
        "failed, parse_failed, complete, detail_json) VALUES "
        "(?, 'docs', 71, 0, 71, 0, 0, 1, '{}'), "
        "(?, 'chat', 1, 0, 0, 1, 0, 0, ?)",
        ("2026-12-05T10:00:00+08:00", "2026-12-05T10:05:00+08:00", chat_detail))
    conn.execute(
        "INSERT INTO events (id, source, kind, level, title, summary, created_at, "
        "updated_at, changes_json) VALUES "
        "(?, 'docs', 'asset', 1, ?, '', ?, ?, '[]')",
        ("pipeline:docs:x", title, "2026-12-05T10:00:00+08:00", "2026-12-05T10:00:00+08:00"))
    conn.commit()


class _ReportCase(unittest.TestCase):
    """日报用例共用：独立数据目录 + 一个 sqlite 连接。"""

    def setUp(self) -> None:
        self.dir = str(Path.cwd() / ".tmp" / "daily-report-tests" / self._testMethodName)
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir, exist_ok=True)
        self.conn = store.open_db(os.path.join(self.dir, "pipeline.sqlite3"))

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class DailyReportTests(_ReportCase):
    def test_digit_day_and_legacy_wildcard_keep_cycle_selection(self) -> None:
        stamps = ["2026-12-04T23:59", "2026-12-05", "2026-12-05T01:00",
                  "2026-12-05T01:00", "2026-12-06T00:00", "2026-12-15T01:00",
                  "2026-12-05中", "2026-12-05\0tail", "AbCd"]
        self.conn.executemany("INSERT INTO cycle_reports(cycle_at,source,checked) VALUES(?,?,?)",
                              [(t, "docs", i) for i, t in enumerate(stamps)])
        for prefix in ("2026-12-05", "2026-12-_5", "2026-12-%", "abc", ""):
            with self.subTest(prefix=prefix):
                expected = [tuple(x) for x in self.conn.execute(
                    "SELECT cycle_at,checked FROM cycle_reports WHERE cycle_at LIKE ? ORDER BY cycle_at",
                    (prefix + "%",))]
                actual = [(x["cycle_at"], x["checked"])
                          for x in daily_report._cycles(self.conn, prefix)]
                self.assertEqual(actual, expected)

    def test_out_bare_filename_does_not_crash(self) -> None:
        """--out 只给文件名（不带目录）时不能 makedirs("") 崩掉。"""
        old_cwd = os.getcwd()
        os.chdir(self.dir)
        try:
            code = daily_report.main(
                ["--data-dir", self.dir, "--out", "report.md"])
        finally:
            os.chdir(old_cwd)
        self.assertEqual(code, 0)
        self.assertTrue((Path(self.dir) / "report.md").is_file())

    def test_report_counts_rounds_and_events(self) -> None:
        _seed(self.conn, chat_detail='{"task": "chat.page", "notes": ["抓取失败"]}',
              title="DeepSeek 中文首页前端重新构建，正文无变化")
        report = daily_report.build_report(self.dir, "2026-12-05")
        self.assertIn("轮次数 | 2", report)
        self.assertIn("不完整轮 | 1", report)
        self.assertIn("新事件 | 1", report)
        self.assertIn("疑似噪音", report)
        self.assertIn("DeepSeek 中文首页前端重新构建", report)


class DailyReportEmailTests(_ReportCase):
    """日报邮件（E-04）：主题带日期与事件数，HTML 用表格排版，纯文本可直接读。"""

    def setUp(self) -> None:
        super().setUp()
        _seed(self.conn, chat_detail='{"task": "chat.page"}', title="首页文案 <新增> 与 | 竖线")

    def test_subject_has_day_count_and_trouble(self) -> None:
        subject = daily_report.build_subject(daily_report.collect(self.dir, "2026-12-05"))
        self.assertIn("2026-12-05", subject)
        self.assertIn("1 条新事件", subject)
        # 有一轮不完整 + 一次抓取失败，主题里必须能一眼看到
        self.assertIn("1 轮不完整", subject)
        self.assertIn("抓取失败 1", subject)

    def test_html_has_table_and_escapes_content(self) -> None:
        data = daily_report.collect(self.dir, "2026-12-05")
        _subject, text, document = daily_report.render_email(data)
        self.assertIn("<table", document)
        self.assertIn("</table>", document)
        # 事件标题里的尖括号必须转义，不能被当成 HTML
        self.assertIn("&lt;新增&gt;", document)
        self.assertNotIn("<新增>", document)
        # 纯文本版就是 markdown，仍可直接读
        self.assertIn("## 总览", text)

    def test_main_without_email_only_writes_file(self) -> None:
        out = os.path.join(self.dir, "reports", "2026-12-05.md")
        with mock.patch.object(daily_report.notify, "send_report") as sender:
            code = daily_report.main(["--data-dir", self.dir, "--day", "2026-12-05", "--out", out])
        self.assertEqual(code, 0)
        sender.assert_not_called()
        self.assertTrue(os.path.isfile(out))

    def test_main_with_email_sends_once(self) -> None:
        out = os.path.join(self.dir, "reports", "2026-12-05.md")
        with mock.patch.object(daily_report.notify, "send_report", return_value=True) as sender:
            code = daily_report.main(["--data-dir", self.dir, "--day", "2026-12-05",
                                      "--out", out, "--email"])
        self.assertEqual(code, 0)
        self.assertEqual(sender.call_count, 1)
        subject, text, document = sender.call_args[0]
        self.assertIn("2026-12-05", subject)
        self.assertIn("## 总览", text)
        self.assertIn("<table", document)

    def test_ledger_stats_read_compressed_day(self) -> None:
        # B-11 之后昨天的总账是 .gz，日报仍要能数出条数
        day = "2026-12-05"
        path = ledger.ledger_path(self.dir, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"changed": true}\n{"changed": false}\n', encoding="utf-8")
        self.assertEqual(daily_report._ledger_stats(self.dir, day), (2, 1))
        ledger.compress_day(path)
        self.assertEqual(daily_report._ledger_stats(self.dir, day), (2, 1))

    def test_main_defaults_to_yesterday(self) -> None:
        # 07:00 跑的任务报「昨天」；报今天只会得到一份几乎空的半天报告
        out = os.path.join(self.dir, "reports", "default.md")
        code = daily_report.main(["--data-dir", self.dir, "--out", out])
        self.assertEqual(code, 0)
        expected = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        with open(out, encoding="utf-8") as handle:
            self.assertIn(expected, handle.read())

    def test_main_with_email_returns_nonzero_when_send_fails(self) -> None:
        out = os.path.join(self.dir, "reports", "2026-12-05.md")
        with mock.patch.object(daily_report.notify, "send_report", return_value=False):
            code = daily_report.main(["--data-dir", self.dir, "--day", "2026-12-05",
                                      "--out", out, "--email"])
        self.assertEqual(code, 1)

