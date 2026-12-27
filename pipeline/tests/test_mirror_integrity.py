"""镜像完整性判定与 full 快速通道的回归测试。

覆盖 task-3 的六类行为：
1. 没有主脚本入口 / 大脚本解析空映射必须报 #mirror，不能判完整；
2. 页面 304 时从旧基线收集全部主脚本候选（不只第一个、不误收 CSS），
   全部 304 才允许整体回退运行时清单；
3. 200 只解析出一边映射时按边合并旧基线，并保留说明；
4. 运行时清单骤减时不报移除、保留旧 chunk 与 runtime_maps；
5. 迁移首轮只过滤 chunk 的 file_change add，页面 / 公告的真实变化事实保留；
6. full=True 时 runtime_hash 快速通道失效，同哈希 chunk 也重新抓取；
以及 CSS 展开 / optional 常量候选等配套行为。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from pipeline import compare, config, extract, frontend
from pipeline import fetch as fetchmod
from pipeline.tests.test_compare import (CompareTestBase, FakeConn, banner_payload,
                                         html_response)


CHAT_PAGE = ('<html><body><div id="root"></div>'
             '<script src="https://chat.deepseek.com/static/js/main.{name}.js">'
             '</script></body></html>')


def chat_page(name: str) -> str:
    return CHAT_PAGE.format(name=name)


def js_map(*pairs: tuple[int, str]) -> str:
    body = ",".join(f'{chunk}:"{digest}"' for chunk, digest in pairs)
    return f'i.u=e=>"static/"+e+"."+({{{body}}})[e]+".js";'


def chat_chunk(name: str, digest: str) -> str:
    return f"https://chat.deepseek.com/static/{name}.{digest}.js"


def write_baseline(data_dir: Path, task_id: str, objects: dict) -> None:
    path = data_dir / "baseline" / (task_id + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"task_id": task_id, "meta": {}, "objects": objects},
                               ensure_ascii=False), encoding="utf-8")


def read_entry(data_dir: Path, task_id: str) -> dict:
    path = data_dir / "baseline" / (task_id + ".json")
    return json.loads(path.read_text(encoding="utf-8"))["objects"]


class MirrorIntegrityTestBase(CompareTestBase):
    PLATFORM_URL = "https://platform.deepseek.com/"

    def mirror_results(self, outcome):
        return [r for r in outcome.results if r.key.endswith("#mirror")]

    @staticmethod
    def _changes(outcome, **match) -> list:
        """筛出 file_change 事实；match 里给的字段必须全部相等。"""
        return [s for s in outcome.signals
                if s.get("kind") == "file_change"
                and all(s.get(key) == value for key, value in match.items())]

    @staticmethod
    def _chunk_urls(entry) -> list:
        return [url for url, item in entry.get("assets", {}).items()
                if item.get("role") == "chunk"]


class MirrorEntryTests(MirrorIntegrityTestBase):
    def test_missing_or_broken_main_script_is_incomplete(self) -> None:
        """主脚本入口缺失 / 解析不到清单 / 抓取失败：一律报 #mirror，不能判完整。"""
        task = config.task("chat.page")
        main_url = "https://chat.deepseek.com/static/js/main.11111111.js"
        failure = fetchmod.FetchError(main_url, "HTTP 503")
        cases = {
            # 主脚本候选为空。
            "没有脚本入口": ([html_response('<html><body><div id="root"></div></body></html>')],
                         compare.STATUS_PARSE_FAILED, "未识别到主脚本入口"),
            # 只有 chunk.js 这类普通脚本、没有 main 入口：不能静默 complete。
            "只有普通脚本": ([html_response(
                '<html><body><div id="root"></div>'
                '<script src="https://chat.deepseek.com/static/js/chunk.11111111.js">'
                '</script></body></html>'), FakeConn(body=b"var a=1;")],
                         compare.STATUS_PARSE_FAILED, "未识别到主脚本入口"),
            # 真实大脚本（> 4096 字节）解析不到运行时清单：不能当成小测试桩。
            "大脚本无映射": ([html_response(chat_page("11111111")),
                        FakeConn(body=("var filler=1;" * 600).encode())],
                       compare.STATUS_PARSE_FAILED, "运行时资源清单不可用"),
            # 主脚本抓取失败。
            "主脚本抓取失败": ([html_response(chat_page("11111111")), failure, failure],
                        compare.STATUS_FETCH_FAILED, None),
        }
        for name, (responses, status, detail) in cases.items():
            with self.subTest(case=name):
                self.reset_state()
                outcome = self.run_task(task, responses)
                mirrors = self.mirror_results(outcome)
                self.assertEqual(len(mirrors), 1, mirrors)
                self.assertEqual(mirrors[0].status, status)
                if detail is not None:
                    self.assertIn(detail, mirrors[0].detail)
                self.assertFalse(outcome.complete)

    def test_small_stub_without_maps_stays_complete_and_keeps_schema(self) -> None:
        """小测试桩（<4096 且无映射）允许 complete，但必须落 mirror_schema，避免重复迁移。"""
        task = config.task("chat.page")
        first = self.run_task(task, [html_response(chat_page("11111111")),
                                     FakeConn(body=b"var a=1;")])
        self.assertTrue(first.complete, first.notes)
        self.assertEqual(self.mirror_results(first), [])
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertTrue(entry.get("mirror_schema"))
        second = self.run_task(task, [html_response(chat_page("11111111")),
                                      FakeConn(body=b"var a=1;")])
        self.assertTrue(second.complete, second.notes)
        self.assertEqual(second.signals, [])

    def test_third_party_main_script_is_not_a_mirror_candidate(self) -> None:
        """页面引用第三方命名脚本时不能把它当主脚本候选去抓（P1-8）。"""
        task = config.task("chat.page")
        html = ('<html><body><div id="root"></div>'
                '<script src="https://cdn.example.com/main.99999999.js"></script>'
                '<script src="https://chat.deepseek.com/static/js/main.11111111.js"></script>'
                '</body></html>')
        outcome = self.run_task(task, [html_response(html), FakeConn(body=b"var a=1;")])
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual(self.mirror_results(outcome), [])

    def test_304_without_main_js_urls_collects_all_main_script_assets(self) -> None:
        """304 轮：main_js_urls 缺失时收集 assets 里所有主脚本 key，不误收 CSS。"""
        task = config.task("chat.page")
        entry = {
            "assets": {
                "https://chat.deepseek.com/static/js/main.11111111.js": {"sha": "a" * 64},
                "https://chat.deepseek.com/static/js/app.22222222.js": {"sha": "b" * 64},
                "https://chat.deepseek.com/static/main.33333333.css": {"sha": "c" * 64},
            },
            "runtime_maps": {"js": {"prefix": "static/", "names": {}, "hashes": {"1": "dddd1111"}},
                             "css": None},
            "main_js_url": "https://chat.deepseek.com/static/js/main.11111111.js",
        }
        calls = []

        def fake_fetch(url, **kwargs):
            calls.append((url, kwargs.get("extra_headers")))
            return FakeConn(status=304, headers={"ETag": '"x"'})

        with mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch):
            prefetch = compare._prefetch_main_scripts(task, task["url"], "", entry, full=False)
        self.assertEqual(prefetch.main_urls, [
            "https://chat.deepseek.com/static/js/main.11111111.js",
            "https://chat.deepseek.com/static/js/app.22222222.js",
        ])
        self.assertEqual(len(calls), 2)
        self.assertEqual(prefetch.fallback, "stored")
        self.assertTrue(frontend.runtime_maps_usable(prefetch.maps))


