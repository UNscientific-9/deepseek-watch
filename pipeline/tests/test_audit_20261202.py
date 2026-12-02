"""2026-12-02 独立审核 15 条问题的回归用例。

每条对应一个真实触发路径：修复前必须红，修复后必须绿。
按审核清单编号组织，便于以后对照（第 9 / 15 条在各自模块的测试里覆盖）。
"""

from __future__ import annotations

import json
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

from pipeline import (api, compare, config, extract, fetch as fetchmod, judge,
                      notify, rules, store, validate)
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response
from pipeline.tests.test_notify import (CLEAN_ENV, EVENT_ID, FakeMailer, FakeQQ,
                                        make_analysis)

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"


class RebuildVerifyRegressionTests(CompareTestBase):
    """第 1 条：图片跳过 / 超过上限 / 一个都没核成，仍写「已确认内容一致」。"""

    SITEMAP = '<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>'
    BASE = "https://api-docs.deepseek.com/zh-cn/assets/img/logo."

    def _page(self, refs: list[str]) -> str:
        tags = "".join('<img src="' + ref + '">' for ref in refs)
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                + tags + '</body></html>')

    def _xml(self):
        return html_response(self.SITEMAP, headers={"Content-Type": "application/xml"})

    def test_image_only_rebuild_is_not_claimed_verified(self) -> None:
        task = self.docs_task()
        self.run_task(task, [self._xml(),
                             html_response(self._page([self.BASE + "0c15113f.png"]))])
        first = self.run_task(task, [self._xml(),
                                     html_response(self._page([self.BASE + "9ab31f02.png"])),
                                     FakeConn(body=b"PNG-SAME")])
        html_first = [s for s in first.signals if s.get("kind") == "page_html"][0]
        self.assertFalse(html_first["content_verified"],
                         "第一次见图片没有上一版可比，不能写「已确认内容一致」")
        self.assertEqual(rules.signal_level(html_first)[0], 1)

        second = self.run_task(task, [self._xml(),
                                      html_response(self._page([self.BASE + "77aa88bb.png"])),
                                      FakeConn(body=b"PNG-SAME")])
        html_second = [s for s in second.signals if s.get("kind") == "page_html"][0]
        self.assertTrue(html_second["content_verified"], "图片字节一致可以判纯重建")
        self.assertEqual(rules.signal_level(html_second)[0], 0)

    def test_more_than_verify_limit_is_not_claimed_verified(self) -> None:
        task = self.docs_task()
        base = "https://api-docs.deepseek.com/zh-cn/assets/js/chunk"
        old_refs = [base + str(index) + ".0c15113f.js" for index in range(9)]
        new_refs = [base + str(index) + ".9ab31f02.js" for index in range(9)]
        page = ("<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>"
                + "".join('<script src="' + ref + '"></script>' for ref in old_refs)
                + "</body></html>")
        self.run_task(task, [self._xml(), html_response(page)])
        responses = [self._xml(), html_response(
            page.replace("0c15113f", "9ab31f02"))]
        responses.extend(FakeConn(body=b'var a="same";') for _ in range(8))
        outcome = self.run_task(task, responses)
        html_signal = [s for s in outcome.signals if s.get("kind") == "page_html"][0]
        self.assertFalse(html_signal["content_verified"],
                         "9 个文件只核了前 8 个，不能声称全部一致")
        self.assertEqual(rules.signal_level(html_signal)[0], 1)


class JudgeMergeRegressionTests(unittest.TestCase):
    """第 2 条：多片省流合并后超过 20 条，校验永远不过，事件永久卡在待判读。"""

    @staticmethod
    def _answer(points: list[str]) -> dict:
        return {
            "level": 2,
            "summary_points": points,
            "analysis": {"sections": [{"title": "主题", "text": "正文"}]},
            "impact": "影响",
            "advice": "建议",
            "evidence": [{"claim": "结论", "quote": "原文", "locator": "signal:0"}],
            "no_change_check": {"answer": "本轮有变化", "basis": ["signal:0"]},
            "major_topic": {"hit": False, "kind": "none", "why": "不涉及"},
        }

    def test_merged_summary_points_fit_validate_limit(self) -> None:
        first = self._answer(["第一片要点第 %02d 条" % index for index in range(20)])
        second = self._answer(["第二片要点第 %02d 条" % index for index in range(20)])
        merged = judge.merge_answers([first, second])
        self.assertLessEqual(len(merged["summary_points"]), validate.SUMMARY_MAX_COUNT)
        reasons = validate.validate(merged, package={"signals": []}, rule_level=2)
        self.assertFalse([item for item in reasons if "省流条数" in item])


