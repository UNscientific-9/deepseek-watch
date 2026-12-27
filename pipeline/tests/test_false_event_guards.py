"""假事件防线（R4 / R5 / R6）：把「抓不全 / 我们自己不看」和「真的下线」分开。

- R4 配置里摘掉监控页面：不报 gone_page（我们只是不看了）
- R5 模型目录变少：先留一轮，连续两轮同一份清单才接受（2→1 也可能是残页）
- R6 资源清单骤减：清单大时少 10% 就判解析不完整，不按「删了几百个 chunk」处理
"""
from __future__ import annotations

import json
import shutil
import unittest
from unittest import mock

from pipeline import compare, config, store
from pipeline.tests.support import cleanup, temp_dir
from pipeline.tests.test_compare import (NEWS_PAGE, PAGE_A, PAGE_B, SITEMAP,
                                         CompareTestBase, html_response, xml_response)

CYCLE_AT = "2026-12-11T15:00:00+08:00"
PAGE_A_URL = "https://api-docs.deepseek.com/a/"
PAGE_B_URL = "https://api-docs.deepseek.com/b/"
NEWS_URL = "https://www.deepseek.com/news/"


class ConfigPageRemovalTests(CompareTestBase):
    """R4：从 task.extra_pages 里摘掉一个页面，不能报「页面从 sitemap 消失」。"""

    def test_removing_config_page_does_not_report_gone(self) -> None:
        task = self.docs_task()
        task["extra_pages"] = ("https://www.deepseek.com/news/",)
        self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A),
                             html_response(PAGE_B), html_response(NEWS_PAGE)])
        # 第二轮：配置里摘掉官网新闻页，sitemap 里本来就没有它。消失判定要连续
        # 两轮确认，所以这里跑两轮：第一轮只观察，第二轮才真的从基线删掉。
        self.run_task(self.docs_task(), [xml_response(SITEMAP), html_response(PAGE_A),
                                         html_response(PAGE_B)])
        outcome = self.run_task(self.docs_task(), [xml_response(SITEMAP),
                                                   html_response(PAGE_A), html_response(PAGE_B)])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0)
        self.assertEqual([s for s in outcome.signals if s.get("kind") == "gone_page"], [])
        self.assertTrue(any("配置里摘掉" in note for note in outcome.notes), outcome.notes)

    def test_sitemap_page_still_reports_gone(self) -> None:
        """对照组：真正从 sitemap 里消失的页面照常报 gone_page，别把 R4 修成瞎子。"""
        task = self.docs_task()
        self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A),
                             html_response(PAGE_B)])
        only_a = ("<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>")
        # 第一轮只观察，第二轮同一份清单才认。
        self.run_task(task, [xml_response(only_a), html_response(PAGE_A)])
        outcome = self.run_task(task, [xml_response(only_a), html_response(PAGE_A)])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 1)