class PartialMapTests(MirrorIntegrityTestBase):
    def _baseline_round(self, task) -> None:
        outcome = self.run_task(task, [
            html_response(chat_page("11111111")),
            FakeConn(body=(js_map((100, "aaaa1111")) + 'h.k={5:"cccc3333"};').encode()),
            FakeConn(body=b"var chunk=1;"),
            FakeConn(body=b".c{color:red}"),
        ])
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual(outcome.signals, [])

    def test_partial_js_only_map_merges_old_css_side_without_removals(self) -> None:
        task = config.task("chat.page")
        self._baseline_round(task)
        # 第二轮主脚本只解析出 JS 映射（没有 .k），旧基线的 CSS 映射要按边补回。
        outcome = self.run_task(task, [
            html_response(chat_page("11111111")),
            FakeConn(body=js_map((100, "aaaa1111")).encode()),
        ])
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertTrue(any("CSS" in note and "沿用上一版" in note for note in outcome.notes),
                        outcome.notes)
        self.assertFalse(self._changes(outcome, action="remove"))
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        chunk_urls = self._chunk_urls(entry)
        self.assertEqual(len(chunk_urls), 2, chunk_urls)
        self.assertTrue(entry["runtime_maps"]["css"]["hashes"])


    def test_partial_js_only_map_merges_old_css_constant_side(self) -> None:
        """只解析出 JS、旧基线是 CSS 常量式分片：常量必须按边补回，不能提前返回丢掉。"""
        task = config.task("chat.page")
        main = 'x.u={100:"aaaa1111"};h.k=e=>"static/"+e+".cccc3333.css";'
        first = self.run_task(task, [
            html_response(chat_page("11111111")), FakeConn(body=main.encode()),
            FakeConn(body=b"var chunk=1;"),
            fetchmod.FetchError("https://chat.deepseek.com/static/100.cccc3333.css",
                                "HTTP 404", status=404),
        ])
        self.assertTrue(first.complete, first.notes)
        # 第二轮主脚本只剩 JS 映射；旧的 .k 常量要沿用，platform 式 CSS 候选不能整类消失。
        second = self.run_task(task, [
            html_response(chat_page("11111111")),
            FakeConn(body=js_map((100, "aaaa1111")).encode()),
            fetchmod.FetchError("https://chat.deepseek.com/static/100.cccc3333.css",
                                "HTTP 404", status=404),
        ])
        self.assertTrue(second.complete, second.notes)
        self.assertTrue(any("CSS" in note and "沿用上一版" in note
                            for note in second.notes), second.notes)
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertEqual(entry["runtime_maps"]["css"].get("constant"), "cccc3333.css")


