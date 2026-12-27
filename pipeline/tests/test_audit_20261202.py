"""2026-12-02 独立审核 15 条问题的回归用例。

每条对应一个真实触发路径：修复前必须红，修复后必须绿。
按审核清单编号组织，便于以后对照（第 9 / 15 条在各自模块的测试里覆盖）。
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from pipeline import api, compare, config, extract, fetch as fetchmod, notify, rules, store
from pipeline.tests.support import cleanup, temp_dir
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response
from pipeline.tests.test_notify import (CLEAN_ENV, EVENT_ID, FakeMailer, FakeQQ,
                                        make_analysis)


class RebuildVerifyRegressionTests(CompareTestBase):
    """第 1 条：图片跳过 / 超过上限 / 一个都没核成，仍写「已确认内容一致」。

    2026-12-10 起「已确认内容一致」不再是 page_html 上的一个布尔字段，而是改名事实
    （kind=file_change / action=rename）上的 rebuild 标记：只有每个改名文件都真的
    抓回来逐字节比过，rebuild 才为 True；核不上就只写「仅资源文件名」。
    """

    SITEMAP = '<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>'
    BASE = "https://api-docs.deepseek.com/zh-cn/assets/img/logo."

    def _page(self, refs: list[str]) -> str:
        tags = "".join('<img src="' + ref + '">' for ref in refs)
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                + tags + '</body></html>')

    def _xml(self):
        return html_response(self.SITEMAP, headers={"Content-Type": "application/xml"})

    @staticmethod
    def _renames(outcome: compare.Outcome) -> list[dict]:
        return [s for s in outcome.signals
                if s.get("kind") == "file_change" and s.get("action") == "rename"]

    def test_image_only_rebuild_is_not_claimed_verified(self) -> None:
        task = self.docs_task()
        self.run_task(task, [self._xml(),
                             html_response(self._page([self.BASE + "0c15113f.png"]))])
        first = self.run_task(task, [self._xml(),
                                     html_response(self._page([self.BASE + "9ab31f02.png"])),
                                     FakeConn(body=b"PNG-SAME")])
        renames = self._renames(first)
        self.assertEqual(len(renames), 1, first.signals)
        self.assertFalse(renames[0].get("rebuild"),
                         "第一次见图片没有上一版可比，不能写「已确认内容一致」")
        self.assertEqual(renames[0]["renamed_count"], 1)

        second = self.run_task(task, [self._xml(),
                                      html_response(self._page([self.BASE + "77aa88bb.png"])),
                                      FakeConn(body=b"PNG-SAME")])
        renames = self._renames(second)
        self.assertEqual(len(renames), 1, second.signals)
        self.assertTrue(renames[0]["rebuild"], "图片字节一致可以判纯重建")
        self.assertEqual(renames[0]["renamed"],
                         ["logo.9ab31f02.png → logo.77aa88bb.png"])

    def test_more_than_verify_limit_is_not_claimed_verified(self) -> None:
        task = self.docs_task()
        base = "https://api-docs.deepseek.com/zh-cn/assets/js/chunk"
        count = compare._MAX_VERIFY_FILES + 1
        old_refs = [base + str(index) + ".0c15113f.js" for index in range(count)]
        page = ("<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>"
                + "".join('<script src="' + ref + '"></script>' for ref in old_refs)
                + "</body></html>")
        self.run_task(task, [self._xml(), html_response(page)])
        responses = [self._xml(), html_response(page.replace("0c15113f", "9ab31f02"))]
        responses.extend(FakeConn(body=b'var a="same";')
                         for _ in range(compare._MAX_VERIFY_FILES))
        outcome = self.run_task(task, responses)
        # 超过核对上限 = 有一批文件根本没核对：本轮必须有一条 TRUNCATED 结果，
        # 而不是只写一句 note 就宣布「完整」。
        truncated = [r for r in outcome.results if r.status == compare.STATUS_TRUNCATED]
        self.assertEqual([r.key for r in truncated], ["rebuild#verify"], outcome.results)
        self.assertFalse(outcome.complete,
                         "还有文件没核对，本轮不能判「完整」")
        renames = self._renames(outcome)
        self.assertEqual(len(renames), 1, outcome.signals)
        self.assertFalse(renames[0].get("rebuild"),
                         str(count) + " 个文件只核了前 "
                         + str(compare._MAX_VERIFY_FILES) + " 个，不能声称全部一致")
        self.assertEqual(renames[0]["renamed_count"], count,
                         "只核了一部分，但改名总数必须保留")


class PendingAssetRegressionTests(CompareTestBase):
    """第 3 条：新资源首次下载失败，页面 304 后永远不再重试。"""

    PAGE = ('<html><body><script src="https://chat.deepseek.com/main.11111111.js">'
            '</script>{extra}</body></html>')

    def test_new_asset_failure_is_retried_after_304(self) -> None:
        task = config.task("chat.page")
        self.run_task(task, [html_response(self.PAGE.format(extra="")),
                             FakeConn(body=b"var a=1;")])
        new_js = "https://chat.deepseek.com/b.22222222.js"
        failed = self.run_task(task, [
            html_response(self.PAGE.format(extra='<script src="' + new_js + '"></script>')),
            FakeConn(body=b"var a=1;"),
            fetchmod.FetchError(new_js, "timeout"),
        ])
        self.assertEqual(failed.count(compare.STATUS_FETCH_FAILED), 1)
        retried = self.run_task(task, [FakeConn(status=304, body=b""),
                                       FakeConn(body=b"var a=1;"),
                                       FakeConn(body=b"var b=2;")])
        self.assertTrue(retried.complete, "页面 304 后必须继续重试待补的新资源")
        self.assertEqual(retried.count(compare.STATUS_FETCH_FAILED), 0)


class DesktopBaselineRegressionTests(CompareTestBase):
    """第 4 条：版本变了但链接缺失，仍把新版本号写进基线。"""

    URL = "https://download.deepseek.com/dsh-desk/feeds/win-x64/stable.yml"

    def _task(self) -> dict:
        task = config.task("harness.desktop")
        task["feeds"] = (("win-x64", "stable", self.URL),)
        return task

    def _feed(self, version: str, *, download: str = "") -> FakeConn:
        body = "version: " + version + "\n"
        if download:
            body += "files:\n  - url: >-\n      " + download + "\n"
        return html_response(body)

    def test_version_change_without_link_does_not_advance_baseline(self) -> None:
        task = self._task()
        self.run_task(task, [self._feed("1.0.0", download="https://download.deepseek.com/a.exe")])
        missing = self.run_task(task, [self._feed("1.1.0")])
        self.assertEqual(missing.count(compare.STATUS_PARSE_FAILED), 1)
        baseline = compare.Baseline(task["id"], self.data_dir).load()
        self.assertEqual(baseline.get("win-x64/stable"), "1.0.0",
                         "链接缺失时不能把新版本号签收进基线")
        recovered = self.run_task(task, [self._feed("1.1.0", download="https://download.deepseek.com/b.exe")])
        self.assertEqual(len(recovered.signals), 1)
        self.assertEqual(recovered.signals[0]["version"], "1.1.0")


class FingerprintBaselineRegressionTests(CompareTestBase):
    """第 5 条：本轮没探到的模型，旧指纹被整体覆盖丢掉。"""

    def _task(self) -> dict:
        task = config.task("fingerprint.fp")
        task["api"] = dict(task["api"])
        task["api"].update({"max_models": 2, "max_paid_requests_per_round": 4,
                            "fallback_path": ""})
        return task

    def _probe_round(self, task: dict, results: list) -> compare.Outcome:
        """用一组假 API 响应跑一轮指纹探测（ApiError 实例会照样抛出去）。"""
        with mock.patch.object(api, "api_key", return_value="test-key"), \
             mock.patch.object(api, "request", side_effect=list(results)):
            return self.run_task(task, [])

    def test_probe_failure_does_not_drop_other_model_fingerprint(self) -> None:
        task = self._task()
        self._probe_round(task, [{"system_fingerprint": "FP_CHAT_1"},
                                 {"system_fingerprint": "FP_R1"}])
        self._probe_round(task, [api.ApiError("/chat/completions", "boom", 500),
                                 {"system_fingerprint": "FP_R1"}])
        outcome = self._probe_round(task, [{"system_fingerprint": "FP_CHAT_2"},
                                           {"system_fingerprint": "FP_R1"}])
        changes = [s for s in outcome.signals if s.get("kind") == "fingerprint_change"]
        self.assertEqual(len(changes), 1, "聊天模型换了指纹必须报出来")
        self.assertIn("deepseek-flash", changes[0]["detail"])


class SitemapIndexRegressionTests(CompareTestBase):
    """第 6 条：sitemapindex 只取前 8 个子 sitemap，第 9 个以后误判消失。"""

    def test_all_children_are_fetched(self) -> None:
        task = self.docs_task()
        xml = {"Content-Type": "application/xml"}
        children = ["https://api-docs.deepseek.com/sm" + str(index) + ".xml"
                    for index in range(9)]
        index_xml = ("<sitemapindex>"
                     + "".join("<sitemap><loc>" + url + "</loc></sitemap>"
                               for url in children)
                     + "</sitemapindex>")
        responses = [html_response(index_xml, headers=xml)]
        responses += [html_response("<urlset><url><loc>https://api-docs.deepseek.com/p"
                                    + str(index) + "/</loc></url></urlset>", headers=xml)
                      for index in range(9)]
        responses += [html_response("<html><body><p>正文足够长足够长足够长足够长足够长"
                                    + str(index) + "。</p></body></html>")
                      for index in range(9)]
        outcome = self.run_task(task, responses)
        self.assertEqual(outcome.total, 9, "9 个子 sitemap 都要抓")
        self.assertTrue(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0, "不能把没抓到的页面判成消失")


class HashStripRegressionTests(unittest.TestCase):
    """第 7 条：连字符写法认不出来，每次重建都误报。"""

    def test_dash_underscore_tilde_are_stripped(self) -> None:
        cases = {
            "https://x/static/js/main.0c15113f.js": "https://x/static/js/main.js",
            "https://x/static/js/main-9ab31f02.js": "https://x/static/js/main.js",
            "https://x/static/js/main_9ab31f02.js": "https://x/static/js/main.js",
            "https://x/static/js/main~9ab31f02.js": "https://x/static/js/main.js",
            "https://x/static/css/styles.9ab31f02.css": "https://x/static/css/styles.css",
        }
        for url, expected in cases.items():
            self.assertEqual(extract.strip_hash_from_url(url), expected)


class SensitiveTextRegressionTests(unittest.TestCase):
    """第 8 条：敏感词只查改动前 20 行，第 25 行的价格升不到 3 级。"""

    def test_price_beyond_first_20_lines_is_detected(self) -> None:
        lines = ["第 " + str(index) + " 行普通内容" for index in range(100)]
        lines[24] = "输出价格 2 元 / 百万 tokens"
        signal = {"kind": "page_text",
                  "page": "https://api-docs.deepseek.com/zh-cn/guides/vision/",
                  "before": "", "after": "\n".join(lines),
                  "sensitive_text": "\n".join(lines),
                  "added_lines": lines[:20], "removed_lines": [],
                  "text_changed_chars": 500}
        # 敏感主题扫的是全量差异文本（sensitive_text），不是只留前 20 行的
        # added_lines：第 25 行的价格必须被看见（判几级归模型）。
        self.assertIn("金额", rules.has_sensitive(rules.changed_blob(signal)))

    # 2026-12-03：D42 语义闸门（major_topic.hit 必须为 true）已下线，
    # 原来这条「第 25 行关键词要能被闸门看到」的用例随之删除。


class AppVersionHistoryTests(CompareTestBase):
    """第 12 条：只记最后报过的版本，回退再回来会重复报同一版本。"""

    TENCENT = '<span class="AppInfo_version__0KNZh">V<!-- -->{v}</span>'
    XIAOMI = '<div style="float: left">版本号</div><div style="float:right;">{v}</div>'
    # 应用宝渠道 2026-12-13 起暂停；测试里临时加回来，保留多商店去重覆盖。
    TENCENT_CHANNEL = {
        "platform": "android", "channel": "tencent",
        "url": config.APP_TENCENT_URL, "method": "GET", "gives_version": True,
        "version_pattern":
            r"AppInfo_version[^>]*>\s*V?(?:<!--\s*-->)?\s*(\d+\.\d+(?:\.\d+)?)",
    }

    def _task(self) -> dict:
        task = config.task("app.versions")
        task["channels"] = (
            self.TENCENT_CHANNEL,
            *(c for c in task["channels"] if c["channel"] == "xiaomi"),
        )
        return task

    def _round(self, tencent: str, xiaomi: str) -> list:
        return [html_response(self.TENCENT.format(v=tencent)),
                html_response(self.XIAOMI.format(v=xiaomi))]

    def test_rollback_then_return_does_not_report_same_version_twice(self) -> None:
        task = self._task()
        self.run_task(task, self._round("2.9.9", "2.9.9"))
        first = self.run_task(task, self._round("2.10.0", "2.10.0"))
        self.assertEqual(len([s for s in first.signals if s.get("kind") == "app_version"]), 1)
        rollback = self.run_task(task, self._round("2.9.9", "2.9.9"))
        self.assertEqual(len([s for s in rollback.signals if s.get("kind") == "app_version"]), 1)
        again = self.run_task(task, self._round("2.10.0", "2.10.0"))
        self.assertEqual([s for s in again.signals if s.get("kind") == "app_version"], [],
                         "2.10.0 已经报过，回退再回来不能再报一次")


class NotifyRegressionTests(unittest.TestCase):
    """第 10 / 13 / 14 条：渠道互相拖累、部分拒收、半套配置。"""

    def setUp(self) -> None:
        self.dir = temp_dir("notify-regressions-")
        # 清理后进先出：先关库再删目录，否则 Windows 上句柄还占着。
        self.addCleanup(cleanup, self.dir)
        self.db = store.open_db(self.dir / "t.sqlite3")
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(notify, "RETRY_DELAYS", (0, 0)))
        self.enterContext(mock.patch.dict(os.environ, CLEAN_ENV, clear=False))

    def _add_event(self, level: int = 2) -> None:
        store.upsert_event(self.db, {
            "id": EVENT_ID, "source": "docs", "kind": "page_text",
            "level": level, "title": "标题", "summary": "摘要",
        })
        store.set_analysis(self.db, EVENT_ID, make_analysis(level=level), level)
        store.mark_published(self.db, EVENT_ID)

    def test_second_round_does_not_resend_succeeded_channel(self) -> None:
        self._add_event(level=2)
        mailer, qq = FakeMailer(), FakeQQ(fail_times=3)
        with self.assertLogs("pipeline.notify", level="ERROR"):
            self.assertFalse(notify.notify_event(self.db, EVENT_ID, mailer=mailer, qq=qq))
        self.assertEqual(len(mailer.calls), 1)
        with self.assertLogs("pipeline.notify", level="ERROR"):
            self.assertFalse(notify.notify_event(self.db, EVENT_ID, mailer=mailer,
                                                 qq=FakeQQ(fail_times=99)))
        self.assertEqual(len(mailer.calls), 1, "邮件已经送达，不能跟着 QQ 每轮重发")
        self.assertEqual(int(store.get_event(self.db, EVENT_ID)["pushed"]), 0)

    def test_partial_refusal_is_not_treated_as_sent(self) -> None:
        def sender(subject: str, text: str, html: str) -> None:
            raise notify.MailPartialRefusal("b@example.test")

        with self.assertLogs("pipeline.notify", level="ERROR"):
            status = notify._deliver("邮件", sender, lambda: sender("s", "t", "h"),
                                     "evt", missing_hint="x")
        self.assertEqual(status, notify.PARTIAL)

    def test_half_mail_config_is_reported_not_silently_skipped(self) -> None:
        env = {"SMTP_HOST": "smtp.example.test", "MAIL_TO": "to@example.test",
               "MAIL_FROM": "from@example.test", "SMTP_USER": "user@example.test",
               "SMTP_PASS": ""}
        with mock.patch.dict(os.environ, {**CLEAN_ENV, **env}, clear=False):
            mailer = notify._default_mailer()
        self.assertTrue(callable(mailer), "半套配置不能当成「没配置」返回 None")
        with self.assertRaises(notify.MailConfigError) as caught:
            mailer("s", "t", "h")
        self.assertIn("SMTP_PASS", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