class LegacyBaselineConfigPageTests(CompareTestBase):
    """P1（2026-12-11 审查第 8 条）：旧代码写的页面基线没有 config_pages。

    生产基线 meta 只有 first_pass_complete、objects 里带着 news/ 这类配置页面，
    所以「升级前摘掉 extra_pages」这个窗口真实存在：迁移轮分不清「我们摘掉的
    配置页面」和「站点下线」，只观察一轮后第二轮就报假 gone_page。
    """

    def _drop_config_pages_meta(self) -> None:
        """把基线改成旧代码的形状：有页面对象，meta 里没有 config_pages。"""
        path = config.data_paths(self.data_dir).baseline / "docs.pages.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["meta"].pop("config_pages", None)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _legacy_round(self, extra_pages: tuple) -> None:
        task = self.docs_task()
        task["extra_pages"] = extra_pages
        self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A),
                             html_response(PAGE_B), html_response(NEWS_PAGE)])
        self._drop_config_pages_meta()

    def _docs_round(self) -> compare.Outcome:
        return self.run_task(self.docs_task(), [
            xml_response(SITEMAP), html_response(PAGE_A), html_response(PAGE_B)])

    def test_first_extra_page_removal_after_legacy_baseline_is_silent(self) -> None:
        self._legacy_round((NEWS_URL,))
        for _ in range(2):
            outcome = self._docs_round()
            self.assertEqual(outcome.count(compare.STATUS_GONE), 0, outcome.notes)
            self.assertEqual([s for s in outcome.signals if s.get("kind") == "gone_page"], [])
        self.assertNotIn(NEWS_URL, outcome.baseline.objects)

    def test_incomplete_round_does_not_burn_migration_window(self) -> None:
        """清单不完整的那一轮不做消失判定，也不许把迁移窗口用掉。"""
        self._legacy_round((NEWS_URL,))
        truncated = "<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url>"
        broken = self.run_task(self.docs_task(),
                               [xml_response(truncated), html_response(PAGE_A)])
        self.assertNotIn("config_pages", broken.baseline.meta)
        for _ in range(2):
            outcome = self._docs_round()
            self.assertEqual(outcome.count(compare.STATUS_GONE), 0, outcome.notes)

    def test_shrunk_list_keeps_migration_window(self) -> None:
        """清单异常收缩的轮次整份清单都不可信：迁移窗口留给下一轮。

        真收缩的页面被当成「配置摘除」静默吞掉比一条假事件更糟（D0-1）。
        """
        pages = ["https://api-docs.deepseek.com/p" + str(i) + "/" for i in range(12)]
        task = self.docs_task()
        task["extra_pages"] = (NEWS_URL,)
        sitemap = ("<urlset>" + "".join("<url><loc>" + url + "</loc></url>" for url in pages)
                   + "</urlset>")
        self.run_task(task, [xml_response(sitemap)]
                      + [html_response(PAGE_A) for _ in pages]
                      + [html_response(NEWS_PAGE)])
        self._drop_config_pages_meta()
        kept = pages[:6]
        shrunk = ("<urlset>" + "".join("<url><loc>" + url + "</loc></url>" for url in kept)
                  + "</urlset>")
        outcome = self.run_task(self.docs_task(), [xml_response(shrunk)]
                                + [html_response(PAGE_A) for _ in kept])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0, outcome.notes)
        self.assertNotIn("config_pages", outcome.baseline.meta)
        self.assertTrue(any("异常收缩" in note for note in outcome.notes), outcome.notes)

    def test_sitemap_page_still_reported_after_legacy_round(self) -> None:
        """对照组：迁移轮之后，真正从 sitemap 消失的页面照常报 gone_page。"""
        self._legacy_round((NEWS_URL,))
        self._docs_round()
        only_a = ("<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>")
        self.run_task(self.docs_task(), [xml_response(only_a), html_response(PAGE_A)])
        outcome = self.run_task(self.docs_task(),
                                [xml_response(only_a), html_response(PAGE_A)])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 1, outcome.notes)
        gone = [s["page"] for s in outcome.signals if s.get("kind") == "gone_page"]
        self.assertEqual(len(gone), 1)
        self.assertTrue(gone[0].endswith("/zh-cn/b/"), gone)


class TruncatedSitemapTests(CompareTestBase):
    """R3：截断的 sitemap 不能拿来判「页面消失」。"""

    def test_truncated_sitemap_does_not_report_gone(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A),
                             html_response(PAGE_B)])
        # 第二轮清单只剩 A，而且没有结尾标签（典型：连接被掐、发布方写了一半）。
        truncated = "<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url>"
        outcome = self.run_task(task, [xml_response(truncated), html_response(PAGE_A)])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0)
        self.assertTrue(any("截断" in note for note in outcome.notes), outcome.notes)
        self.assertFalse(outcome.complete)

    def test_complete_sitemap_is_not_flagged(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A),
                             html_response(PAGE_B)])
        outcome = self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A),
                                       html_response(PAGE_B)])
        self.assertFalse(any("截断" in note for note in outcome.notes), outcome.notes)