class RuntimeShrinkTests(MirrorIntegrityTestBase):
    def _four_chunk_baseline(self, task) -> None:
        outcome = self.run_task(task, [
            html_response(chat_page("11111111")),
            FakeConn(body=js_map((100, "aaaa1111"), (200, "bbbb2222"),
                                 (300, "cccc3333"), (400, "dddd4444")).encode()),
            FakeConn(body=b"var a=1;"), FakeConn(body=b"var b=1;"),
            FakeConn(body=b"var c=1;"), FakeConn(body=b"var d=1;"),
        ])
        self.assertTrue(outcome.complete, outcome.notes)

    def test_runtime_shrink_and_mirror_failure_keep_old_chunks(self) -> None:
        """运行时清单骤减 / mirror 不可用（主脚本抓取失败）：都保留旧 chunk，不报移除。"""
        task = config.task("chat.page")
        main_url = "https://chat.deepseek.com/static/js/main.11111111.js"
        failure = fetchmod.FetchError(main_url, "HTTP 502")
        cases = {
            # 清单从 4 降到 1：报 #mirror 说明，但不报移除。
            "清单骤减": ([html_response(chat_page("11111111")),
                      FakeConn(body=js_map((100, "aaaa1111")).encode())], "从 4 降到 1"),
            # 主脚本抓取失败：mirror 不可用，同样保留旧 chunk。
            "mirror 不可用": ([html_response(chat_page("11111111")), failure, failure], None),
        }
        for name, (responses, detail) in cases.items():
            with self.subTest(case=name):
                self.reset_state()
                self._four_chunk_baseline(task)
                outcome = self.run_task(task, responses)
                self.assertFalse(outcome.complete)
                self.assertFalse(self._changes(outcome, action="remove"))
                if detail is not None:
                    self.assertTrue(any(detail in item.detail
                                        for item in self.mirror_results(outcome)))
                entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
                chunk_urls = self._chunk_urls(entry)
                self.assertEqual(len(chunk_urls), 4, chunk_urls)
                self.assertEqual(len(entry["runtime_maps"]["js"]["hashes"]), 4)

    def test_mirror_failure_does_not_inflate_shrink_streak(self) -> None:
        """R4-2/M-2：主脚本抓取失败轮不能累加收缩计数，恢复首轮不能接受收缩清单。"""
        task = config.task("chat.page")
        main_url = "https://chat.deepseek.com/static/js/main.11111111.js"
        failure = fetchmod.FetchError(main_url, "HTTP 502")
        self._four_chunk_baseline(task)
        for _ in range(2):
            failed = self.run_task(task, [html_response(chat_page("11111111")),
                                          failure, failure])
            self.assertFalse(failed.complete)
        recover = self.run_task(task, [
            html_response(chat_page("11111111")),
            FakeConn(body=js_map((100, "aaaa1111")).encode()),
        ])
        self.assertFalse(recover.complete)
        self.assertFalse(self._changes(recover, action="remove"), recover.signals)
        self.assertFalse(any("已接受新清单" in str(item.get("detail") or "")
                             for item in self._changes(recover, action="summary")))
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertEqual(len(self._chunk_urls(entry)), 4)
        self.assertEqual(int(entry.get("runtime_shrink_streak") or 0), 1)

    def test_mirror_prefetch_budget_is_soft_truncated(self) -> None:
        """R5-2/M-5：主脚本预算耗尽只记软截断，不产生硬失败或假收缩解析失败。"""
        task = config.task("chat.page")
        main_url = "https://chat.deepseek.com/static/js/main.11111111.js"
        self._four_chunk_baseline(task)
        outcome = self.run_task(task, [
            html_response(chat_page("11111111")),
            fetchmod.FetchBudgetExceeded(main_url, "本轮预算用尽"),
        ])
        self.assertFalse(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 0, outcome.results)
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 0, outcome.results)
        self.assertGreaterEqual(outcome.count(compare.STATUS_TRUNCATED), 1, outcome.results)
        self.assertTrue(outcome.observations.get("asset_budget_exhausted"))
        self.assertFalse(self._changes(outcome, action="remove"), outcome.signals)
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertEqual(len(self._chunk_urls(entry)), 4)

    def test_partial_mirror_failure_keeps_chunks_and_maps(self) -> None:
        """P2-1/PM-1：多个主脚本候选部分失败时，收缩保护与旧 chunk/映射必须保留。"""
        two = ('<html><body><div id="root"></div>'
               '<script src="https://chat.deepseek.com/static/js/main.11111111.js"></script>'
               '<script src="https://chat.deepseek.com/static/js/runtime.22222222.js"></script>'
               '</body></html>')
        task = config.task("chat.page")
        main_url = "https://chat.deepseek.com/static/js/main.11111111.js"
        first = self.run_task(task, [
            html_response(two),
            FakeConn(body=js_map((100, "aaaa1111"), (200, "bbbb2222"),
                                 (300, "cccc3333"), (400, "dddd4444")).encode()),
            FakeConn(body=b"var r=1;"),
            FakeConn(body=b"var a=1;"), FakeConn(body=b"var b=1;"),
            FakeConn(body=b"var c=1;"), FakeConn(body=b"var d=1;"),
        ])
        self.assertTrue(first.complete, first.notes)
        second = self.run_task(task, [
            html_response(two),
            fetchmod.FetchError(main_url, "HTTP 502", status=502),
            FakeConn(body=js_map((100, "aaaa1111")).encode()),
            FakeConn(body=b"var a=1;"),
        ])
        self.assertFalse(second.complete)
        self.assertFalse(self._changes(second, action="remove"), second.signals)
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertEqual(len(self._chunk_urls(entry)), 4)
        self.assertEqual(len(entry["runtime_maps"]["js"]["hashes"]), 4)

    def test_mirror_failure_preserves_accumulated_shrink_streak(self) -> None:
        """P2-4：已累积的收缩 streak 不能被一次瞬时主脚本失败清零。"""
        task = config.task("chat.page")
        main_url = "https://chat.deepseek.com/static/js/main.11111111.js"
        self._four_chunk_baseline(task)

        def shrink_round():
            return self.run_task(task, [
                html_response(chat_page("11111111")),
                FakeConn(body=js_map((100, "aaaa1111")).encode()),
            ])

        self.run_task(task, [html_response(chat_page("11111111")),
                             FakeConn(body=js_map((100, "aaaa1111")).encode())])
        self.run_task(task, [html_response(chat_page("11111111")),
                             FakeConn(body=js_map((100, "aaaa1111")).encode())])
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertEqual(int(entry.get("runtime_shrink_streak") or 0), 2)
        failed = self.run_task(task, [
            html_response(chat_page("11111111")),
            fetchmod.FetchError(main_url, "HTTP 502", status=502),
        ])
        self.assertFalse(failed.complete)
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertEqual(int(entry.get("runtime_shrink_streak") or 0), 2)
        third = shrink_round()
        summaries = self._changes(third, action="summary")
        self.assertTrue(any("已接受新清单" in str(item.get("detail") or "")
                            for item in summaries), third.signals)
        self.assertEqual(len(self._changes(third, action="remove")), 3, third.signals)

    def test_persistent_shrink_reports_summary_on_third_round(self) -> None:
        """连续收缩到第 3 轮必须报出来并接受新清单，不能永远保留旧清单。"""
        task = config.task("chat.page")
        self._four_chunk_baseline(task)

        def shrink_round():
            return self.run_task(task, [
                html_response(chat_page("11111111")),
                FakeConn(body=js_map((100, "aaaa1111")).encode()),
            ])

        first = shrink_round()
        second = shrink_round()
        third = shrink_round()
        self.assertEqual(self._changes(first, action="summary"), [], first.signals)
        self.assertEqual(self._changes(second, action="summary"), [], second.signals)
        summaries = self._changes(third, action="summary")
        self.assertEqual(len(summaries), 1, third.signals)
        self.assertIn("连续 3 轮", summaries[0]["detail"])
        self.assertIn("已接受新清单", summaries[0]["detail"])
        self.assertEqual(len(self._changes(third, action="remove")), 3, third.signals)
        self.assertTrue(third.complete, third.notes)
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertEqual(len(self._chunk_urls(entry)), 1, "第三轮接受新清单")