class PendingAssetRegressionTests(CompareTestBase):
    """第 3 条：新资源首次下载失败，页面 304 后永远不再重试。"""

    PAGE = ('<html><body><script src="https://chat.deepseek.com/a.11111111.js">'
            '</script>{extra}</body></html>')

    def test_new_asset_failure_is_retried_after_304(self) -> None:
        task = config.task("chat.page")
        self.run_task(task, [html_response(self.PAGE.format(extra="")),
                             FakeConn(body=b"var a=1;")])
        failed = self.run_task(task, [
            html_response(self.PAGE.format(
                extra='<script src="https://chat.deepseek.com/b.22222222.js"></script>')),
            FakeConn(body=b"var a=1;"),
            fetchmod.FetchError("https://chat.deepseek.com/b.22222222.js", "timeout"),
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

    def _round(self, results: list) -> list:
        return list(results)

    def test_probe_failure_does_not_drop_other_model_fingerprint(self) -> None:
        task = self._task()
        with mock.patch.object(api, "api_key", return_value="test-key"), \
             mock.patch.object(api, "request", side_effect=self._round([
                 {"system_fingerprint": "FP_CHAT_1"},
                 {"system_fingerprint": "FP_R1"},
             ])):
            self.run_task(task, [])
        with mock.patch.object(api, "api_key", return_value="test-key"), \
             mock.patch.object(api, "request", side_effect=self._round([
                 api.ApiError("/chat/completions", "boom", 500),
                 {"system_fingerprint": "FP_R1"},
             ])):
            self.run_task(task, [])
        with mock.patch.object(api, "api_key", return_value="test-key"), \
             mock.patch.object(api, "request", side_effect=self._round([
                 {"system_fingerprint": "FP_CHAT_2"},
                 {"system_fingerprint": "FP_R1"},
             ])):
            outcome = self.run_task(task, [])
        changes = [s for s in outcome.signals if s.get("kind") == "fingerprint_change"]
        self.assertEqual(len(changes), 1, "聊天模型换了指纹必须报出来")
        self.assertIn("deepseek-chat", changes[0]["detail"])


class SitemapIndexRegressionTests(CompareTestBase):
    """第 6 条：sitemapindex 只取前 8 个子 sitemap，第 9 个以后误判消失。"""

    def test_all_children_are_fetched(self) -> None:
        task = self.docs_task()
        children = ["https://api-docs.deepseek.com/sm" + str(index) + ".xml"
                    for index in range(9)]
        index_xml = ("<sitemapindex>"
                     + "".join("<sitemap><loc>" + url + "</loc></sitemap>"
                               for url in children)
                     + "</sitemapindex>")
        responses = [html_response(index_xml, headers={"Content-Type": "application/xml"})]
        for index in range(9):
            responses.append(html_response(
                "<urlset><url><loc>https://api-docs.deepseek.com/p" + str(index)
                + "/</loc></url></urlset>",
                headers={"Content-Type": "application/xml"}))
        for index in range(9):
            responses.append(html_response(
                "<html><body><p>正文足够长足够长足够长足够长足够长" + str(index)
                + "。</p></body></html>"))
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

    def test_price_beyond_first_20_lines_is_important(self) -> None:
        lines = ["第 " + str(index) + " 行普通内容" for index in range(100)]
        lines[24] = "输出价格 2 元 / 百万 tokens"
        signal = {
            "kind": "page_text",
            "page": "https://api-docs.deepseek.com/zh-cn/guides/vision/",
            "before": "",
            "after": "\n".join(lines),
            "sensitive_text": "\n".join(lines),
            "added_lines": lines[:20],
            "removed_lines": [],
            "text_changed_chars": 500,
        }
        level, why = rules.signal_level(signal)
        self.assertEqual(level, 3, "第 25 行的价格必须能升到 3 级：" + why)

    def test_major_topic_gate_sees_full_diff(self) -> None:
        lines = ["第 " + str(index) + " 行普通内容" for index in range(40)]
        lines[24] = "新模型发布：DeepSeek V9"
        package = {"signals": [{"kind": "page_text", "page": "https://x/",
                                "sensitive_text": "\n".join(lines),
                                "added_lines": lines[:20]}]}
        answer = {
            "level": 2,
            "summary_points": ["普通内容调整"],
            "analysis": {"sections": [{"title": "主题", "text": "正文"}]},
            "impact": "影响",
            "advice": "建议",
            "evidence": [{"claim": "结论", "quote": "原文", "locator": "signal:0"}],
            "no_change_check": {"answer": "本轮有变化", "basis": ["signal:0"]},
            "major_topic": {"hit": False, "kind": "none", "why": "不涉及"},
        }
        reasons = validate.validate(answer, package=package, rule_level=2)
        self.assertTrue(any("重大主题" in reason for reason in reasons),
                        "第 25 行的重大主题必须让 D42 闸门生效")


class AssetRemoveLevelTests(unittest.TestCase):
    """第 11 条：资源下线说明文字含「下线」，命中敏感词被判 3 级。"""

    def test_asset_removed_is_minor(self) -> None:
        signal = {"kind": "asset_url", "asset": "https://x/static/js/main.old.js",
                  "action": "remove", "detail": "下线前端资源"}
        level, why = rules.signal_level(signal)
        self.assertEqual(level, 1, "资源下线按轻微级处理：" + why)


class AppVersionHistoryTests(CompareTestBase):
    """第 12 条：只记最后报过的版本，回退再回来会重复报同一版本。"""

    TENCENT = '<span class="AppInfo_version__0KNZh">V<!-- -->{v}</span>'
    XIAOMI = '<div style="float: left">版本号</div><div style="float:right;">{v}</div>'

    def _task(self) -> dict:
        task = config.task("app.versions")
        task["channels"] = tuple(c for c in task["channels"]
                                 if c["channel"] in ("tencent", "xiaomi"))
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
        self.dir = TMP_ROOT / ("notify-regressions-" + self._testMethodName)
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "t.sqlite3")
        self.enterContext(mock.patch.object(notify, "RETRY_DELAYS", (0, 0)))
        self.enterContext(mock.patch.dict(os.environ, CLEAN_ENV, clear=False))

    def tearDown(self) -> None:
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def _add_event(self, level: int = 2) -> None:
        store.upsert_event(self.db, {
            "id": EVENT_ID, "source": "docs", "kind": "page_text",
            "level": level, "title": "标题", "summary": "摘要",
        })
        store.set_analysis(self.db, EVENT_ID, make_analysis(level=level), level)
        store.mark_published(self.db, EVENT_ID)

    def _pushed(self) -> int:
        return int(store.get_event(self.db, EVENT_ID)["pushed"])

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
        self.assertEqual(self._pushed(), 0)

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