class CatalogShrinkTests(unittest.TestCase):
    """R5：2→1 这种「刚好一半」也要先留一轮再确认。"""

    def setUp(self) -> None:
        self.dir = temp_dir("pipeline-catalog-shrink-")
        self.task = config.task("fingerprint.catalog")
        self.env = mock.patch.dict("os.environ", {
            config.API_KEY_ENV: "fake-key",
            config.FINGERPRINT_SWITCH_ENV: "1",
        })
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        cleanup(self.dir)

    def _baseline(self, models=None) -> compare.Baseline:
        baseline = compare.Baseline("fingerprint.catalog", self.dir)
        baseline.put("models", list(models or ["deepseek-flash", "deepseek-v4-pro"]))
        baseline.save()
        return baseline

    def _reload(self) -> compare.Baseline:
        reloaded = compare.Baseline("fingerprint.catalog", self.dir)
        reloaded.load()
        return reloaded

    def _run(self, baseline, models) -> compare.Outcome:
        outcome = compare.Outcome(task_id="fingerprint.catalog", source="fingerprint",
                                  cycle_at=CYCLE_AT)
        with mock.patch.object(compare.api, "request",
                               return_value={"data": [{"id": m} for m in models]}):
            compare._compare_catalog(self.task, baseline, outcome)
        return outcome

    def test_shrink_is_held_for_one_round(self) -> None:
        baseline = self._baseline()
        outcome = self._run(baseline, ["deepseek-flash"])
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertEqual(baseline.get("models"), ["deepseek-flash", "deepseek-v4-pro"],
                         "残页轮不许前进基线")

    def test_same_shrink_twice_is_accepted(self) -> None:
        baseline = self._baseline()
        self._run(baseline, ["deepseek-flash"])
        baseline.save()
        reloaded = self._reload()
        outcome = self._run(reloaded, ["deepseek-flash"])
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 1)
        self.assertIn("deepseek-v4-pro", outcome.signals[0]["detail"])
        self.assertNotIn("catalog_shrink_pending", reloaded.meta)

    def test_recovery_clears_pending(self) -> None:
        baseline = self._baseline()
        self._run(baseline, ["deepseek-flash"])
        baseline.save()
        reloaded = self._reload()
        outcome = self._run(reloaded, ["deepseek-flash", "deepseek-v4-pro"])
        self.assertEqual(outcome.count(compare.STATUS_UNCHANGED), 1)
        self.assertNotIn("catalog_shrink_pending", reloaded.meta)

    def test_big_shrink_4_to_1_is_accepted_on_second_round(self) -> None:
        """P1（2026-12-11 审查第 7 条）：4→1 这类大幅缩水第二轮必须能确认。

        残页保护对「不到一半」永远返回 True，原来的 or 短路让 confirmed 完全失效：
        连续两轮同一份清单也永远观察，基线永不前进、真实下线永远不出事件。
        """
        four = ["deepseek-chat", "deepseek-flash", "deepseek-v4", "deepseek-v4-pro"]
        baseline = self._baseline(four)
        held = self._run(baseline, ["deepseek-chat"])
        self.assertEqual(held.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertEqual(baseline.get("models"), four, "观察轮不许前进基线")
        baseline.save()
        reloaded = self._reload()
        accepted = self._run(reloaded, ["deepseek-chat"])
        self.assertEqual(accepted.count(compare.STATUS_CHANGED), 1, accepted.notes)
        self.assertEqual(reloaded.get("models"), ["deepseek-chat"])
        self.assertNotIn("catalog_shrink_pending", reloaded.meta)
        self.assertIn("deepseek-v4-pro", accepted.signals[0]["detail"])

    def test_zero_intersection_shrink_is_accepted_on_second_round(self) -> None:
        """零交集也是残页判据，同样只观察一轮；第二轮接受新清单。"""
        baseline = self._baseline(["deepseek-chat", "deepseek-v4"])
        self._run(baseline, ["deepseek-v5"])
        baseline.save()
        reloaded = self._reload()
        outcome = self._run(reloaded, ["deepseek-v5"])
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 1, outcome.notes)
        self.assertEqual(reloaded.get("models"), ["deepseek-v5"])

    def test_different_shrink_each_round_is_still_held(self) -> None:
        """对照组：两轮清单不一样就不是「连续两轮同一份」，继续观察。"""
        four = ["deepseek-chat", "deepseek-flash", "deepseek-v4", "deepseek-v4-pro"]
        baseline = self._baseline(four)
        self._run(baseline, ["deepseek-chat"])
        baseline.save()
        reloaded = self._reload()
        outcome = self._run(reloaded, ["deepseek-flash"])
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1, outcome.notes)
        self.assertEqual(reloaded.get("models"), four)