class MigrationTests(MirrorIntegrityTestBase):
    MAIN_URL = "https://platform.deepseek.com/static/js/main.11111111.js"

    def test_migration_keeps_page_and_banner_signals_but_filters_chunk_adds(self) -> None:
        """迁移首轮：页面 HTML / 公告真实变化保留，role=chunk 的新增被过滤。"""
        task = config.task("platform.page")
        body = js_map((100, "bbbb2222")).encode()
        old_html = ('<html><head><title>旧标题</title></head><body>'
                    '<div id="root"></div><script src="' + self.MAIN_URL + '"></script>'
                    '</body></html>')
        new_html = ('<html><head><title>新标题（改版）</title></head><body>'
                    '<div id="root"></div><script src="' + self.MAIN_URL + '"></script>'
                    '</body></html>')
        write_baseline(self.data_dir, "platform.page", {
            self.PLATFORM_URL: {
                "html_sha": extract.sha256_hex(old_html.encode()),
                "assets": {self.MAIN_URL: {"sha": extract.sha256_hex(body),
                                           "size": len(body), "role": "entry"}},
            },
            # 公告基线在顶层（不挂在页面对象里），与 _compare_banner 的存法一致。
            "banner_items": ["info|旧公告"],
        })
        outcome = self.run_task(task, [
            html_response(new_html), FakeConn(body=body),
            FakeConn(body=b"var chunk=1;"),
            banner_payload(["旧公告", "新公告：额度调整"]),
        ])
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertIn("banner", [s.get("kind") for s in outcome.signals])
        # 页面 HTML 真的变了：必须报一条页面级事实（前后哈希 / 体积 / 行数）。
        page_facts = self._changes(outcome, asset=self.PLATFORM_URL)
        self.assertEqual(len(page_facts), 1, outcome.signals)
        page_fact = page_facts[0]
        expected = {"action": "change", "path": "page.html",
                    "before_sha": extract.sha256_hex(old_html.encode()),
                    "after_size": len(new_html.encode()), "after_lines": 1}
        for field, want in expected.items():
            with self.subTest(field=field):
                self.assertEqual(page_fact.get(field), want)
        self.assertNotEqual(page_fact.get("after_sha"), page_fact.get("before_sha"))
        # 迁移首轮：运行时清单里的新 chunk 只进基线，不能报成「新增前端资源」。
        chunk_adds = [s for s in self._changes(outcome, action="add")
                      if str(s.get("asset") or "").endswith("/100.bbbb2222.js")]
        self.assertEqual(chunk_adds, [], outcome.signals)
        entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        self.assertTrue(entry.get("mirror_schema"))
        self.assertTrue(entry.get("runtime_maps", {}).get("js"))

    def test_migration_filters_asset_list_summary_not_only_adds(self) -> None:
        """迁移首轮 >10 个新资源时，「资源清单变化：新增 N 个」汇总也不能漏出来。"""
        task = config.task("chat.page")
        page_html = chat_page("11111111")
        pairs = [(1000 + index, f"{index:08x}") for index in range(12)]
        write_baseline(self.data_dir, "chat.page", {
            "https://chat.deepseek.com/": {
                "html_sha": extract.sha256_hex(page_html.encode()),
            },
        })
        responses = [html_response(page_html), FakeConn(body=js_map(*pairs).encode())]
        responses += [FakeConn(body=b"var chunk=1;") for _ in range(12)]
        outcome = self.run_task(task, responses)
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual(self._changes(outcome, action="add"), [], outcome.signals)
        summaries = [signal for signal in self._changes(outcome, action="summary")
                     if str(signal.get("detail") or "").startswith("资源清单变化：")]
        self.assertEqual(summaries, [], outcome.signals)

    def test_migration_backfills_asset_facts_then_reports_next_round(self) -> None:
        """迁移首轮：上一版基线条目还是旧口径，按 D50 只补基线、不报假新增。

        但变化不能消失——本轮仍以 file_change 报出「文件内容变了」（前后哈希 /
        体积 / 行数），基线同时补成新口径（sha / lines / role）；下一轮再变继续报。
        """
        task = config.task("platform.page")
        old_html = ('<html><body><div id="root"></div><script src="'
                    + self.MAIN_URL + '"></script></body></html>')
        write_baseline(self.data_dir, "platform.page", {
            self.PLATFORM_URL: {
                "html_sha": extract.sha256_hex(old_html.encode()),
                "assets": {self.MAIN_URL: {"sha": "a" * 64, "size": 3,
                                           "role": "entry", "visible": ["旧提示"]}},
            },
            "banner_items": ["info|旧公告"],
        })
        first_body = 't("新提示：用量")'.encode()
        first = self.run_task(task, [
            html_response(old_html), FakeConn(body=first_body),
            banner_payload(["旧公告", "新公告二"]),
        ])
        self.assertTrue(first.complete, first.notes)
        facts = [s for s in first.signals if s.get("kind") == "file_change"]
        self.assertEqual(len(facts), 1, first.signals)
        fact = facts[0]
        expected = {"asset": self.MAIN_URL, "action": "change", "before_sha": "a" * 64,
                    "after_sha": extract.sha256_hex(first_body), "before_size": 3,
                    "after_size": len(first_body), "after_lines": 1}
        for field, want in expected.items():
            with self.subTest(field=field):
                self.assertEqual(fact.get(field), want)
        banner = [s for s in first.signals if s.get("kind") == "banner"]
        self.assertEqual(len(banner), 1)
        # 首轮已把基线条目补成新口径：sha / lines / role 都在，旧口径字段不再写。
        page_entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        stored = page_entry["assets"][self.MAIN_URL]
        self.assertEqual(stored.get("sha"), extract.sha256_hex(first_body))
        self.assertEqual(stored.get("lines"), 1)
        self.assertEqual(stored.get("role"), "entry")
        self.assertNotIn("visible", stored)

        # 第二轮：再改一次正文，照样报一条内容变化事实，基线跟着前进。
        second_body = 't("再改一次：额度")'.encode()
        second = self.run_task(task, [
            html_response(old_html), FakeConn(body=second_body),
            banner_payload(["旧公告", "新公告二"]),
        ])
        self.assertTrue(second.complete, second.notes)
        facts = [s for s in second.signals if s.get("kind") == "file_change"]
        self.assertEqual(len(facts), 1, second.signals)
        self.assertEqual(facts[0].get("asset"), self.MAIN_URL)
        self.assertEqual(facts[0].get("action"), "change")
        self.assertEqual(facts[0].get("before_sha"), extract.sha256_hex(first_body))
        self.assertEqual(facts[0].get("after_sha"), extract.sha256_hex(second_body))
        stored = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]["assets"][self.MAIN_URL]
        self.assertEqual(stored.get("sha"), extract.sha256_hex(second_body))

    def test_migration_css_expanded_fonts_images_do_not_report_add(self) -> None:
        """迁移首轮 CSS 展开出的字体 / 图片也是首次进基线，不能报「新增前端资源」。"""
        task = config.task("platform.page")
        css_url = "https://platform.deepseek.com/static/app.11111111.css"
        font_url = "https://platform.deepseek.com/fonts/f.33333333.woff2"
        image_url = "https://platform.deepseek.com/img/bg.44444444.png"
        main_body = b"var a=1;"
        old_html = ('<html><head><title>旧标题</title></head><body><div id="root"></div>'
                    '<script src="' + self.MAIN_URL + '"></script></body></html>')
        new_html = ('<html><head><title>新标题（带样式）</title>'
                    '<link rel="stylesheet" href="' + css_url + '"></head><body>'
                    '<div id="root"></div><script src="' + self.MAIN_URL + '"></script>'
                    '</body></html>')
        write_baseline(self.data_dir, "platform.page", {
            self.PLATFORM_URL: {
                "html_sha": extract.sha256_hex(old_html.encode()),
                "assets": {self.MAIN_URL: {"sha": extract.sha256_hex(main_body),
                                           "size": len(main_body), "role": "entry"}},
            },
        })
        css_body = ('@font-face{src:url("/fonts/f.33333333.woff2")}'
                    '.a{background:url("/img/bg.44444444.png")}')
        outcome = self.run_task(task, [
            html_response(new_html),
            FakeConn(body=main_body),          # 主脚本预抓
            FakeConn(body=css_body.encode()),  # CSS 正文
            FakeConn(body=b"font"), FakeConn(body=b"png"),
            banner_payload([]),
        ])
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertFalse(self._changes(outcome, action="add"), outcome.signals)
        # 页面 HTML 真的变了（标题 + 新增样式表）：必须报一条页面级事实。
        page_facts = self._changes(outcome, asset=self.PLATFORM_URL)
        self.assertEqual(len(page_facts), 1, outcome.signals)
        self.assertEqual(page_facts[0].get("action"), "change")
        self.assertEqual(page_facts[0].get("before_sha"),
                         extract.sha256_hex(old_html.encode()))
        self.assertNotEqual(page_facts[0].get("after_sha"),
                            page_facts[0].get("before_sha"))
        entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        stored = {item["url"] for item in entry.get("entry_assets") or []}
        self.assertIn(font_url, stored)
        self.assertIn(image_url, stored)

    def test_first_round_main_failure_does_not_explode_chunk_adds_next_round(self) -> None:
        """首轮主脚本失败后 entry_assets 已写入，下一轮不能据它误判已迁移。"""
        task = config.task("chat.page")
        main_url = "https://chat.deepseek.com/static/js/main.11111111.js"
        failure = fetchmod.FetchError(main_url, "HTTP 503")
        first = self.run_task(task, [
            html_response(chat_page("11111111")), failure, failure,
        ])
        self.assertFalse(first.complete)
        entry = read_entry(self.data_dir, "chat.page")["https://chat.deepseek.com/"]
        self.assertIsInstance(entry.get("entry_assets"), list)
        self.assertNotIn("mirror_schema", entry)
        # 下一轮主脚本恢复：3 个 chunk 都是新出现的，迁移过滤后不能报 chunk 新增。
        second = self.run_task(task, [
            html_response(chat_page("11111111")),
            FakeConn(body=js_map((100, "aaaa1111"), (200, "bbbb2222"),
                                 (300, "cccc3333")).encode()),
            FakeConn(body=b"var a=1;"), FakeConn(body=b"var b=1;"),
            FakeConn(body=b"var c=1;"),
        ])
        chunk_names = {"100.aaaa1111.js", "200.bbbb2222.js", "300.cccc3333.js"}
        chunk_adds = [s for s in self._changes(second, action="add")
                      if str(s.get("asset") or "").rsplit("/", 1)[-1] in chunk_names]
        self.assertEqual(chunk_adds, [], second.signals)
        self.assertTrue(second.complete, second.notes)


class FullRefetchTests(MirrorIntegrityTestBase):
    def test_full_true_bypasses_runtime_hash_fast_path(self) -> None:
        """full=True 时同 runtime_hash 的 chunk 也必须重新抓取并写证据。"""
        task = config.task("chat.page")
        first = self.run_task(task, [
            html_response(chat_page("11111111")),
            FakeConn(body=js_map((100, "aaaa1111")).encode()),
            FakeConn(body=b"var old=1;"),
        ])
        self.assertTrue(first.complete, first.notes)
        second = self.run_task(task, [
            html_response(chat_page("11111111")),
            FakeConn(body=js_map((100, "aaaa1111")).encode()),
            FakeConn(body=b"var changed_but_same_hash=2;"),
        ], full=True)
        self.assertTrue(second.complete, second.notes)
        content = [s for s in self._changes(second)
                   if str(s.get("asset") or "").endswith("/100.aaaa1111.js")]
        self.assertEqual(len(content), 1, second.signals)
        self.assertEqual(content[0].get("action"), "change")
        self.assertNotEqual(content[0].get("before_sha"), content[0].get("after_sha"))
        self.assertEqual(content[0].get("after_size"),
                         len(b"var changed_but_same_hash=2;"))
        self.assertTrue(any(blob.get("data") == b"var changed_but_same_hash=2;"
                            for blob in second.evidence_blobs))