def _result(key: str, status: str, *signals: dict):
    """假 handler 往 outcome 里塞一条结果。"""
    return compare.ObjectResult(key=key, status=status, signals=list(signals))


class FirstRunLayerTests(unittest.TestCase):
    """R11：首轮保护在 compare_task 统一层，新 handler 不用自己实现。"""

    def test_first_run_suppresses_changed_new_gone(self) -> None:
        data_dir = temp_dir("pipeline-first-run-")
        self.addCleanup(cleanup, data_dir)

        def handler(task, baseline, outcome, **_kw):
            outcome.results.append(
                _result("a", compare.STATUS_CHANGED, {"kind": "file_change",
                                                      "action": "change"}))
            outcome.results.append(
                _result("b", compare.STATUS_NEW, {"kind": "new_page"}))
            outcome.results.append(
                _result("c", compare.STATUS_GONE, {"kind": "gone_page"}))
            baseline.put("a", {"v": 1})

        task = {"id": "test.first_run", "compare": "fake_first_run",
                "allowed_hosts": ("example.com",)}
        with mock.patch.dict(compare._HANDLERS, {"fake_first_run": handler}):
            outcome = compare.compare_task(None, task, data_dir=data_dir, write=False)
        self.assertEqual(outcome.signals, [])
        self.assertEqual({result.status for result in outcome.results},
                         {compare.STATUS_UNCHANGED})
        self.assertTrue(any("首次运行" in note for note in outcome.notes), outcome.notes)

    def test_second_run_is_not_suppressed(self) -> None:
        """对照组：基线有了以后，变化照常报，别把统一层修成瞎子。"""
        data_dir = temp_dir("pipeline-second-run-")
        self.addCleanup(cleanup, data_dir)

        def handler(task, baseline, outcome, **_kw):
            outcome.results.append(
                _result("a", compare.STATUS_CHANGED, {"kind": "file_change",
                                                      "action": "change"}))
            baseline.put("a", {"v": 2})

        task = {"id": "test.second_run", "compare": "fake_second_run",
                "allowed_hosts": ("example.com",)}
        with mock.patch.dict(compare._HANDLERS, {"fake_second_run": handler}):
            first = compare.compare_task(None, task, data_dir=data_dir, write=False)
            first.baseline.save()   # write=False 不落盘，这里手动存一次
            outcome = compare.compare_task(None, task, data_dir=data_dir, write=False)
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 1)
        self.assertEqual(len(outcome.signals), 1)


class _StubMirror:
    """_collect_asset_plan 只读这几个字段，测试里给个空壳就够。"""

    main_urls: list = []
    errors: list = []
    maps: dict = {}
    sizes: list = []
    error_by_url: dict = {}