class CssExpansionTests(MirrorIntegrityTestBase):
    PAGE = ('<html><body><div id="root"></div>'
            '<link rel="stylesheet" href="https://platform.deepseek.com/static/app.11111111.css">'
            '<script src="https://platform.deepseek.com/static/js/main.22222222.js"></script>'
            '</body></html>')
    CSS_BODY = ('@font-face{src:url("/fonts/f.33333333.woff2")}'
                '.a{background:url("/img/bg.44444444.png")}')

    def test_css_fonts_and_images_are_expanded_and_kept_for_304(self) -> None:
        task = config.task("platform.page")
        css_url = "https://platform.deepseek.com/static/app.11111111.css"
        font_url = "https://platform.deepseek.com/fonts/f.33333333.woff2"
        image_url = "https://platform.deepseek.com/img/bg.44444444.png"
        first = self.run_task(task, [
            html_response(self.PAGE), FakeConn(body=b"var a=1;"),
            FakeConn(body=self.CSS_BODY.encode()), FakeConn(body=b"font"),
            FakeConn(body=b"png"), banner_payload([]),
        ])
        self.assertTrue(first.complete, first.notes)
        entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        stored = {item["url"] for item in entry.get("entry_assets") or []}
        self.assertIn(font_url, stored)
        self.assertIn(image_url, stored)
        # 页面 304：entry_assets 里的字体 / 图片仍要逐个用条件请求比对。
        second = self.run_task(task, [
            FakeConn(status=304, headers={"ETag": '"page"'}),
            FakeConn(body=b"var a=1;"),
            FakeConn(status=304, headers={"ETag": '"css"'}),
            FakeConn(status=304, headers={"ETag": '"font"'}),
            FakeConn(status=304, headers={"ETag": '"img"'}),
            banner_payload([]),
        ])
        self.assertTrue(second.complete, second.notes)
        self.assertEqual(second.count(compare.STATUS_FETCH_FAILED), 0)

    def test_page_200_css_304_reuses_expanded_assets_without_refetch(self) -> None:
        """页面 200、CSS 304：上一轮的展开结果已在 entry_assets，不能每轮重抓正文。

        假响应序列故意不给「CSS 正文」那一条：如果代码仍无条件重抓，就会把
        字体 / 图片 / 公告的响应错位消费，测试立刻失败。
        """
        task = config.task("platform.page")
        first = self.run_task(task, [
            html_response(self.PAGE), FakeConn(body=b"var a=1;"),
            FakeConn(body=self.CSS_BODY.encode()), FakeConn(body=b"font"),
            FakeConn(body=b"png"), banner_payload([]),
        ])
        self.assertTrue(first.complete, first.notes)
        second = self.run_task(task, [
            html_response(self.PAGE), FakeConn(body=b"var a=1;"),
            FakeConn(status=304, headers={"ETag": '"css"'}),
            FakeConn(status=304, headers={"ETag": '"font"'}),
            FakeConn(status=304, headers={"ETag": '"img"'}),
            banner_payload([]),
        ])
        self.assertTrue(second.complete, second.notes)
        self.assertEqual(second.count(compare.STATUS_FETCH_FAILED), 0)
        self.assertEqual(second.signals, [])

    def test_page_200_css_reparse_drops_removed_children(self) -> None:
        """页面与 CSS 都成功重解析后，旧字体 / 图片不再被引用就该报移除（P1-3）。"""
        task = config.task("platform.page")
        font_url = "https://platform.deepseek.com/fonts/f.33333333.woff2"
        image_url = "https://platform.deepseek.com/img/bg.44444444.png"
        self.run_task(task, [
            html_response(self.PAGE), FakeConn(body=b"var a=1;"),
            FakeConn(body=self.CSS_BODY.encode()), FakeConn(body=b"font"),
            FakeConn(body=b"png"), banner_payload([]),
        ])
        second = self.run_task(task, [
            html_response(self.PAGE), FakeConn(body=b"var a=1;"),
            FakeConn(body=b".a{color:red}"), banner_payload([]),
        ])
        self.assertTrue(second.complete, second.notes)
        self.assertEqual(second.count(compare.STATUS_FETCH_FAILED), 0)
        removed = {str(item.get("asset") or "") for item in self._changes(second, action="remove")}
        self.assertIn(font_url, removed)
        self.assertIn(image_url, removed)
        entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        stored = {item["url"] for item in entry.get("entry_assets") or []}
        self.assertNotIn(font_url, stored)
        self.assertNotIn(image_url, stored)

    def test_failed_new_css_does_not_absorb_old_entry_assets(self) -> None:
        """R4-4/P2-2：新 CSS 抓取失败时不能吞掉旧资源移除，也不能把旧资源挂到它名下。"""
        task = config.task("platform.page")
        css2 = "https://platform.deepseek.com/static/late.55555555.css"
        font_url = "https://platform.deepseek.com/fonts/f.33333333.woff2"
        image_url = "https://platform.deepseek.com/img/bg.44444444.png"
        first = self.run_task(task, [
            html_response(self.PAGE), FakeConn(body=b"var a=1;"),
            FakeConn(body=self.CSS_BODY.encode()), FakeConn(body=b"font"),
            FakeConn(body=b"png"), banner_payload([]),
        ])
        self.assertTrue(first.complete, first.notes)
        page2 = self.PAGE.replace(
            '<script', '<link rel="stylesheet" href="' + css2 + '"><script')
        second = self.run_task(task, [
            html_response(page2), FakeConn(body=b"var a=1;"),
            FakeConn(body=b".a{color:red}"),
            fetchmod.FetchError(css2, "HTTP 503", status=503),
            banner_payload([]),
        ])
        # 本轮有资源失败：不报移除，旧资源留在基线里；但不能挂到新 CSS 的父子图下。
        self.assertFalse(self._changes(second, action="remove"), second.signals)
        entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        self.assertIn(font_url, entry.get("assets") or {})
        graph = entry.get("css_graph") or {}
        self.assertNotIn(font_url, graph.get(css2, []))
        # 下一轮新 CSS 成功且不再引用字体：字体才按真实删除报出。
        third = self.run_task(task, [
            html_response(page2), FakeConn(body=b"var a=1;"),
            FakeConn(body=b".a{color:red}"), FakeConn(body=b".b{color:blue}"),
            banner_payload([]),
        ])
        removed = {str(item.get("asset") or "")
                   for item in self._changes(third, action="remove")}
        added = {str(item.get("asset") or "")
                 for item in self._changes(third, action="add")}
        self.assertIn(font_url, removed)
        self.assertIn(image_url, removed)
        self.assertNotIn(font_url, added)
        self.assertNotIn(image_url, added)

    def test_replaced_css_failure_keeps_old_children_until_recovery(self) -> None:
        """P2-2/PM-2：CSS 换哈希且新 CSS 失败时，旧字体/图片不能报移除或清出基线。"""
        task = config.task("platform.page")
        css2 = "https://platform.deepseek.com/static/app.22222222.css"
        font_url = "https://platform.deepseek.com/fonts/f.33333333.woff2"
        img_url = "https://platform.deepseek.com/img/bg.44444444.png"
        first = self.run_task(task, [
            html_response(self.PAGE), FakeConn(body=b"var a=1;"),
            FakeConn(body=self.CSS_BODY.encode()), FakeConn(body=b"font"),
            FakeConn(body=b"png"), banner_payload([]),
        ])
        self.assertTrue(first.complete, first.notes)
        page2 = self.PAGE.replace("app.11111111.css", "app.22222222.css")
        second = self.run_task(task, [
            html_response(page2), FakeConn(body=b"var a=1;"),
            fetchmod.FetchError(css2, "HTTP 503", status=503),
            banner_payload([]),
        ])
        self.assertFalse(self._changes(second, action="remove"), second.signals)
        entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        self.assertIn(font_url, entry.get("assets") or {})
        self.assertIn(img_url, entry.get("assets") or {})
        third = self.run_task(task, [
            html_response(page2), FakeConn(body=b"var a=1;"),
            FakeConn(body=self.CSS_BODY.encode()), FakeConn(body=b"font"),
            FakeConn(body=b"png"), banner_payload([]),
        ])
        self.assertFalse(self._changes(third, action="add"), third.signals)
        self.assertFalse(self._changes(third, action="remove"), third.signals)

    def test_optional_css_candidate_404_is_not_failure_and_success_is_compared(self) -> None:
        """optional CSS 常量候选：404 不算失败 / 待补 / 新增；成功后可正常比较内容。"""
        task = config.task("platform.page")
        page = ('<html><body><div id="root"></div>'
                '<script src="https://platform.deepseek.com/static/js/main.11111111.js"></script>'
                '</body></html>')
        main = ('x.u={100:"aaaa1111"};'
                'h.k=e=>"static/"+e+".cccc3333.css";')
        css_url = "https://platform.deepseek.com/static/100.cccc3333.css"
        missing = fetchmod.FetchError(css_url, "HTTP 404", status=404)
        first = self.run_task(task, [
            html_response(page), FakeConn(body=main.encode()),
            FakeConn(body=b"var chunk=1;"), missing,
            banner_payload([]),
        ])
        self.assertTrue(first.complete, first.notes)
        self.assertEqual(first.count(compare.STATUS_FETCH_FAILED), 0)
        entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        self.assertNotIn("pending_assets", entry)
        self.assertNotIn(css_url, entry.get("assets") or {})
        self.assertIn(css_url, entry.get("optional_missing") or [])
        # 模拟 full 轮重新探测：清掉可选缺失缓存后，CSS 候选命中 200 只纳入基线，
        # 不报「新增前端资源」。
        objects = read_entry(self.data_dir, "platform.page")
        objects[self.PLATFORM_URL].pop("optional_missing", None)
        write_baseline(self.data_dir, "platform.page", objects)
        second = self.run_task(task, [
            html_response(page), FakeConn(body=main.encode()),
            FakeConn(body=b".a{color:red}"), banner_payload([]),
        ])
        self.assertTrue(second.complete, second.notes)
        self.assertFalse(self._changes(second, action="add"))
        entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
        self.assertIn(css_url, entry.get("assets") or {})
        self.assertTrue(entry["assets"][css_url].get("optional"))
        # 第三轮内容变化：optional 候选也要正常报内容变化。
        third = self.run_task(task, [
            html_response(page), FakeConn(body=main.encode()),
            FakeConn(body=b".a{color:blue}"), banner_payload([]),
        ])
        content = self._changes(third, asset=css_url)
        self.assertEqual(len(content), 1, third.signals)
        self.assertEqual(content[0].get("action"), "change")
        self.assertNotEqual(content[0].get("before_sha"), content[0].get("after_sha"))
        self.assertEqual(content[0].get("before_size"), len(b".a{color:red}"))
        self.assertEqual(content[0].get("after_size"), len(b".a{color:blue}"))


    def _optional_candidate_round(self, error: BaseException):
        """跑一轮平台首页：CSS 常量候选的抓取以 error 失败，返回 outcome。"""
        task = config.task("platform.page")
        page = ('<html><body><div id="root"></div>'
                '<script src="https://platform.deepseek.com/static/js/main.11111111.js"></script>'
                '</body></html>')
        main = ('x.u={100:"aaaa1111"};'
                'h.k=e=>"static/"+e+".cccc3333.css";')
        return self.run_task(task, [
            html_response(page), FakeConn(body=main.encode()),
            FakeConn(body=b"var chunk=1;"), error,
            banner_payload([]),
        ])

    def test_optional_css_candidate_failure_semantics(self) -> None:
        """只有 404 / 410 算「确认不存在」；瞬时 503、预算耗尽必须记不完整。"""
        css_url = "https://platform.deepseek.com/static/100.cccc3333.css"
        cases = {
            # 瞬时失败不能判「这轮比完了」，也不能把候选记成「确认不存在」。
            "transient_503": (fetchmod.FetchError(css_url, "HTTP 503", status=503), 1, 0),
            "budget_exhausted": (fetchmod.FetchBudgetExceeded(css_url, "本轮预算用尽"), 0, 1),
            # 410 是「确认不存在」：记进 optional_missing，不记失败。
            "410_gone": (fetchmod.FetchError(css_url, "HTTP 410", status=410), 0, 0),
        }
        for name, (error, failed, truncated) in cases.items():
            with self.subTest(case=name):
                self.reset_state()
                outcome = self._optional_candidate_round(error)
                self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), failed)
                self.assertEqual(outcome.count(compare.STATUS_TRUNCATED), truncated)
                entry = read_entry(self.data_dir, "platform.page")[self.PLATFORM_URL]
                if failed or truncated:
                    self.assertFalse(outcome.complete, "瞬时失败不能判「这轮比完了」")
                    self.assertNotIn(css_url, entry.get("optional_missing") or [])
                else:
                    self.assertTrue(outcome.complete, outcome.notes)
                    self.assertIn(css_url, entry.get("optional_missing") or [])
                self.assertNotIn(css_url, entry.get("assets") or {})


if __name__ == "__main__":
    unittest.main()