class EntryBackfillTests(unittest.TestCase):
    """R7：页面 200 但解析不出入口资源（截断 / 空壳 / 反爬）时沿用上一版。"""

    MAIN = "https://chat.deepseek.com/static/js/main.11111111.js"

    def _plan(self, html: str):
        task = config.task("chat.page")
        entry = {"entry_assets": [{"url": self.MAIN, "kind": "script",
                                   "role": "entry"}], "assets": {}}
        outcome = compare.Outcome(task_id="chat.page", source="chat",
                                  cycle_at=CYCLE_AT)
        result = compare._collect_asset_plan(
            task, entry, outcome, page_url="https://chat.deepseek.com/",
            html=html, served_304=False, mirror=_StubMirror(), mirror_used=False,
            main_js_url=self.MAIN, previous_chunks={})
        return result, outcome

    def test_entry_assets_are_backfilled_from_baseline(self) -> None:
        (static_assets, _assets, _known, _now, truncated, _shrunk), outcome = (
            self._plan("<html><body><div id=root></div></body></html>"))
        self.assertIn(self.MAIN, {str(item["url"]) for item in static_assets})
        self.assertTrue(any("沿用上一版" in note for note in outcome.notes), outcome.notes)
        self.assertTrue(truncated)

    def test_normal_html_is_not_backfilled(self) -> None:
        html = ('<html><body><div id=root></div><script src="'
                + self.MAIN + '"></script></body></html>')
        (_static, _assets, _known, _now, truncated, _shrunk), outcome = self._plan(html)
        self.assertFalse(any("沿用上一版" in note for note in outcome.notes), outcome.notes)
        self.assertFalse(truncated)


class ChunkShrinkLimitTests(unittest.TestCase):
    """R6：清单大时少 10% 就判异常；清单小仍按一半。"""

    def test_shrink_limit_thresholds(self) -> None:
        cases = {
            "小清单按一半": (4, 0.5),
            "大清单少 10%": (200, 0.9),
            "边界上": (compare._ASSET_SHRINK_BIG_LIST, 0.9),
            "边界下": (compare._ASSET_SHRINK_BIG_LIST - 1, 0.5),
        }
        for name, (size, expected) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(compare._chunk_shrink_limit(size), expected)


class RebuildBaselineProgressTests(CompareTestBase):
    """P0（2026-12-11 审查）：重建基线必须同时清掉进度书签。

    预算截断的一轮会把 cursor / pass_seen 写进 sqlite。按基线铁律重建基线时
    只删了基线文件，进度还留着：重建轮从旧游标续跑，只给后半段页面建基线，
    而 pass_seen 是旧的累计集合、已经覆盖前半段，first_pass_complete 立刻为
    True，第二轮把前半段整批报成 new_page——正是铁律要消灭的假事件。
    """

    def _rebuild_baseline(self) -> None:
        shutil.rmtree(config.data_paths(self.data_dir).baseline, ignore_errors=True)

    def test_rebuild_after_truncated_round_reports_no_new_page(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A), html_response(PAGE_B)])
        # 上一轮被预算截断：只比完第一页，留下游标与累计集合（存的是页面 URL）。
        store.state_set(self.conn, "cursor:docs.pages", "1")
        store.state_set(self.conn, "pass_seen:docs.pages", json.dumps([PAGE_A_URL, PAGE_B_URL]))
        self._rebuild_baseline()
        rebuild = self.run_task(task, [xml_response(SITEMAP),
                                       html_response(PAGE_A), html_response(PAGE_B)])
        self.assertEqual(rebuild.signals, [], rebuild.notes)
        self.assertTrue(rebuild.baseline.meta.get("first_pass_complete"))
        outcome = self.run_task(task, [xml_response(SITEMAP),
                                       html_response(PAGE_A), html_response(PAGE_B)])
        self.assertEqual(outcome.count(compare.STATUS_NEW), 0)
        self.assertEqual(
            [s for s in outcome.signals if s.get("kind") == "new_page"], [])

    def test_rebuild_starts_from_zero_and_covers_all_pages(self) -> None:
        """重建轮本身要真的从第 0 页开始比，不能从旧游标接着跑。"""
        task = self.docs_task()
        self.run_task(task, [xml_response(SITEMAP), html_response(PAGE_A), html_response(PAGE_B)])
        store.state_set(self.conn, "cursor:docs.pages", "1")
        self._rebuild_baseline()
        outcome = self.run_task(task, [xml_response(SITEMAP),
                                       html_response(PAGE_A), html_response(PAGE_B)])
        self.assertEqual(outcome.covered, 2, outcome.notes)


if __name__ == "__main__":
    unittest.main()
