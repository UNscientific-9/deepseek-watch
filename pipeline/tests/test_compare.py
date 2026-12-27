"""compare.py 的测试：只看一件事——「没有变化」到底是不是被证明出来的。

D0 的两条最高原则都落在这里，所以这些用例比功能覆盖更重要：
  - 任何一项失败 / 跳过 / 截断，本轮就不许说「没变化」（D24）；
  - 抓不到不许伪装成「没变化」（D15）；
  - 半截比完要能从下一轮接着比（D25）；
  - 纯重建只有「正文一致 + 只差带哈希的文件名」才算 0 级（D29）。
"""

from __future__ import annotations

import json
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

from pipeline import (api, compare, config, contract, extract, fetch as fetchmod,
                       normalize, rules, store)


class FakeConn:
    """够 http.client.HTTPResponse 用的假响应。"""

    def __init__(self, status=200, body=b"", headers=None, reason="OK", url=""):
        self.status = status
        self.body = body
        self._pos = 0
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.reason = reason
        self.url = url

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    def getheader(self, name):
        return self.headers.get(name.lower())

    def getheaders(self):
        return list(self.headers.items())

    def read(self, amt=None):
        if self._pos >= len(self.body):
            return b""
        size = len(self.body) if not amt else amt
        out = self.body[self._pos:self._pos + size]
        self._pos += len(out)
        return out

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def validators(self) -> dict:
        return {k: v for k, v in self.headers.items()
                if k in ("etag", "last-modified", "content-length")}


def html_response(body: str, status: int = 200, headers: dict | None = None) -> FakeConn:
    raw = body.encode()
    merged = {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(raw))}
    merged.update(headers or {})
    return FakeConn(status=status, body=raw, headers=merged)


def xml_response(body: str, status: int = 200, headers: dict | None = None) -> FakeConn:
    """sitemap 是 XML：Content-Type 不能沿用 html_response 的 HTML 默认值。"""
    merged = {"Content-Type": "application/xml"}
    merged.update(headers or {})
    return html_response(body, status=status, headers=merged)


def json_response(payload):
    """fetch_json 直接返回解析后的对象，所以这里给的是数据本身。"""
    return payload


def banner_payload(texts: list) -> dict:
    """平台公告接口的最小响应：每个元素一条 info 公告。"""
    items = [{"show": True, "type": "info", "content": {"zh_CN": text}} for text in texts]
    return {"data": {"biz_data": {"settings": {"banner": {"value": {"items": items}}}}}}


def evidence_files(outcome) -> dict:
    """outcome 里的证据文件 → 字节（按路径索引）。"""
    return {blob["path"]: blob["data"] for blob in outcome.evidence_blobs}


SITEMAP = ("<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url>"
           "<url><loc>https://api-docs.deepseek.com/b/</loc></url></urlset>")

PAGE_A = "<html><body><p>旧的正文内容，足够长足够长足够长足够长足够长。</p></body></html>"
PAGE_B = "<html><body><p>另一个页面，也足够长足够长足够长足够长足够长。</p></body></html>"
# 配置里手工加的监控页面（官网 /news/ 这类）：正文足够长，避免被判成空页。
NEWS_PAGE = ("<html><head><title>新闻</title></head><body><p>"
             "公告列表，正文足够长足够长足够长足够长足够长。</p></body></html>")


# chat / platform 空壳页面：多个用例组共用同一份页面外壳。
CHAT_PAGE = ('<html><body><div id="root"></div>'
             '<script src="https://chat.deepseek.com/static/js/main.{name}.js">'
             '</script></body></html>')
PLATFORM_PAGE = ('<html><body><div id="root"></div>'
                 '<script src="https://platform.deepseek.com/static/js/app.11111111.js">'
                 '</script></body></html>')


class CompareTestBase(unittest.TestCase):
    def setUp(self) -> None:
        # 用仓库内 .tmp 下的固定目录：系统临时目录在沙箱里删不掉，会刷一屏权限噪音。
        self.data_dir = Path.cwd() / ".tmp" / "pipeline-compare-tests" / self._testMethodName
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.conn = store.open_db(self.data_dir / "t.sqlite3")
        self.last_fetch_calls: list[dict] = []
        fetchmod.clear_round_deadline()

    def tearDown(self) -> None:
        fetchmod.clear_round_deadline()
        self.conn.close()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def reset_state(self) -> None:
        """同一用例内跑多组独立场景时重置基线 / sqlite（表驱动用例用）。"""
        self.tearDown()
        self.setUp()

    def docs_task(self) -> dict:
        """docs.pages 去掉「官网首页」这个额外页面，让用例只关心 sitemap 里的页面。"""
        task = config.task("docs.pages")
        task["extra_pages"] = ()
        return task

    def single_page_task(self) -> dict:
        """单 URL 页面任务替身：验证「切到 page handler 时的旧基线迁移」。

        2026-12-11 起价格页不再单独建 fingerprint.versions 任务（R18），但迁移
        守卫本身必须一直有效，所以用这个只依赖任务结构的替身，不再绑生产任务。
        """
        return {"id": "test.single_page", "label": "单页替身", "interval_seconds": 1800,
                "compare": "page", "allowed_hosts": ("api-docs.deepseek.com",),
                "url": config.PRICING_PAGE_URL}

    def stale_contract_baseline(self, task: dict) -> None:
        """造一份「口径已过期」的基线：哈希对不上当前任务，结构本身没问题。"""
        baseline = compare.Baseline(task["id"], self.data_dir)
        baseline.put(task["url"], {"html_sha": "x"})
        baseline.meta["compare_mode"] = "page"
        baseline.meta[contract.META_KEY] = "0" * 64
        baseline.meta[contract.SNAPSHOT_KEY] = contract.snapshot(task)
        baseline.save()

    @staticmethod
    def of_kind(outcome, kind: str) -> list:
        """outcome 里指定 kind 的信号：断言里几乎每条用例都要按 kind 取。"""
        return [signal for signal in outcome.signals if signal.get("kind") == kind]

    def facts(self, outcome, action: str | None = None) -> list:
        return [signal for signal in self.of_kind(outcome, "file_change")
                if action is None or signal.get("action") == action]

    def saved_baseline(self, task_id: str = "docs.pages") -> dict:
        return json.loads(
            (self.data_dir / "baseline" / (task_id + ".json")).read_text(encoding="utf-8"))

    @staticmethod
    def docs_round(page_a: str = PAGE_A, page_b: str = PAGE_B) -> list:
        """docs.pages 一轮的标准假响应：sitemap + 两个页面。"""
        return [xml_response(SITEMAP), html_response(page_a), html_response(page_b)]

    def docs_run(self, responses: list, **kwargs) -> compare.Outcome:
        """docs.pages 跑一轮（自带 docs_task）：省掉每个用例都写一遍建任务。"""
        return self.run_task(self.docs_task(), responses, **kwargs)

    @staticmethod
    def etag_304(*etags: str) -> list:
        """条件请求命中时的假响应：服务器只回 304，不给正文。"""
        return [FakeConn(status=304, headers={"ETag": '"' + tag + '"'}) for tag in etags]

    def run_task(self, task: dict, responses: list, *, full=False,
                 dry_run=False, allow_contract_mismatch=False) -> compare.Outcome:
        """把网络换成按顺序返回的假响应。"""
        state = {"i": 0, "calls": []}
        order = list(responses)

        def fake_fetch(url, **kwargs):
            state["calls"].append({"url": url, "kwargs": dict(kwargs)})
            if not order:
                raise AssertionError("没有更多假响应了：" + url)
            item = order.pop(0)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, (dict, list)):
                # 条件请求走 fetch_with_retry + parse_json_response（B-01 / B-02），
                # 假响应必须是「一个响应」而不是解析好的数据。
                raw = json.dumps(item).encode("utf-8")
                return FakeConn(status=200, body=raw, url=url, headers={
                    "Content-Type": "application/json", "Content-Length": str(len(raw))})
            if not isinstance(item, FakeConn):
                raise AssertionError("这里要的是 HTTP 响应，拿到：" + repr(item))
            item.url = item.url or url
            return item

        def fake_json(url, **kwargs):
            if not order:
                raise AssertionError("没有更多假响应了：" + url)
            item = order.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def sequential_fetch_many(jobs, *, allowed_hosts, workers=None):
            """测试里的「并发抓取」按顺序执行。

            假响应是按调用顺序排队发的，真并发下「谁先拿到第 N 个响应」是随机的，
            用例会变成偶发失败。只替换调度、不替换语义：失败仍然是返回值，
            和 fetch.fetch_many 的契约一致。
            """
            results = []
            for job in jobs:
                item = job if isinstance(job, fetchmod.FetchJob) else fetchmod.FetchJob(url=job)
                try:
                    results.append(fake_fetch(item.url, accept=item.accept,
                                              extra_headers=item.extra_headers or {},
                                              allow_empty=item.allow_empty))
                except fetchmod.FetchError as exc:
                    results.append(exc)
            return results

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
             mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch), \
             mock.patch.object(fetchmod, "fetch_json", side_effect=fake_json), \
             mock.patch.object(fetchmod, "fetch_many", side_effect=sequential_fetch_many):
            outcome = compare.compare_task(
                self.conn, task, data_dir=self.data_dir, full=full,
                dry_run=dry_run, allow_contract_mismatch=allow_contract_mismatch)
        self.last_fetch_calls = state["calls"]
        return outcome


class CompletenessTests(CompareTestBase):
    """D24：只有全部比完且全部成功，才允许说「没变化」。"""

    def test_all_success_means_complete(self) -> None:
        outcome = self.docs_run(self.docs_round())
        self.assertTrue(outcome.complete, outcome.notes)
        # 首次运行只建基线：不能把现有 71 个页面全报成「新页面」。
        self.assertEqual(outcome.signals, [])
        self.assertEqual(outcome.count(compare.STATUS_UNCHANGED), 2)

    def test_one_fetch_failure_makes_cycle_incomplete(self) -> None:
        failure = fetchmod.FetchError("https://api-docs.deepseek.com/b/", "HTTP 403")
        outcome = self.docs_run([xml_response(SITEMAP), html_response(PAGE_A), failure])
        self.assertFalse(outcome.complete, "有一页没抓到，本轮就不许说「没变化」")
        self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 1)

    def test_missing_sitemap_is_failure_not_unchanged(self) -> None:
        outcome = self.docs_run([fetchmod.FetchError("sitemap", "HTTP 503")])
        self.assertFalse(outcome.complete)
        self.assertGreaterEqual(outcome.count(compare.STATUS_FETCH_FAILED), 1)

    def test_empty_sitemap_is_failure_not_unchanged(self) -> None:
        """解析出 0 个页面 = 没比成，绝不能等于「都没变」。"""
        outcome = self.docs_run([xml_response("<urlset></urlset>")])
        self.assertFalse(outcome.complete)
        self.assertIn("0 个页面", " ".join(outcome.notes))

    def test_no_results_or_skipped_is_incomplete(self) -> None:
        """D24/D28：没有结果项，或只有「跳过」项，都不算比过。"""
        cases = [
            ("没有任何结果", "docs", []),
            ("只有跳过项", "fingerprint",
             [compare.ObjectResult(key="catalog", status=compare.STATUS_SKIPPED)]),
        ]
        for label, source, results in cases:
            with self.subTest(case=label):
                outcome = compare.Outcome(task_id="x", source=source, cycle_at="now")
                outcome.results.extend(results)
                outcome.finalize()
                self.assertFalse(outcome.complete)


class PageChangeTests(CompareTestBase):
    def test_text_change_produces_file_fact(self) -> None:
        task = self.docs_task()
        self.run_task(task, self.docs_round())
        changed = PAGE_A.replace("旧的正文内容", "新的正文内容，价格调整为 2 元 / 百万 tokens")
        outcome = self.run_task(task, self.docs_round(changed, PAGE_B))
        self.assertTrue(outcome.complete)
        facts = self.of_kind(outcome, "file_change")
        self.assertEqual(len(facts), 1, outcome.signals)
        fact = facts[0]
        self.assertEqual(fact["action"], "change")
        self.assertEqual(fact["page"], "https://api-docs.deepseek.com/zh-cn/a/")
        self.assertEqual(fact["before_sha"], extract.sha256_hex(PAGE_A.encode("utf-8")))
        self.assertEqual(fact["after_sha"], extract.sha256_hex(changed.encode("utf-8")))
        self.assertGreater(fact["after_lines"], 0)
        # 判几级归模型：代码只负责把原文原样留下，模型自己读证据里的 HTML
        # 判断「价格从多少变成多少」。所以这里断言的是「原文进证据了」。
        html_blobs = [b["data"] for b in outcome.evidence_blobs if str(b["path"]).endswith(".html")]
        self.assertTrue(any("价格调整为" in blob.decode("utf-8") for blob in html_blobs),
                        [blob["path"] for blob in outcome.evidence_blobs])

    def test_304_means_unchanged(self) -> None:
        task = self.docs_task()
        self.run_task(task, self.docs_round())
        outcome = self.run_task(task, [xml_response(SITEMAP)] + self.etag_304("x", "y"))
        self.assertTrue(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_UNCHANGED), 2)
        self.assertEqual(outcome.signals, [])

    def test_gone_page_is_reported(self) -> None:
        """消失要连续两轮确认（R3）：第一轮只保留基线，第二轮才报。"""
        task = self.docs_task()
        self.run_task(task, self.docs_round())
        only_a = "<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>"
        round_ = lambda: [xml_response(only_a), html_response(PAGE_A)]
        first = self.run_task(task, round_())
        self.assertEqual(first.count(compare.STATUS_GONE), 0)
        self.assertTrue(any("下一轮确认" in note for note in first.notes), first.notes)
        second = self.run_task(task, round_())
        self.assertEqual(second.count(compare.STATUS_GONE), 1)

    def test_legacy_non_page_baseline_keys_do_not_create_gone_events(self) -> None:
        """切到 page handler 时的旧基线键（models / versions）不能当页面消失。

        2026-12-10 fingerprint.versions 从 model_versions 切到 page：旧基线里只有
        models / versions 两个内部键，没有页面 URL。第一轮如果把它们当页面，
        就会产出两条 gone_page，拼成一条假 3 级事件（线上事故）。
        """
        task = self.single_page_task()
        baseline = compare.Baseline("test.single_page", self.data_dir)
        baseline.put("models", {"deepseek-flash": "DeepSeek-V4.1-Flash-1017"})
        baseline.put("versions", ["DeepSeek-V4.1-Flash-1017"])
        # 单 URL 任务里出现过的旧地址同样只是历史残留，不能报 gone_page。
        baseline.put("https://api-docs.deepseek.com/old-pricing/", {})
        baseline.meta["first_pass_complete"] = True
        baseline.save()

        page = "<html><body><p>DeepSeek API 中文价格页正文，长度足够长足够长足够长。</p></body></html>"
        outcome = self.run_task(task, [html_response(page)])
        self.assertEqual([s for s in outcome.signals if s.get("kind") == "gone_page"], [])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0)
        self.assertEqual(outcome.count(compare.STATUS_NEW), 0)
        saved = self.saved_baseline("test.single_page")
        self.assertEqual(set(saved["objects"]), {config.PRICING_PAGE_URL})
        self.assertTrue(saved["meta"].get("first_pass_complete"), "迁移轮只建基线；跑完后页面已见过，首轮遍历可以结束")

    def test_compare_mode_change_rebuilds_baseline_silently(self) -> None:
        """任务从旧 handler 切到 page 时，compare_mode 不一致要清基线、只建新基线。"""
        task = self.single_page_task()
        baseline = compare.Baseline("test.single_page", self.data_dir)
        baseline.put("versions", ["DeepSeek-V4.1-Flash-1017"])
        baseline.meta["compare_mode"] = "model_versions"
        baseline.meta["first_pass_complete"] = True
        baseline.save()

        page = "<html><body><p>DeepSeek API 中文价格页正文，长度足够长足够长足够长。</p></body></html>"
        outcome = self.run_task(task, [html_response(page)])
        self.assertEqual([s for s in outcome.signals if s.get("kind") == "gone_page"], [])
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0)
        self.assertEqual(outcome.count(compare.STATUS_NEW), 0)
        saved = self.saved_baseline("test.single_page")
        self.assertEqual(set(saved["objects"]), {config.PRICING_PAGE_URL})
        self.assertEqual(saved["meta"].get("compare_mode"), "page")

    def test_contract_change_refuses_to_compare(self) -> None:
        """任务配置改了但基线没迁移：运行期也必须拒绝比，不能拿旧基线硬出事件。"""
        task = self.single_page_task()
        self.stale_contract_baseline(task)

        outcome = self.run_task(task, [])
        self.assertFalse(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertTrue(any("比对口径已变化" in item for item in outcome.notes), outcome.notes)

    def test_contract_change_is_compared_in_acceptance_round(self) -> None:
        """验收轮不能被口径闸门拦住：D50 验收要的是「真的比完 0 事件」，
        拦住只会给出一个「根本没比」的假 0，人再拿它去盖章。"""
        task = self.single_page_task()
        self.stale_contract_baseline(task)

        outcome = self.run_task(task, [html_response(PAGE_A)],
                                dry_run=True, allow_contract_mismatch=True)
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 0, outcome.results)
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertTrue(any("验收轮照常比对" in item for item in outcome.notes), outcome.notes)

    def test_plain_dry_run_still_refuses_contract_mismatch(self) -> None:
        """普通演练轮不是验收轮：口径不一致仍然拒比，别把本地调试当成 D50 验收。"""
        task = self.single_page_task()
        self.stale_contract_baseline(task)

        outcome = self.run_task(task, [], dry_run=True)
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1, outcome.results)

    def test_legacy_baseline_gets_contract_hash_after_complete_round(self) -> None:
        task = self.docs_task()
        outcome = self.run_task(task, self.docs_round(PAGE_A, PAGE_B))
        self.assertTrue(outcome.complete, outcome.notes)
        saved = self.saved_baseline("docs.pages")
        self.assertEqual(saved["meta"].get(contract.META_KEY), contract.fingerprint(task))
        self.assertTrue(saved["meta"].get(contract.SNAPSHOT_KEY))

    def test_empty_page_is_published_but_incomplete(self) -> None:
        """D17：抓到了但正文是空的，要照常发布并写明解析失败，本轮记不完整。"""
        task = self.docs_task()
        self.run_task(task, self.docs_round())
        outcome = self.run_task(task, self.docs_round("", PAGE_B))
        self.assertFalse(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1)
        failed = self.of_kind(outcome, "page_html")
        self.assertEqual(len(failed), 1, outcome.signals)
        self.assertTrue(failed[0]["parse_failed"])

    def test_new_page_empty_then_real_still_reports_new_page(self) -> None:
        """M-1：新页面先抓到空 200，下一轮恢复真实内容必须能报 new_page。"""
        task = self.docs_task()
        self.run_task(task, self.docs_round())
        page_c = "https://api-docs.deepseek.com/zh-cn/c/"
        sitemap = SITEMAP.replace("</urlset>", "<url><loc>" + page_c + "</loc></url></urlset>")
        second = self.run_task(task, [xml_response(sitemap), html_response(PAGE_A),
                                      html_response(PAGE_B), html_response("")])
        self.assertEqual(self.of_kind(second, "page_html")[0]["page"], page_c)
        saved = self.saved_baseline("docs.pages")["objects"]
        self.assertNotIn("html_sha", saved.get(page_c) or {})
        self.assertIn("parse_failed_at", saved.get(page_c) or {})
        third = self.run_task(task, [xml_response(sitemap), html_response(PAGE_A),
                                     html_response(PAGE_B), html_response(PAGE_A)])
        new_pages = self.of_kind(third, "new_page")
        self.assertEqual([item["page"] for item in new_pages], [page_c], third.signals)

    def test_compare_passes_allow_empty_to_page_fetch(self) -> None:
        """R5-4：页面预取/重试必须把 allow_empty=True 传到抓取层。"""
        self.docs_run(self.docs_round())
        self.docs_run(self.docs_round())
        page_calls = [call for call in self.last_fetch_calls
                      if "sitemap" not in call["url"]]
        self.assertTrue(page_calls, self.last_fetch_calls)
        self.assertTrue(all(call["kwargs"].get("allow_empty") is True for call in page_calls),
                        page_calls)

    def test_empty_asset_page_emits_parse_failed_signal(self) -> None:
        """asset 任务抓到空页面也要给判读留信号，不能只记解析失败（P1-7）。"""
        task = {"id": "test.asset.empty", "compare": "asset", "source": "platform",
                "url": "https://platform.deepseek.com/",
                "allowed_hosts": ("platform.deepseek.com",)}
        self.run_task(task, [html_response("<html><body>ok</body></html>")])
        outcome = self.run_task(task, [html_response("")])
        self.assertFalse(outcome.complete)
        failed = self.of_kind(outcome, "page_html")
        self.assertEqual(len(failed), 1, outcome.signals)
        self.assertTrue(failed[0]["parse_failed"])

    def test_link_target_change_is_reported_as_page_fact(self) -> None:
        """F-04：正文完全没变、只有链接目标从 PDF 改 arXiv，也必须能报出来。

        正文节点哈希（去标签后的文本）一样，但结构指纹里的 href 变了，
        所以既不能当「纯格式噪音」丢掉，也不该再产一条语义化的 page_link 信号：
        报一条页面文件事实，模型读证据里的 HTML 自己看链接改到哪了。
        """
        task = self.docs_task()
        old = PAGE_A.replace(
            "</body>", '<a href="https://example.com/paper.pdf">技术报告</a></body>')
        new = old.replace("https://example.com/paper.pdf", "https://arxiv.org/abs/2612.01234")
        self.assertEqual(extract.text_skeleton_sha(old), extract.text_skeleton_sha(new),
                         "这个用例的前提是正文节点没变")
        self.assertNotEqual(extract.html_skeleton(old), extract.html_skeleton(new),
                            "链接地址变了，结构指纹必须能看出来")
        self.run_task(task, self.docs_round(old, PAGE_B))
        outcome = self.run_task(task, self.docs_round(new, PAGE_B))
        self.assertTrue(outcome.complete, outcome.notes)
        facts = self.of_kind(outcome, "file_change")
        self.assertEqual(len(facts), 1, outcome.signals)
        self.assertNotEqual(facts[0]["before_sha"], facts[0]["after_sha"])
        html_blobs = [b["data"] for b in outcome.evidence_blobs if str(b["path"]).endswith(".html")]
        self.assertTrue(any("arxiv.org" in blob.decode("utf-8") for blob in html_blobs),
                        "新地址必须原样进证据")
        # 锚点进证据 JSON，事后能复核当时的链接指向。
        self.assertTrue([b for b in outcome.evidence_blobs if b["path"].endswith(".json")])

    def test_first_baseline_with_links_is_silent(self) -> None:
        """锚点比对上线第一轮只建基线，不能把整页链接当新增刷事件。"""
        page = PAGE_A.replace(
            "</body>", '<a href="https://example.com/paper.pdf">技术报告</a></body>')
        outcome = self.docs_run(self.docs_round(page))
        self.assertEqual(self.of_kind(outcome, "page_link"), [])


class BudgetAndCursorTests(CompareTestBase):
    def test_budget_exhaustion_truncates_and_resumes(self) -> None:
        """D25：截断不是免责——记下游标，下一轮接着比。"""
        task = self.docs_task()
        self.run_task(task, self.docs_round(PAGE_A, PAGE_B))
        # 第二轮：比到第一个页面时预算就用完，剩下的应当被截断并记下游标
        fetchmod.set_round_deadline(0.05)
        calls = {"n": 0}

        def fake_fetch(url, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return xml_response(SITEMAP)
            # 把预算耗光，模拟「这一页比完就用完了」
            while fetchmod.round_remaining() > 0:
                pass
            return html_response(PAGE_A)

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch):
            outcome = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        self.assertFalse(outcome.complete, "没比完就不许说「没变化」")
        self.assertEqual(outcome.count(compare.STATUS_TRUNCATED), 1)
        self.assertGreaterEqual(int(store.state_get(self.conn, "cursor:docs.pages", "0")), 1)


class BudgetClassificationTests(CompareTestBase):
    """P1-6：预算耗尽在各 handler 都必须记软截断，不能伪装成抓取 / 解析失败。"""

    def test_budget_exhaustion_is_truncated_for_all_handlers(self) -> None:
        platform = config.task("platform.page")
        release = config.task("harness.release")
        commits = config.task("harness.commits")
        npm = config.task("harness.npm")
        desktop = config.task("harness.desktop")
        desktop["feeds"] = (("win-x64", "stable",
                             "https://download.deepseek.com/dsh-desk/feeds/win-x64/stable.yml"),)
        app = config.task("app.versions")
        app["channels"] = tuple(app["channels"])[:1]
        cases = [
            ("platform", platform, platform["url"]),
            ("release", release, release["url"]),
            ("commits", commits, commits["url"]),
            ("npm", npm, npm["url"]),
            ("desktop", desktop, desktop["feeds"][0][2]),
            ("app", app, app["channels"][0]["url"]),
        ]
        for name, task, url in cases:
            with self.subTest(case=name):
                self.reset_state()
                outcome = self.run_task(task, [fetchmod.FetchBudgetExceeded(url, "本轮预算用尽")])
                self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 0, outcome.results)
                self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 0, outcome.results)
                self.assertGreaterEqual(outcome.count(compare.STATUS_TRUNCATED), 1, outcome.results)
                self.assertFalse(outcome.complete)

    def test_too_large_is_hard_failure_not_soft_truncation(self) -> None:
        """R7-2：固定体积超限是硬失败，不能被当成预算软截断。"""
        platform = config.task("platform.page")
        release = config.task("harness.release")
        commits = config.task("harness.commits")
        npm = config.task("harness.npm")
        desktop = config.task("harness.desktop")
        desktop["feeds"] = (("win-x64", "stable",
                             "https://download.deepseek.com/dsh-desk/feeds/win-x64/stable.yml"),)
        app = config.task("app.versions")
        app["channels"] = tuple(app["channels"])[:1]
        cases = [
            ("platform", platform, platform["url"]),
            ("release", release, release["url"]),
            ("commits", commits, commits["url"]),
            ("npm", npm, npm["url"]),
            ("desktop", desktop, desktop["feeds"][0][2]),
            ("app", app, app["channels"][0]["url"]),
        ]
        for name, task, url in cases:
            with self.subTest(case=name):
                self.reset_state()
                outcome = self.run_task(task, [fetchmod.TooLarge(url, "正文超过上限")])
                self.assertEqual(outcome.count(compare.STATUS_TRUNCATED), 0, outcome.results)
                self.assertGreaterEqual(outcome.count(compare.STATUS_FETCH_FAILED), 1,
                                        outcome.results)
                self.assertFalse(outcome.complete)

    def test_release_and_commits_parse_error_keeps_parse_failed(self) -> None:
        """R5-3：release/commits 抓取阶段的坏 JSON 仍按 parse_failed 分类。"""
        for task_id in ("harness.release", "harness.commits"):
            with self.subTest(task=task_id):
                self.reset_state()
                task = config.task(task_id)
                outcome = self.run_task(task, [fetchmod.ParseError(task["url"], "坏 JSON")])
                self.assertGreaterEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1,
                                        outcome.results)
                self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 0, outcome.results)
                self.assertFalse(outcome.complete)

    def test_fetch_issue_too_large_is_hard_failure(self) -> None:
        """P2-3/PM-4：资源层 _fetch_issue 也不能把 TooLarge 记成软截断。"""
        outcome = compare.Outcome(task_id="t", source="docs",
                                  cycle_at="2026-12-25T00:00:00Z")
        exc = fetchmod.TooLarge("https://example.test/a.js", "正文超过上限")
        compare._fetch_issue(outcome, exc.url, exc, full=False)
        self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 1, outcome.results)
        self.assertEqual(outcome.count(compare.STATUS_TRUNCATED), 0, outcome.results)


class PureRebuildTests(unittest.TestCase):
    """D29：只有「正文哈希一致 + 仅带哈希的文件名变化」才算 0 级噪音。"""

    OLD = ["https://api-docs.deepseek.com/static/js/main.0c15113f.js"]
    NEW = ["https://api-docs.deepseek.com/static/js/main.9ab31f02.js"]

    def test_refs_only_changed(self) -> None:
        """只有「同一批文件仅换带哈希的名字」才算纯重建。"""
        missing_extra = set(self.OLD) | {"https://api-docs.deepseek.com/static/js/extra.js"}
        cases = [
            ("哈希名变化", set(self.OLD), set(self.NEW), True),
            ("有文件消失", missing_extra, set(self.NEW), False),
            ("全新资源", set(), set(self.NEW), False),
        ]
        for label, old, new, expected in cases:
            with self.subTest(case=label):
                if expected:
                    self.assertTrue(compare._refs_only_changed(old, new))
                else:
                    self.assertFalse(compare._refs_only_changed(old, new))


class DocsRebuildVerifyTests(CompareTestBase):
    """文档站重建：只比文件名就判「纯重建＝噪音」会漏掉真变更（D0-1）。

    重建时会把改名后的前端文件抓下来核对内容；第一次遇到重建没有上一版记录，
    只能如实说「内容未核对」，第二次有记录了才敢说「逐字节一致」。
    2026-12-10 起核对结论落在事实里：改名事实带 rebuild=True 才算证明过内容一致，
    detail 写明「已逐字节核对一致」还是「内容未核对」。
    """

    SITEMAP = '<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>'
    BASE = "https://api-docs.deepseek.com/zh-cn/assets/js/main."
    OLD = BASE + "0c15113f.js"
    NEW = BASE + "9ab31f02.js"
    THIRD = BASE + "77aa88bb.js"

    def _page(self, js: str) -> str:
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                '<script src="' + js + '"></script></body></html>')

    def _round(self, js: str, body: str) -> list:
        return [xml_response(self.SITEMAP), html_response(self._page(js)),
                FakeConn(body=body.encode())]

    def test_first_rebuild_says_unverified_then_verified(self) -> None:
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page(self.OLD))])
        first = self.run_task(task, self._round(self.NEW, 't("登录")'))
        facts = self.facts(first, "rename")
        self.assertEqual(len(facts), 1, first.signals)
        self.assertNotIn("rebuild", facts[0], "没有上一版记录，不能声称内容一致")
        self.assertIn("内容未核对", facts[0]["detail"])
        second = self.run_task(task, self._round(self.THIRD, 't("登录")'))
        facts = self.facts(second, "rename")
        self.assertEqual(len(facts), 1, second.signals)
        self.assertTrue(facts[0].get("rebuild"), "核对过且逐字节一致才敢写重建")
        self.assertIn("逐字节", facts[0]["detail"])

    def test_shared_asset_is_checked_once_and_reported_once(self) -> None:
        """71 个页面共用同一份前端文件：只抓一次、只报一条，不能按页面重复。"""
        task = self.docs_task()
        two = ('<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url>'
               '<url><loc>https://api-docs.deepseek.com/b/</loc></url></urlset>')
        xml = xml_response(two)
        self.run_task(task, [xml, html_response(self._page(self.OLD)),
                             html_response(self._page(self.OLD))])
        # 注意顺序：第一个页面比完当场就会去核对那个新文件，所以资源响应排在两页之间。
        # 下面每轮只给一份资源响应——真抓第二次就会「没有更多假响应」直接报错。
        first = self.run_task(task, [xml, html_response(self._page(self.NEW)),
                                     FakeConn(body='t("登录")'.encode()),
                                     html_response(self._page(self.NEW))])
        self.assertEqual(len(self.facts(first, "rename")), 1, "两个页面共用同一个文件，改名只能报一条")
        changed = self.run_task(task, [xml, html_response(self._page(self.THIRD)),
                                       FakeConn(body='t("登录成功")'.encode()),
                                       html_response(self._page(self.THIRD))])
        self.assertEqual(len(self.facts(changed, "rename")), 1, "同一个文件变了只报一条，不要按页面重复")

    def test_rebuild_with_changed_content_is_not_claimed_verified(self) -> None:
        """改名 + 内容也变了：核对结论必须是「不同」，绝不能因为配对成功降级。"""
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page(self.OLD))])
        self.run_task(task, self._round(self.NEW, 't("登录")'))
        changed = self.run_task(task, self._round(self.THIRD, 't("登录成功")'))
        facts = self.facts(changed, "rename")
        self.assertEqual(len(facts), 1, changed.signals)
        self.assertNotIn("rebuild", facts[0], "内容变了就不能当纯重建")
        self.assertIn("与上一版不同", facts[0]["detail"])
        # 全链路都不能有任何一条事实声称「纯重建 / 内容已核对一致」。
        self.assertEqual([s for s in changed.signals if s.get("rebuild")], [], changed.signals)


class SimpleSourceTests(CompareTestBase):
    @staticmethod
    def _commits(*pairs: tuple[str, str]) -> list:
        return [{"sha": sha, "commit": {"message": msg}} for sha, msg in pairs]

    @staticmethod
    def _env(key: str = "", switch: str = ""):
        """把 API key / 指纹总开关换成指定值，不碰真实环境变量。"""
        return mock.patch.dict("os.environ", {
            config.API_KEY_ENV: key, config.FINGERPRINT_SWITCH_ENV: switch})

    def test_commits_baseline_then_change(self) -> None:
        task = config.task("harness.commits")
        first = self.run_task(task, [json_response(self._commits(("aaa", "feat")))])
        self.assertTrue(first.complete)
        self.assertEqual(first.signals, [])  # 首次只建基线，不报假变化
        second = self.run_task(task, [json_response(self._commits(
            ("bbb", "release(dsh): 0.3.0"), ("aaa", "feat")))])
        self.assertEqual(len(second.signals), 1)
        self.assertEqual(second.signals[0]["kind"], "commits_release")

    def test_commits_after_release_not_misflagged(self) -> None:
        """发版提交留在最近 10 条里时，后续普通提交不能被误标「含发版提交」。"""
        task = config.task("harness.commits")
        self.run_task(task, [json_response(self._commits(("aaa", "feat")))])
        first = self.run_task(task, [json_response(self._commits(
            ("rel1", "release(dsh): 0.3.0"), ("aaa", "feat")))])
        self.assertEqual(first.signals[0]["kind"], "commits_release")
        normal = self.run_task(task, [json_response(self._commits(
            ("bbb", "fix: 小修"), ("rel1", "release(dsh): 0.3.0"), ("aaa", "feat")))])
        self.assertEqual(normal.signals[0]["kind"], "commits")

    def test_release_new_tag(self) -> None:
        task = config.task("harness.release")
        self.run_task(task, [json_response([{"tag_name": "dsh-v0.2.2"}, {"tag_name": "dsh-v0.2.1"}])])
        tags = [{"tag_name": tag} for tag in ("dsh-v0.2.3", "dsh-v0.2.2", "dsh-v0.2.1")]
        outcome = self.run_task(task, [json_response(tags)])
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 1)
        self.assertIn("dsh-v0.2.3", outcome.signals[0]["detail"])

    def test_catalog_disabled_without_key(self) -> None:
        """没配 key = 这项检查没启用：不算比过，但也不该永久堵住「没变化」（D28）。"""
        task = config.task("fingerprint.catalog")
        with self._env():
            outcome = self.run_task(task, [])
        self.assertEqual(outcome.count(compare.STATUS_DISABLED), 1)
        self.assertEqual(outcome.count(compare.STATUS_SKIPPED), 0)
        self.assertIn("未配置", outcome.results[0].detail)
        self.assertTrue(outcome.complete)

    def test_catalog_disabled_when_fingerprint_switch_off(self) -> None:
        """指纹探针总开关默认关闭：即使环境里有 key，也不许真的发付费请求。"""
        task = config.task("fingerprint.catalog")
        with self._env("fake-key"):
            outcome = self.run_task(task, [])
        self.assertEqual(outcome.count(compare.STATUS_DISABLED), 1)
        self.assertEqual(outcome.count(compare.STATUS_SKIPPED), 0)
        self.assertIn("总开关未开启", outcome.results[0].detail)
        self.assertTrue(outcome.complete)

    def test_catalog_switch_on_with_key_is_not_disabled(self) -> None:
        """开关开启且 key 存在时，才允许进入真正的 API 调用分支。"""
        task = config.task("fingerprint.catalog")
        with self._env("fake-key", "1"):
            self.assertFalse(compare._missing_key(task))
        with self._env("fake-key", "0"):
            self.assertTrue(compare._missing_key(task))

    def test_fingerprint_api_tasks_disabled_in_dry_run(self) -> None:
        """演练模式绝不允许调用官方 API：即使开关开着、key 也在，也不发请求。"""
        cases = ("fingerprint.catalog", "fingerprint.fp", "fingerprint.balance")
        for task_id in cases:
            with self.subTest(task=task_id):
                task = config.task(task_id)
                with self._env("fake-key", "1"), mock.patch.object(
                        api, "request",
                        side_effect=AssertionError("演练模式不许调用官方 API")):
                    outcome = self.run_task(task, [], dry_run=True)
                self.assertEqual(outcome.count(compare.STATUS_DISABLED), 1)
                self.assertIn("演练模式", outcome.results[0].detail)
                self.assertTrue(outcome.complete)


class Round2RegressionTests(CompareTestBase):
    """第二轮独立审查证实的漏洞，每条留一个回归用例。"""

    def _chat_round(self, name: str, body: bytes) -> list:
        return [html_response(CHAT_PAGE.format(name=name)), FakeConn(body=body)]

    def test_asset_pure_rebuild_with_same_content_is_verified_refs_only(self) -> None:
        """D29：资源内容逐字节相同 + 只换了带哈希的文件名，才算「核对过的纯重建」。"""
        task = config.task("chat.page")
        self.run_task(task, self._chat_round("0c15113f", b"AAA"))
        outcome = self.run_task(task, self._chat_round("9ab31f02", b"AAA"))
        renames = self.facts(outcome, "rename")
        self.assertEqual(len(renames), 1, outcome.signals)
        self.assertTrue(renames[0].get("rebuild"), "内容逐字节相同才敢说核对过")
        # 空壳页的骨架不含 <script>（脚本正文与脚本标签都不进结构指纹），
        # 所以外壳这一侧只留一条 0 级痕迹；真正的信息在改名事实里。
        page_side = self.of_kind(outcome, "raw_only_change")
        self.assertEqual(len(page_side), 1, outcome.signals)
        self.assertEqual(page_side[0]["page"], "https://chat.deepseek.com/")
        self.assertEqual(self.facts(outcome, "change"), [], "内容没变就不能报内容变化")

    def test_asset_content_change_under_new_name_is_not_noise(self) -> None:
        """文件名换哈希不等于内容没变：内容变了就不能当纯重建压成 0 级。"""
        task = config.task("chat.page")
        self.run_task(task, self._chat_round("0c15113f", b"AAA"))
        outcome = self.run_task(task, self._chat_round("9ab31f02", b"BBBB"))
        changes = [s for s in outcome.signals
                   if s.get("kind") == "file_change" and s.get("action") == "change"
                   and str(s.get("path") or "") != "page.html"]
        self.assertEqual(len(changes), 1, outcome.signals)
        self.assertEqual(changes[0]["before_sha"], extract.sha256_hex(b"AAA"))
        self.assertEqual(changes[0]["after_sha"], extract.sha256_hex(b"BBBB"))
        self.assertIn("→", changes[0]["path"], "改名 + 内容变化要写清旧名 → 新名")
        self.assertNotIn("rebuild", changes[0], "内容变了就不能当纯重建")
        # 内容变了：不能有任何一条事实声称「纯重建 / 内容已核对一致」。
        self.assertEqual([s for s in outcome.signals if s.get("rebuild")], [],
                         "资源内容变了，不能判纯重建")

    def _platform_round(self, texts: list) -> list:
        return [html_response(PLATFORM_PAGE), FakeConn(body=b"AAA"),
                json_response(banner_payload(texts))]

    def test_banner_baseline_then_change(self) -> None:
        """第一次拿到公告清单只建基线；下一轮起变化必须报。

        首轮建基线必须**立即生效**：所以第一组用例第 2 轮直接换公告，不插稳态轮。
        如果基线实际是第 2 轮才写（「首轮只建基线」回归），这条会红——
        因为第 2 轮仍会被当成「没有上一版」而不产生 banner 信号。
        """
        cases = [
            # (标签, 首轮公告, 第2轮公告, 期望新增项, 中间是否插一轮稳态)
            ("首轮基线立即生效", ["公告一", "公告二"], ["公告一", "公告二", "公告三"], "公告三", False),
            ("稳态后变化", ["公告一"], ["公告一", "公告二：额度调整"], "公告二", True),
        ]
        for label, first_texts, next_texts, expected, with_steady in cases:
            with self.subTest(case=label):
                self.reset_state()
                task = config.task("platform.page")
                first = self.run_task(task, self._platform_round(first_texts))
                self.assertEqual(self.of_kind(first, "banner"), [])
                # 首轮必须是「完整、建基线」，不能靠报错来避免假事件。
                self.assertTrue(first.complete, first.notes)
                self.assertEqual(first.count(compare.STATUS_PARSE_FAILED), 0)
                if with_steady:
                    same = self.run_task(task, self._platform_round(first_texts))
                    self.assertTrue(same.complete, same.notes)
                    self.assertEqual(same.signals, [])
                changed = self.run_task(task, self._platform_round(next_texts))
                banner = self.of_kind(changed, "banner")
                self.assertEqual(len(banner), 1, changed.signals)
                self.assertIn(expected, banner[0]["added"][0])

    def test_banner_failure_means_not_complete(self) -> None:
        task = config.task("platform.page")
        self.run_task(task, self._platform_round(["公告一"]))
        outcome = self.run_task(task, [html_response(PLATFORM_PAGE),
                                       FakeConn(body=b"AAA"),
                                       fetchmod.FetchError("https://platform.deepseek.com/", "boom")])
        self.assertFalse(outcome.complete, "公告没抓到，不能说「公告没变化」")

    def test_banner_budget_exhausted_is_soft_truncated(self) -> None:
        """R7-5：公告接口预算耗尽记软截断并留下 observation，不记硬失败。"""
        task = config.task("platform.page")
        self.run_task(task, self._platform_round(["公告一"]))
        err = fetchmod.FetchBudgetExceeded("https://platform.deepseek.com/", "本轮预算用尽")
        outcome = self.run_task(task, [html_response(PLATFORM_PAGE), FakeConn(body=b"AAA"), err])
        self.assertFalse(outcome.complete)
        self.assertEqual(outcome.count(compare.STATUS_TRUNCATED), 1, outcome.results)
        self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 0, outcome.results)
        self.assertTrue(outcome.observations.get("banner_budget_exhausted"))

    def test_empty_release_list_is_parse_failure(self) -> None:
        outcome = self.run_task(config.task("harness.release"), [json_response([])])
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertEqual(outcome.count(compare.STATUS_GONE), 0)
        self.assertFalse(outcome.complete)

    def test_failed_page_is_not_counted_as_covered(self) -> None:
        boom = fetchmod.FetchError("https://api-docs.deepseek.com/b/", "boom")
        outcome = self.docs_run([xml_response(SITEMAP), html_response(PAGE_A), boom])
        self.assertEqual(outcome.total, 2)
        self.assertEqual(outcome.covered, 1)
        self.assertFalse(outcome.complete)


class AppDedupeTests(CompareTestBase):
    """D31：同一平台同一版本只出一条事件，别的渠道晚一天上架不算新事件。"""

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

    def test_same_version_on_two_channels_is_one_event(self) -> None:
        task = self._task()
        self.run_task(task, self._round("2.9.0", "2.9.0"))
        outcome = self.run_task(task, self._round("2.10.0", "2.10.0"))
        signals = self.of_kind(outcome, "app_version")
        self.assertEqual(len(signals), 1, "同一个安卓版本不该出两条事件")
        self.assertIn("2.10.0", signals[0]["detail"])
        self.assertTrue(any("已经报过" in note for note in outcome.notes))

    def test_later_channel_same_version_is_not_repeated(self) -> None:
        """D31：别的商店隔一天才上架同一个版本，不该再来一条事件。"""
        task = self._task()
        self.run_task(task, self._round("2.9.0", "2.9.0"))
        first = self.run_task(task, self._round("2.10.0", "2.9.0"))
        self.assertEqual(len(self.of_kind(first, "app_version")), 1)
        later = self.run_task(task, self._round("2.10.0", "2.10.0"))
        self.assertEqual(self.of_kind(later, "app_version"), [])

    def test_different_versions_still_reported_separately(self) -> None:
        task = self._task()
        self.run_task(task, self._round("2.9.0", "2.9.0"))
        outcome = self.run_task(task, self._round("2.10.0", "2.11.0"))
        self.assertEqual(len(self.of_kind(outcome, "app_version")), 2)


class AppReleaseNoteTests(CompareTestBase):
    """D31：更新说明 / 商店发布日期要带进信号，站点详情页才有「更新说明」。"""

    @staticmethod
    def _page(version: str, day: str, notes: list[tuple[str, list[str]]]) -> str:
        items = []
        for item_version, lines in notes:
            body = "".join("<p>" + line + "</p><br>" for line in lines)
            items.append('<li><span>' + item_version + '</span>'
                         '<time datetime="' + day + 'T00:00:00Z"></time>'
                         "<!-- HTML_TAG_START -->" + body + "<!-- HTML_TAG_END --></li>")
        subtitle = '","secondarySubtitle":"Fri Nov 27 2026 07:25:35 GMT+0000"'
        pairs = "".join('"primarySubtitle":"版本 ' + v + subtitle for v, _lines in notes)
        return ('<html><body><p>版本 ' + version + '</p><script>' + pairs
                + '</script><h1>版本历史记录</h1></div><div class="x"><ul>'
                + "".join(items) + "</ul></div></body></html>")

    def test_notes_and_release_day(self) -> None:
        task = config.task("app.versions")
        task["channels"] = tuple(c for c in task["channels"] if c["channel"] == "app-store")
        old = self._page("2.9.0", "2026-11-21", [("2.9.0", ["修复 C"])])
        new = self._page("2.10.0", "2026-11-27",
                         [("2.10.0", ["修复 A", "优化 B"]), ("2.9.0", ["修复 C"])])
        with mock.patch.object(fetchmod, "fetch_with_retry",
                               side_effect=[html_response(old), html_response(new)]):
            compare.compare_task(self.conn, task, data_dir=self.data_dir)
            outcome = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        signals = self.of_kind(outcome, "app_version")
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]["notes"], ["修复 A", "优化 B"])
        self.assertEqual(signals[0]["released_at"], "2026-11-27")


class AppRetryPolicyTests(CompareTestBase):
    def test_app_store_uses_extended_retry_policy(self) -> None:
        task = config.task("app.versions")
        task["channels"] = tuple(c for c in task["channels"] if c["channel"] == "app-store")
        seen: dict = {}

        def fake_fetch(url, **kwargs):
            seen.update(kwargs)
            return html_response("<html><body>版本 2.10.0</body></html>")

        with mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch):
            outcome = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual(seen.get("retries"), 3)
        self.assertEqual(seen.get("backoff"), 2.0)


class DesktopFeedTests(unittest.TestCase):
    FEED = ("# dsh-feed-origin: stable\n"
            "version: 0.2.2-rc.5\n"
            "files:\n"
            "  - url: >-\n"
            "      https://download.deepseek.com/dsh-desk/bin/win-x64/stable/dsh.exe\n"
            "    size: 299594368\n"
            "    sha512: >-\n"
            "      abcdef\n")

    def test_parse_feed(self) -> None:
        """清单里的链接是折叠标量，只按 key:value 取会拿到 ">-"（D32 会丢链接）。"""
        cases = [
            ("折叠标量 URL", self.FEED,
             {"version": "0.2.2-rc.5",
              "url": "https://download.deepseek.com/dsh-desk/bin/win-x64/stable/dsh.exe"}),
            ("缺 URL", "version: 1.0.0\n", {"version": "1.0.0"}),
        ]
        for label, feed, expected in cases:
            with self.subTest(case=label):
                fields = compare._parse_feed(feed)
                self.assertEqual(fields["version"], expected["version"])
                if "url" in expected:
                    self.assertEqual(fields["url"], expected["url"])
                else:
                    self.assertNotIn("url", fields)


class DesktopCompareTests(CompareTestBase):
    URL_A = "https://download.deepseek.com/dsh-desk/feeds/win-x64/stable.yml"
    URL_B = "https://download.deepseek.com/dsh-desk/feeds/win-x64/nightly.yml"
    DOWNLOAD = "https://download.deepseek.com/dsh-desk/bin/win-x64/stable/dsh.exe"

    def _feed(self, version: str, url: str = DOWNLOAD):
        return html_response(
            "version: " + version + "\nfiles:\n  - url: >-\n"
            "      " + url + "\n"
            "    size: 1\n")

    def test_same_version_across_channels_reported_once(self) -> None:
        task = config.task("harness.desktop")
        task["feeds"] = (("win-x64", "stable", self.URL_A), ("win-x64", "nightly", self.URL_B))
        self.run_task(task, [self._feed("1.0.0"), self._feed("1.0.0")])
        outcome = self.run_task(task, [self._feed("1.0.1"), self._feed("1.0.1")])
        self.assertEqual(len(outcome.signals), 1)
        self.assertEqual(outcome.signals[0]["version"], "1.0.1")
        self.assertTrue(outcome.signals[0]["download_url"].startswith(
            "https://download.deepseek.com/"))
        self.assertTrue(outcome.complete)

    def test_same_version_across_rounds_reported_once(self) -> None:
        """nightly 先发 1.0.1，stable 下一轮才跟上：同平台同版本不能报两次（P1-5）。"""
        task = config.task("harness.desktop")
        task["feeds"] = (("win-x64", "stable", self.URL_A), ("win-x64", "nightly", self.URL_B))
        self.run_task(task, [self._feed("1.0.0"), self._feed("1.0.0")])
        first = self.run_task(task, [self._feed("1.0.0"), self._feed("1.0.1")])
        self.assertEqual(len(first.signals), 1, first.signals)
        second = self.run_task(task, [self._feed("1.0.1"), self._feed("1.0.1")])
        self.assertEqual(self.of_kind(second, "desktop_release"), [], second.signals)
        self.assertTrue(any("已经报过" in note for note in second.notes), second.notes)
        stored = self.saved_baseline("harness.desktop")["objects"]
        self.assertEqual(stored["win-x64/stable"], "1.0.1")

    def test_safe_http_url_rejects_pseudo_and_non_http_urls(self) -> None:
        hosts = ("download.deepseek.com",)
        allowed = [
            "https://download.deepseek.com/dsh-desk/bin/dsh.exe",
            "http://download.deepseek.com/dsh-desk/bin/dsh.exe",
            "https://download.deepseek.com/a.exe?x=1&y=2",
        ]
        for url in allowed:
            with self.subTest(url=url):
                safe, problem = compare._safe_http_url(url, hosts)
                self.assertEqual(safe, url)
                self.assertEqual(problem, "")
        rejected = [
            "javascript://download.deepseek.com/x.exe",
            "ftp://download.deepseek.com/x.exe",
            "data:text/html,<script>alert(1)</script>",
            "file:///download.deepseek.com/x.exe",
            "//download.deepseek.com/x.exe",
            "https://evil.example/x.exe",
            "https://download.deepseek.com.evil.example/x.exe",
            "https://download.deepseek.com@evil.example/x.exe",
            "https://download.deepseek.com:bad/x.exe",
            "https://download.deepseek.com/a b.exe",
            "https://download.deepseek.com/a\nb.exe",
            "https://download.deepseek.com\\@evil.example/x.exe",
            "",
        ]
        for url in rejected:
            with self.subTest(url=url):
                safe, problem = compare._safe_http_url(url, hosts)
                self.assertEqual(safe, "", problem)
                self.assertTrue(problem)

    def test_unsafe_download_url_does_not_emit_or_advance_baseline(self) -> None:
        for url in ("javascript://download.deepseek.com/x.exe",
                    "ftp://download.deepseek.com/x.exe",
                    "https://evil.example/x.exe"):
            with self.subTest(url=url):
                self.reset_state()
                task = config.task("harness.desktop")
                task["feeds"] = (("win-x64", "stable", self.URL_A),)
                self.run_task(task, [self._feed("1.0.0")])
                outcome = self.run_task(task, [self._feed("1.0.1", url)])
                self.assertEqual(self.of_kind(outcome, "desktop_release"), [], outcome.signals)
                self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1, outcome.results)
                self.assertFalse(outcome.complete)
                stored = self.saved_baseline("harness.desktop")["objects"]
                self.assertEqual(stored["win-x64/stable"], "1.0.0",
                                 "拿不到合法官方下载链接不能签收新版本号")


class ChannelBaselineSelfHealTests(CompareTestBase):
    """批次二：渠道从清单里暂停 / 删除只摘基线键，不报「渠道消失」。

    与页面清单的 managed_pages 同口径：删渠道是配置行为，不是对方下架。
    """

    APP_STORE_PAGE = "<html><body><p>版本 {v}</p></body></html>"
    XIAOMI_PAGE = '<div style="float: left">版本号</div><div style="float:right;">{v}</div>'
    FEED = ("version: {v}\nfiles:\n  - url: >-\n"
            "      https://download.deepseek.com/dsh-desk/bin/win-x64/stable/dsh.exe\n"
            "    size: 1\n")

    def _app_task(self, *channels: str) -> dict:
        task = config.task("app.versions")
        task["channels"] = tuple(item for item in task["channels"]
                                 if item["channel"] in channels)
        return task

    def accept_contract(self, task: dict) -> None:
        """模拟 --accept-contract：把新口径写进基线 meta（D50 验收之后的真实状态）。"""
        baseline = compare.Baseline(task["id"], self.data_dir).load()
        contract.stamp(baseline.meta, task)
        baseline.save()

    def test_channel_set_change_is_a_contract_change(self) -> None:
        """渠道集合属于比对口径：改了必须先走 D50 验收，否则任务拒绝比较。"""
        both = self._app_task("app-store", "xiaomi")
        self.run_task(both, [html_response(self.APP_STORE_PAGE.format(v="2.9.0")),
                             html_response(self.XIAOMI_PAGE.format(v="2.9.0"))])
        outcome = self.run_task(self._app_task("app-store"),
                                [html_response(self.APP_STORE_PAGE.format(v="2.9.0"))])
        self.assertEqual(outcome.count(compare.STATUS_PARSE_FAILED), 1, outcome.results)
        self.assertTrue(any(contract.MISMATCH_PREFIX in note for note in outcome.notes),
                        outcome.notes)

    def test_removed_app_channel_is_pruned_without_event(self) -> None:
        both = self._app_task("app-store", "xiaomi")
        self.run_task(both, [html_response(self.APP_STORE_PAGE.format(v="2.9.0")),
                             html_response(self.XIAOMI_PAGE.format(v="2.9.0"))])
        only_ios = self._app_task("app-store")
        self.accept_contract(only_ios)
        outcome = self.run_task(only_ios,
                                [html_response(self.APP_STORE_PAGE.format(v="2.9.0"))])
        self.assertEqual(self.of_kind(outcome, "app_version"), [])
        stored = self.saved_baseline("app.versions")["objects"]
        self.assertNotIn("android/xiaomi", stored, "清单里没有的渠道要摘掉基线键")
        self.assertIn("ios/app-store", stored)
        self.assertTrue(any("摘除" in note for note in outcome.notes), outcome.notes)

    def test_removed_desktop_feed_is_pruned_without_event(self) -> None:
        task = config.task("harness.desktop")
        task["feeds"] = (("win-x64", "stable", DesktopCompareTests.URL_A),
                         ("win-x64", "nightly", DesktopCompareTests.URL_B))
        self.run_task(task, [html_response(self.FEED.format(v="1.0.0")),
                             html_response(self.FEED.format(v="1.0.0"))])
        task["feeds"] = (("win-x64", "stable", DesktopCompareTests.URL_A),)
        self.accept_contract(task)
        outcome = self.run_task(task, [html_response(self.FEED.format(v="1.0.0"))])
        self.assertEqual(self.of_kind(outcome, "desktop_release"), [])
        stored = self.saved_baseline("harness.desktop")["objects"]
        self.assertNotIn("win-x64/nightly", stored)
        self.assertIn("win-x64/stable", stored)


class AppCatalogDatePatternTests(CompareTestBase):
    """批次二：商店发布日期由清单里的 date_pattern 决定，新增商店不必改 Python。"""

    @staticmethod
    def _page(version: str) -> str:
        # 故意不写「更新时间」：内置的小米分支认不出，只有清单正则能取到日期。
        return ('<html><body><div style="float: left">版本号</div>'
                '<div style="float:right;">' + version + '</div>'
                '<div>发布日期：2026/12/13</div></body></html>')

    def test_catalog_date_pattern_is_used(self) -> None:
        task = config.task("app.versions")
        task["channels"] = tuple(dict(item, date_pattern=r"发布日期：[^0-9]*(\d{4}/\d{1,2}/\d{1,2})")
                                 for item in task["channels"]
                                 if item["channel"] == "xiaomi")
        self.run_task(task, [html_response(self._page("2.9.0"))])
        outcome = self.run_task(task, [html_response(self._page("2.10.0"))])
        signals = self.of_kind(outcome, "app_version")
        self.assertEqual(len(signals), 1, signals)
        self.assertEqual(signals[0]["released_at"], "2026-12-13")


class FingerprintModelSetTests(CompareTestBase):
    def _task(self, **api) -> dict:
        task = config.task("fingerprint.fp")
        task["api"] = dict(task["api"], **api)
        return task

    def _round(self, task: dict, request) -> compare.Outcome:
        """指纹探针：换掉 api_key 与 api.request 再跑一轮。"""
        with mock.patch.object(compare.api, "api_key", return_value="k"), \
             mock.patch.object(compare.api, "request", side_effect=request):
            return compare.compare_task(self.conn, task, data_dir=self.data_dir)

    def test_model_set_never_shrinks(self) -> None:
        """探不到某个模型不代表它下线；把它从集合里删掉等于永久漏监控。"""
        task = config.task("fingerprint.fp")

        def fake_request(path, **kwargs):
            model = (kwargs.get("payload") or {}).get("model")
            return {"system_fingerprint": "fp-1" if model == "deepseek-flash" else ""}

        self._round(task, fake_request)
        second = self._round(task, fake_request)
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertIn("deepseek-flash", stored["models"])
        self.assertIn("deepseek-v4-pro", stored["models"])
        self.assertGreaterEqual(second.count(compare.STATUS_FETCH_FAILED), 1)

    def test_legacy_alias_baseline_is_migrated(self) -> None:
        """旧基线里的 deepseek-chat / deepseek-reasoner 必须被剔除，不再继续探错模型。"""
        task = self._task(max_models=2, max_paid_requests_per_round=4, fallback_path="")
        baseline = compare.Baseline("fingerprint.fp", self.data_dir)
        baseline.put("models", ["deepseek-chat", "deepseek-reasoner"])
        baseline.put("probes", {"deepseek-chat": "old-chat", "deepseek-reasoner": "old-r"})
        baseline.save()
        calls: list[str] = []

        def fake_request(path, **kwargs):
            model = (kwargs.get("payload") or {}).get("model")
            calls.append(model)
            return {"system_fingerprint": "fp-" + str(model)}

        outcome = self._round(task, fake_request)
        self.assertEqual(set(calls), {"deepseek-flash", "deepseek-v4-pro"})
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(set(stored["models"]), {"deepseek-flash", "deepseek-v4-pro"})
        self.assertNotIn("deepseek-chat", stored["probes"])
        self.assertNotIn("deepseek-reasoner", stored["probes"])
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 0)

    def test_explicit_zero_budget_is_skipped_not_failed(self) -> None:
        """显式把探针上限配成 0 是「这轮不探」，不是故障：记跳过，不报假失败。"""
        task = self._task(max_models=0, max_paid_requests_per_round=0, fallback_path="")
        with mock.patch.object(compare.api, "api_key", return_value="k"), \
             mock.patch.object(compare.api, "request") as request:
            outcome = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        self.assertEqual(request.call_count, 0)
        self.assertEqual(outcome.count(compare.STATUS_FETCH_FAILED), 0)
        self.assertEqual(outcome.count(compare.STATUS_SKIPPED), 1)

    def test_round_probes_are_exposed_to_cycle_report(self) -> None:
        """F-15：每轮探到的指纹要带出来，供 run.py 写进 cycle_reports。

        只落到全量轮的证据文件里不够：稳定轮事后要能查「到底探到了什么」，
        否则「一直 unchanged」分不清是真没变还是根本没探到。
        """
        task = self._task(max_models=2, max_paid_requests_per_round=4, fallback_path="")

        def fake_request(path, **kwargs):
            model = (kwargs.get("payload") or {}).get("model")
            return {"system_fingerprint": "fp-" + str(model)}

        outcome = self._round(task, fake_request)
        self.assertEqual(
            outcome.observations["fingerprints"],
            {"deepseek-flash": "fp-deepseek-flash",
             "deepseek-v4-pro": "fp-deepseek-v4-pro"})


class FingerprintObserverTests(CompareTestBase):
    """多观测点：每把 key 各记各的基线，谁变了就按谁的值出事件。

    背景（2026-12-14）：别人的站 16:54–17:50 看到新指纹，我们这把 key 同一时段连探
    39 次全是旧值——单个观测点永远看不到别人所在的分组。
    """

    A = "key-a"
    B = "key-b"

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, {
            config.FINGERPRINT_OBSERVER_MODE_ENV: config.FINGERPRINT_OBSERVER_MODE_CONCURRENT})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _task(self) -> dict:
        task = config.task("fingerprint.fp")
        task["api"] = dict(task["api"], max_models=2, max_paid_requests_per_round=4,
                           fallback_path="")
        return task

    def _round(self, task: dict, values: dict[str, dict[str, str]],
               keys: dict[str, str] | None = None) -> compare.Outcome:
        """values: {key 值: {模型: 指纹}}；keys 里没有的观测点当作没配（D28 跳过）。"""
        envs = keys if keys is not None else {config.API_KEY_ENV: self.A,
                                              "DEEPSEEK_API_KEY_2": self.B}

        def fake_key(key_env=None):
            return envs.get(key_env or config.API_KEY_ENV, "")

        def fake_request(path, **kwargs):
            used = envs.get(kwargs.get("key_env") or config.API_KEY_ENV, "")
            table = values.get(used) or {}
            model = (kwargs.get("payload") or {}).get("model")
            return {"system_fingerprint": table.get(model, "")}

        with mock.patch.object(compare.api, "api_key", side_effect=fake_key), \
             mock.patch.object(compare.api, "request", side_effect=fake_request):
            return compare.compare_task(self.conn, task, data_dir=self.data_dir)

    def _both(self, flash: str, pro: str) -> dict[str, dict[str, str]]:
        return {self.A: {"deepseek-flash": flash, "deepseek-v4-pro": pro},
                self.B: {"deepseek-flash": flash, "deepseek-v4-pro": pro}}

    def test_observer_that_sees_change_wins(self) -> None:
        """B 看到新指纹、A 还是旧值：按 B 的值出事件，A 的旧值写进正文。"""
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        outcome = self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                             "deepseek-v4-pro": "fp-pro"},
                                    self.B: {"deepseek-flash": "fp-new",
                                             "deepseek-v4-pro": "fp-pro"}})
        signals = self.of_kind(outcome, "fingerprint_change")
        self.assertEqual(len(signals), 1, signals)
        signal = signals[0]
        self.assertEqual(signal["after"], "fp-new")
        self.assertEqual(signal["observer"], "B")
        self.assertIn("观测点 B 看到", signal["detail"])
        self.assertIn("观测点 A 未变", signal["detail"])
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(stored["probes"]["deepseek-flash"], "fp-new")
        self.assertEqual(stored["observers"]["B"]["deepseek-flash"], "fp-new")
        self.assertEqual(stored["observers"]["A"]["deepseek-flash"], "fp-old")

    def test_both_observers_change_gives_one_signal(self) -> None:
        """两个观测点同时换到同一个值：只出一条事件，不能报两遍。"""
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        outcome = self._round(task, self._both("fp-new", "fp-pro"))
        signals = self.of_kind(outcome, "fingerprint_change")
        self.assertEqual(len(signals), 1, signals)
        self.assertIn("观测点 A、B 都看到", signals[0]["detail"])
        self.assertEqual(signals[0]["observers"], ["A", "B"])

    def test_new_observer_first_probe_is_silent(self) -> None:
        """新观测点第一次探测只建自己的基线，不能冒出一条假变化。"""
        task = self._task()
        self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                    "deepseek-v4-pro": "fp-pro"}})
        outcome = self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                             "deepseek-v4-pro": "fp-pro"},
                                    self.B: {"deepseek-flash": "fp-other",
                                             "deepseek-v4-pro": "fp-pro"}})
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 0, outcome.signals)
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(stored["observers"]["B"]["deepseek-flash"], "fp-other")

    def test_single_key_deploy_has_no_note(self) -> None:
        """只配一把 key 是默认形态：不该每轮都写一句「观测点 B 没配」。"""
        task = self._task()
        outcome = self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                              "deepseek-v4-pro": "fp-pro"}},
                              keys={config.API_KEY_ENV: self.A})
        self.assertEqual([n for n in outcome.notes if "观测点" in n], [], outcome.notes)

    def test_observer_key_removed_marks_round_incomplete(self) -> None:
        """以前探过的观测点 key 被删掉：记 fp#B 失败，本轮不完整，不能静默掉监控。"""
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        outcome = self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                              "deepseek-v4-pro": "fp-pro"}},
                              keys={config.API_KEY_ENV: self.A})
        failed = [r.key for r in outcome.results if r.status == compare.STATUS_FETCH_FAILED]
        self.assertIn("fp#B", failed)
        self.assertFalse(outcome.complete)
        self.assertTrue(any("观测点 B" in note for note in outcome.notes), outcome.notes)

    def test_replaced_key_is_treated_as_new_observer(self) -> None:
        """同一 label 换了 key = 新观测点：首次探测不出假事件，但展示值和来源要立即更新。"""
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        self._round(task, {self.A: {"deepseek-flash": "fp-new",
                                    "deepseek-v4-pro": "fp-pro"},
                           self.B: {"deepseek-flash": "fp-old",
                                    "deepseek-v4-pro": "fp-pro"}})
        seeded = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(seeded["fp_origin"]["deepseek-flash"]["observer"], "A")

        keys = {config.API_KEY_ENV: "key-a2", "DEEPSEEK_API_KEY_2": self.B}
        outcome = self._round(
            task,
            {"key-a2": {"deepseek-flash": "fp-newer", "deepseek-v4-pro": "fp-pro"},
             self.B: {"deepseek-flash": "fp-old", "deepseek-v4-pro": "fp-pro"}},
            keys=keys)
        self.assertEqual(self.of_kind(outcome, "fingerprint_change"), [], outcome.signals)
        self.assertTrue(any("API key 已更换" in note for note in outcome.notes), outcome.notes)
        saved = self.saved_baseline("fingerprint.fp")
        stored = saved["objects"]
        self.assertEqual(stored["observers"]["A"]["deepseek-flash"], "fp-newer")
        self.assertEqual(stored["observers"]["B"]["deepseek-flash"], "fp-old")
        self.assertEqual(stored["probes"]["deepseek-flash"], "fp-newer")
        self.assertEqual(stored["fp_origin"]["deepseek-flash"]["observer"], "A")
        self.assertEqual(outcome.observations["fingerprints"]["deepseek-flash"], "fp-newer")
        self.assertEqual(stored["observer_keys"]["A"], compare._fp_key_identity("key-a2"))
        self.assertNotIn("key-a2", json.dumps(saved))
        # 下一轮值不变：不能因为换了 key 再补出假事件。
        stable = self._round(
            task,
            {"key-a2": {"deepseek-flash": "fp-newer", "deepseek-v4-pro": "fp-pro"},
             self.B: {"deepseek-flash": "fp-old", "deepseek-v4-pro": "fp-pro"}},
            keys=keys)
        self.assertEqual(self.of_kind(stable, "fingerprint_change"), [], stable.signals)
        self.assertTrue(stable.complete, stable.notes)

    def test_rotated_key_probe_failure_clears_stale_display(self) -> None:
        """换 key 首轮新 key 没探到某个模型：旧 key 的展示值必须清掉，不能一直留在站点上。"""
        task = self._task()
        self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                    "deepseek-v4-pro": "fp-pro"}},
                    keys={config.API_KEY_ENV: self.A})
        outcome = self._round(
            task, {"key-a2": {"deepseek-flash": "fp-newer"}},
            keys={config.API_KEY_ENV: "key-a2"})
        self.assertEqual(self.of_kind(outcome, "fingerprint_change"), [], outcome.signals)
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(stored["probes"], {"deepseek-flash": "fp-newer"})
        self.assertEqual(stored["fp_origin"]["deepseek-flash"]["observer"], "A")
        self.assertNotIn("deepseek-v4-pro", stored["probes"])
        self.assertFalse(outcome.complete, "新 key 只探到 1/2 个模型，本轮必须标不完整")

    def test_duplicate_key_alias_does_not_swallow_active_observer_change(self) -> None:
        """A/B 共用同一把 key 时 B 只是别名，不能再拿 B 的旧基线把 A 的真变化吞掉。"""
        task = self._task()
        baseline = compare.Baseline("fingerprint.fp", self.data_dir)
        baseline.put("observers", {
            "A": {"deepseek-flash": "fp-old", "deepseek-v4-pro": "fp-pro"},
            "B": {"deepseek-flash": "fp-new", "deepseek-v4-pro": "fp-pro"},
        })
        baseline.put("probes", {"deepseek-flash": "fp-new", "deepseek-v4-pro": "fp-pro"})
        baseline.save()
        outcome = self._round(
            task,
            {self.A: {"deepseek-flash": "fp-new", "deepseek-v4-pro": "fp-pro"}},
            keys={config.API_KEY_ENV: self.A, "DEEPSEEK_API_KEY_2": self.A})
        signals = self.of_kind(outcome, "fingerprint_change")
        self.assertEqual(len(signals), 1, outcome.signals)
        self.assertEqual(signals[0]["observer"], "A")
        self.assertEqual(signals[0]["before"], "fp-old")
        self.assertEqual(signals[0]["after"], "fp-new")
        self.assertTrue(any("用的是同一把 key" in note for note in outcome.notes), outcome.notes)
        self.assertFalse(any("跟上" in note for note in outcome.notes), outcome.notes)
        self.assertTrue(outcome.complete, outcome.notes)

    def test_observer_keys_persist_only_irreversible_ids(self) -> None:
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        saved = self.saved_baseline("fingerprint.fp")
        keys = saved["objects"]["observer_keys"]
        self.assertEqual(keys["A"], compare._fp_key_identity(self.A))
        self.assertEqual(keys["B"], compare._fp_key_identity(self.B))
        self.assertNotIn(self.A, json.dumps(saved))
        self.assertNotIn(self.B, json.dumps(saved))

    def test_legacy_baseline_without_observer_keys_keeps_history(self) -> None:
        """升级前没有 observer_keys：第一次只补记身份，不清旧值、不出事件。"""
        task = self._task()
        baseline = compare.Baseline("fingerprint.fp", self.data_dir)
        baseline.put("observers", {"A": {"deepseek-flash": "fp-old",
                                         "deepseek-v4-pro": "fp-pro"}})
        baseline.save()
        outcome = self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                              "deepseek-v4-pro": "fp-pro"},
                                     self.B: {"deepseek-flash": "fp-other",
                                              "deepseek-v4-pro": "fp-pro"}})
        self.assertEqual(self.of_kind(outcome, "fingerprint_change"), [], outcome.signals)
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(stored["observers"]["A"]["deepseek-flash"], "fp-old")
        self.assertEqual(stored["observers"]["B"]["deepseek-flash"], "fp-other")
        self.assertEqual(stored["observer_keys"]["A"], compare._fp_key_identity(self.A))

    def test_observer_catching_up_is_not_reported_twice(self) -> None:
        """A 先看到新值（已报），B 下一轮才跟上同一个值：不再出第二条，只留备注。"""
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        first = self._round(task, {self.A: {"deepseek-flash": "fp-new",
                                            "deepseek-v4-pro": "fp-pro"},
                                   self.B: {"deepseek-flash": "fp-old",
                                            "deepseek-v4-pro": "fp-pro"}})
        self.assertEqual(len(self.of_kind(first, "fingerprint_change")), 1, first.signals)
        second = self._round(task, {self.A: {"deepseek-flash": "fp-new",
                                             "deepseek-v4-pro": "fp-pro"},
                                    self.B: {"deepseek-flash": "fp-new",
                                             "deepseek-v4-pro": "fp-pro"}})
        self.assertEqual(self.of_kind(second, "fingerprint_change"), [], second.signals)
        self.assertTrue(any("跟上" in note for note in second.notes), second.notes)
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(stored["observers"]["B"]["deepseek-flash"], "fp-new")

    def test_new_observer_first_probe_does_not_swallow_later_catch_up(self) -> None:
        """B 首次探测只建基线看到新值，A 下一轮跟上来时仍必须出事件（P1-1）。"""
        task = self._task()
        self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                    "deepseek-v4-pro": "fp-pro"}})
        second = self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                             "deepseek-v4-pro": "fp-pro"},
                                    self.B: {"deepseek-flash": "fp-new",
                                             "deepseek-v4-pro": "fp-pro"}})
        self.assertEqual(self.of_kind(second, "fingerprint_change"), [], second.signals)
        third = self._round(task, {self.A: {"deepseek-flash": "fp-new",
                                            "deepseek-v4-pro": "fp-pro"},
                                   self.B: {"deepseek-flash": "fp-new",
                                            "deepseek-v4-pro": "fp-pro"}})
        signals = self.of_kind(third, "fingerprint_change")
        self.assertEqual(len(signals), 1, third.signals)
        self.assertEqual(signals[0]["after"], "fp-new")
        self.assertEqual(signals[0]["observer"], "A")
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(stored["probes"]["deepseek-flash"], "fp-new")

    def test_rotated_key_display_update_does_not_swallow_later_catch_up(self) -> None:
        """换 key 首轮只更新展示值、未出事件；另一观测点随后跟上同一值仍须出事件。"""
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        first = self._round(task, {self.A: {"deepseek-flash": "fp-new",
                                            "deepseek-v4-pro": "fp-pro"},
                                   self.B: {"deepseek-flash": "fp-old",
                                            "deepseek-v4-pro": "fp-pro"}})
        self.assertEqual(len(self.of_kind(first, "fingerprint_change")), 1, first.signals)
        keys = {config.API_KEY_ENV: "key-a2", "DEEPSEEK_API_KEY_2": self.B}
        second = self._round(
            task,
            {"key-a2": {"deepseek-flash": "fp-newer", "deepseek-v4-pro": "fp-pro"},
             self.B: {"deepseek-flash": "fp-old", "deepseek-v4-pro": "fp-pro"}},
            keys=keys)
        self.assertEqual(self.of_kind(second, "fingerprint_change"), [], second.signals)
        self.assertEqual(self.saved_baseline("fingerprint.fp")["objects"]["probes"]
                         ["deepseek-flash"], "fp-newer")
        third = self._round(
            task,
            {"key-a2": {"deepseek-flash": "fp-newer", "deepseek-v4-pro": "fp-pro"},
             self.B: {"deepseek-flash": "fp-newer", "deepseek-v4-pro": "fp-pro"}},
            keys=keys)
        signals = self.of_kind(third, "fingerprint_change")
        self.assertEqual(len(signals), 1, third.signals)
        self.assertEqual(signals[0]["after"], "fp-newer")
        self.assertEqual(signals[0]["observer"], "B")

    def test_legacy_baseline_without_reported_still_reports_catch_up(self) -> None:
        """R3-1：旧基线没有 reported 时，不能把未上报的展示值当成已上报。"""
        task = self._task()
        baseline = compare.Baseline("fingerprint.fp", self.data_dir)
        baseline.put("observers", {
            "A": {"deepseek-flash": "fp-newer", "deepseek-v4-pro": "fp-pro"},
            "B": {"deepseek-flash": "fp-old", "deepseek-v4-pro": "fp-pro"},
        })
        baseline.put("probes", {"deepseek-flash": "fp-newer", "deepseek-v4-pro": "fp-pro"})
        baseline.save()
        outcome = self._round(task, {self.A: {"deepseek-flash": "fp-newer",
                                              "deepseek-v4-pro": "fp-pro"},
                                     self.B: {"deepseek-flash": "fp-newer",
                                              "deepseek-v4-pro": "fp-pro"}})
        signals = self.of_kind(outcome, "fingerprint_change")
        self.assertEqual(len(signals), 1, outcome.signals)
        self.assertEqual(signals[0]["observer"], "B")
        self.assertEqual(signals[0]["after"], "fp-newer")

    def test_observer_moving_to_a_third_value_is_reported(self) -> None:
        """B 后来变到的不是 A 已有的值：照常出事件，不能被「跟上」规则吞掉。"""
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        self._round(task, {self.A: {"deepseek-flash": "fp-new",
                                    "deepseek-v4-pro": "fp-pro"},
                           self.B: {"deepseek-flash": "fp-old",
                                    "deepseek-v4-pro": "fp-pro"}})
        third = self._round(task, {self.A: {"deepseek-flash": "fp-new",
                                            "deepseek-v4-pro": "fp-pro"},
                                   self.B: {"deepseek-flash": "fp-third",
                                            "deepseek-v4-pro": "fp-pro"}})
        signals = self.of_kind(third, "fingerprint_change")
        self.assertEqual(len(signals), 1, third.signals)
        self.assertEqual(signals[0]["after"], "fp-third")
        self.assertEqual(signals[0]["observer"], "B")

    def test_legacy_single_probe_baseline_migrates_silently(self) -> None:
        """部署当天：旧基线只有一份 probes，新观测点值与它不同也不能出事件。"""
        task = self._task()
        baseline = compare.Baseline("fingerprint.fp", self.data_dir)
        baseline.put("probes", {"deepseek-flash": "fp-old", "deepseek-v4-pro": "fp-pro"})
        baseline.save()
        outcome = self._round(task, {self.A: {"deepseek-flash": "fp-old",
                                             "deepseek-v4-pro": "fp-pro"},
                                    self.B: {"deepseek-flash": "fp-other",
                                             "deepseek-v4-pro": "fp-pro"}})
        self.assertEqual(outcome.count(compare.STATUS_CHANGED), 0, outcome.signals)
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(stored["observers"]["A"]["deepseek-flash"], "fp-old")

    def test_dead_observer_does_not_hide_the_other_change(self) -> None:
        """一把 key 探不到（限流 / 挂掉）要单独记失败，另一把看到的变化照样报。"""
        task = self._task()
        self._round(task, self._both("fp-old", "fp-pro"))
        outcome = self._round(task, {self.A: {},
                                    self.B: {"deepseek-flash": "fp-new",
                                             "deepseek-v4-pro": "fp-pro"}})
        signals = self.of_kind(outcome, "fingerprint_change")
        self.assertEqual(len(signals), 1, signals)
        self.assertEqual(signals[0]["after"], "fp-new")
        failed = [r.key for r in outcome.results if r.status == compare.STATUS_FETCH_FAILED]
        self.assertIn("fp#A", failed)

    def test_same_key_in_both_slots_probes_once(self) -> None:
        """两把 key 是同一个账号：只探一次，别把同一份结果花两遍钱。"""
        task = self._task()
        with mock.patch.object(compare.api, "api_key", return_value="same"), \
             mock.patch.object(compare.api, "request",
                               side_effect=lambda path, **kw: {
                                   "system_fingerprint": "fp-"
                                   + str((kw.get("payload") or {}).get("model"))}) as request:
            compare.compare_task(self.conn, task, data_dir=self.data_dir)
        self.assertEqual(request.call_count, 2, "两个模型各探一次就够")
        stored = self.saved_baseline("fingerprint.fp")["objects"]
        self.assertEqual(list(stored["observers"]), ["A"])


class FingerprintObserverModeTests(CompareTestBase):
    """观测点模式开关：auto 平时轮流、热窗并发；也能强制并发 / 强制轮流。"""

    A = "key-a"
    B = "key-b"

    def _task(self) -> dict:
        task = config.task("fingerprint.fp")
        task["api"] = dict(task["api"], max_models=2, max_paid_requests_per_round=4,
                           fallback_path="")
        return task

    def _round(self, task: dict, values: dict[str, dict[str, str]]):
        envs = {config.API_KEY_ENV: self.A, "DEEPSEEK_API_KEY_2": self.B}

        def fake_key(key_env=None):
            return envs.get(key_env or config.API_KEY_ENV, "")

        def fake_request(path, **kwargs):
            used = envs.get(kwargs.get("key_env") or config.API_KEY_ENV, "")
            table = values.get(used) or {}
            model = (kwargs.get("payload") or {}).get("model")
            return {"system_fingerprint": table.get(model, "")}

        with mock.patch.object(compare.api, "api_key", side_effect=fake_key), \
             mock.patch.object(compare.api, "request", side_effect=fake_request):
            return compare.compare_task(self.conn, task, data_dir=self.data_dir)

    def _both(self, flash: str) -> dict[str, dict[str, str]]:
        return {self.A: {"deepseek-flash": flash, "deepseek-v4-pro": "fp-pro"},
                self.B: {"deepseek-flash": flash, "deepseek-v4-pro": "fp-pro"}}

    def _seed(self, task: dict) -> None:
        with mock.patch.dict(os.environ, {
                config.FINGERPRINT_OBSERVER_MODE_ENV: config.FINGERPRINT_OBSERVER_MODE_CONCURRENT}):
            self._round(task, self._both("fp-old"))

    def test_auto_normal_round_rotates_one_observer_at_a_time(self) -> None:
        task = self._task()
        self._seed(task)
        with mock.patch.dict(os.environ, {config.FINGERPRINT_OBSERVER_MODE_ENV: ""}):
            first = self._round(task, self._both("fp-old"))
            second = self._round(task, self._both("fp-old"))
            third = self._round(task, self._both("fp-old"))
        self.assertEqual(set(first.observations["fingerprint_observers"]), {"A"})
        self.assertEqual(set(second.observations["fingerprint_observers"]), {"B"})
        self.assertEqual(set(third.observations["fingerprint_observers"]), {"A"})
        self.assertEqual(first.observations["fingerprint_observer_mode"], "rotate")

    def test_auto_hot_window_switches_to_concurrent(self) -> None:
        task = self._task()
        self._seed(task)
        store.state_set(self.conn, config.FINGERPRINT_HOT_UNTIL_KEY,
                        "2099-01-01T00:00:00+08:00")
        with mock.patch.dict(os.environ, {config.FINGERPRINT_OBSERVER_MODE_ENV: ""}):
            outcome = self._round(task, self._both("fp-old"))
        self.assertEqual(set(outcome.observations["fingerprint_observers"]), {"A", "B"})
        self.assertEqual(outcome.observations["fingerprint_observer_mode"], "concurrent")

    def test_manual_concurrent_always_all(self) -> None:
        task = self._task()
        self._seed(task)
        with mock.patch.dict(os.environ, {
                config.FINGERPRINT_OBSERVER_MODE_ENV: config.FINGERPRINT_OBSERVER_MODE_CONCURRENT}):
            outcome = self._round(task, self._both("fp-old"))
        self.assertEqual(set(outcome.observations["fingerprint_observers"]), {"A", "B"})

    def test_manual_rotate_ignores_hot_window(self) -> None:
        task = self._task()
        self._seed(task)
        store.state_set(self.conn, config.FINGERPRINT_HOT_UNTIL_KEY,
                        "2099-01-01T00:00:00+08:00")
        with mock.patch.dict(os.environ, {
                config.FINGERPRINT_OBSERVER_MODE_ENV: config.FINGERPRINT_OBSERVER_MODE_ROTATE}):
            outcome = self._round(task, self._both("fp-old"))
        self.assertEqual(set(outcome.observations["fingerprint_observers"]), {"A"})
        self.assertEqual(outcome.observations["fingerprint_observer_mode"], "rotate")

    def test_rotation_scales_with_three_observers(self) -> None:
        task = self._task()
        observers = ({"label": "A", "key_env": config.API_KEY_ENV},
                     {"label": "B", "key_env": "DEEPSEEK_API_KEY_2"},
                     {"label": "C", "key_env": "DEEPSEEK_API_KEY_3"})
        key_ids = {config.API_KEY_ENV: "key-a", "DEEPSEEK_API_KEY_2": "key-b",
                   "DEEPSEEK_API_KEY_3": "key-c"}
        with mock.patch.object(config, "FINGERPRINT_OBSERVERS", observers), \
             mock.patch.object(compare.api, "api_key",
                               side_effect=lambda k=None: key_ids.get(k or config.API_KEY_ENV, "")), \
             mock.patch.object(compare.api, "request",
                               side_effect=lambda path, **kw: {"system_fingerprint": "fp-old"}):
            seen = []
            for _ in range(3):
                outcome = compare.compare_task(self.conn, task, data_dir=self.data_dir)
                seen.append(set(outcome.observations["fingerprint_observers"]))
        self.assertEqual(seen, [{"A"}, {"B"}, {"C"}])

    def test_rotate_unpicked_observer_is_not_failure(self) -> None:
        """轮流模式里已配 key、只是这轮没轮到：不算失败，本轮仍完整。"""
        task = self._task()
        self._seed(task)
        with mock.patch.dict(os.environ, {
                config.FINGERPRINT_OBSERVER_MODE_ENV: config.FINGERPRINT_OBSERVER_MODE_ROTATE}):
            outcome = self._round(task, self._both("fp-old"))
        failed = [r.key for r in outcome.results if r.status == compare.STATUS_FETCH_FAILED]
        self.assertEqual(failed, [])
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual(set(outcome.observations["fingerprint_observers"]), {"A"})


class PageEvidenceTests(CompareTestBase):
    """页面证据：全量轮每页都写、轻量轮只写变化的，路径只由 URL 决定。

    证据库按「文件集合 + 每个文件 sha256」判版本，所以路径和字节都必须可重复：
    同一份内容重跑两次，必须得到同一个路径、同一串字节。
    """

    # 文档站 sitemap 里的英文路径会被映射成 /zh-cn 中文页，证据路径按真实抓取的 URL 算。
    PAGE_A_URL = "https://api-docs.deepseek.com/zh-cn/a/"
    PAGE_B_URL = "https://api-docs.deepseek.com/zh-cn/b/"
    # 能解析出运行时清单的主脚本：304 轮才能整体沿用上一版镜像清单、不报 #mirror。
    RUNTIME_MAP = 'i.u=e=>"static/"+e+"."+({100:"aaaa1111"})[e]+".js";'

    def _round(self, page_a: str = PAGE_A, page_b: str = PAGE_B) -> list:
        return [xml_response(SITEMAP), html_response(page_a), html_response(page_b)]

    def _base(self, page_url: str) -> str:
        return "docs.pages/pages/" + extract.sha256_hex(page_url.encode("utf-8"))[:8]

    def test_html_change_without_text_change_keeps_lightweight_json(self) -> None:
        """资源改名 / 结构变化（正文没变）的轻量轮也要留下新 .html + .json。

        只看正文节点哈希会漏掉这一轮：html_sha 与 ref_urls 明明变了却没有版本可查。
        """
        task = self.docs_task()
        self.run_task(task, self._round())
        changed_html = PAGE_A.replace(
            "</body>", '<link href="/static/site.9ab31f02.css" rel="stylesheet"></body>')
        self.assertEqual(extract.text_skeleton_sha(changed_html),
                         extract.text_skeleton_sha(PAGE_A),
                         "这个用例的前提是正文节点没变")
        files = evidence_files(self.run_task(task, self._round(page_a=changed_html)))
        base_a = self._base(self.PAGE_A_URL)
        self.assertIn(base_a + ".json", files)
        meta = json.loads(files[base_a + ".json"])
        self.assertEqual(meta["html_sha"], extract.sha256_hex(changed_html.encode()))
        self.assertTrue(any(url.endswith("site.9ab31f02.css") for url in meta["ref_urls"]),
                        meta["ref_urls"])
        # 原始 HTML 与 .json 成对出现：模型判读时要能读到原文，版本目录才完整。
        self.assertEqual(files[base_a + ".html"], changed_html.encode("utf-8"))
        # 没变化的另一页不写。
        self.assertNotIn(self._base(self.PAGE_B_URL) + ".json", files)

    def test_full_round_writes_every_page_and_is_byte_stable(self) -> None:
        task = self.docs_task()
        first = self.run_task(task, self._round())
        files = evidence_files(first)
        base_a, base_b = self._base(self.PAGE_A_URL), self._base(self.PAGE_B_URL)
        expected = [base_a + ".json", base_a + ".html", base_b + ".json", base_b + ".html"]
        self.assertEqual(sorted(files), sorted(expected))
        self.assertEqual(files[base_a + ".html"], PAGE_A.encode("utf-8"))
        meta = json.loads(files[base_a + ".json"])
        self.assertEqual(meta["url"], self.PAGE_A_URL)
        self.assertTrue(meta["html_sha"])
        self.assertEqual(meta["ref_urls"], sorted(meta["ref_urls"]))
        # 轻量轮：内容没变化就不写（不往 pending 里塞同样的正文）。
        self.assertEqual(evidence_files(self.run_task(task, self._round())), {})
        # 全量轮：即使内容没变，每页也要写，否则候选快照不完整。
        first_full = self.run_task(task, self._round(), full=True)
        self.assertEqual(evidence_files(first_full), files)
        # 同一份内容两次全量轮必须字节一致，否则永远判「有变化」。
        second_full = self.run_task(task, self._round(), full=True)
        self.assertEqual(evidence_files(first_full), evidence_files(second_full),
                         "同一份内容两次全量轮必须字节一致，否则永远判「有变化」")
        for path in evidence_files(first_full):
            self.assertNotIn("\\", path)
            self.assertNotIn(str(self.data_dir), path)
        # 304 轮：这一轮没重新拿到正文，什么都不写。
        not_modified = self.run_task(task, [xml_response(SITEMAP)] + self.etag_304("x", "y"))
        self.assertEqual(evidence_files(not_modified), {})

    def test_parse_failed_page_full_writes_json_only(self) -> None:
        """抓到了但是空响应：只能留 .json 说明解析失败，不能写一份空 .html。"""
        task = self.docs_task()
        self.run_task(task, self._round())
        files = evidence_files(self.run_task(task, self._round(page_a=""), full=True))
        base_a = self._base(self.PAGE_A_URL)
        self.assertNotIn(base_a + ".html", files, "解析失败不写空的正文")
        meta = json.loads(files[base_a + ".json"])
        self.assertTrue(meta["parse_failed"])
        self.assertTrue(meta["html_sha"])
        # 同一轮里正常的页面照常写原文：全量轮不能因为一页失败就缺文件。
        self.assertIn(self._base(self.PAGE_B_URL) + ".html", files)
        # 轻量轮解析失败不写证据（坏页不塞进 pending）。
        self.assertEqual(evidence_files(self.run_task(task, self._round(page_a=""))), {})


class AssetEvidenceTests(CompareTestBase):
    """chat / platform 的证据：page.html + manifest.json + banner.json + 资源字节。"""

    def test_asset_paths_are_stable_and_sanitized(self) -> None:
        task = config.task("chat.page")
        page = html_response(CHAT_PAGE.format(name="11111111"))
        script = FakeConn(body=b"var a=1;")
        # 全量轮：page.html / manifest.json / 资源字节都要写（候选快照要能整份比对）。
        first = self.run_task(task, [page, script], full=True)
        files = evidence_files(first)
        self.assertEqual(files["chat.page/page.html"], page.body)
        manifest = json.loads(files["chat.page/manifest.json"])
        self.assertEqual(manifest["page"], "https://chat.deepseek.com/")
        self.assertTrue(any(i["url"].endswith("main.11111111.js") for i in manifest["files"]))
        assets = [path for path in files if path.startswith("chat.page/assets/")]
        self.assertEqual(len(assets), 1, assets)
        self.assertRegex(assets[0], r"^chat\.page/assets/js/[0-9a-f]{10}-[A-Za-z0-9._-]+$")
        self.assertEqual(files[assets[0]], b"var a=1;")
        # 同一份内容重跑：路径与字节都必须一样（证据库按路径 + sha256 判版本）。
        self.assertEqual(evidence_files(self.run_task(task, [page, script], full=True)), files)

    def test_asset_evidence_path_sanitizes_unsafe_names(self) -> None:
        nasty = "https://chat.deepseek.com/static/js/main.a:b c.js?x=1&y=2"
        path = compare._asset_evidence_rel("chat.page", nasty, "script")
        self.assertRegex(path, r"^chat\.page/assets/js/[0-9a-f]{10}-main\.a_b_c\.js$")
        self.assertEqual(path, compare._asset_evidence_rel("chat.page", nasty, "script"))
        # 目录穿越 / 绝对路径这类片段也要被清洗，证据永远落在 assets 下面。
        unsafe = compare._asset_evidence_rel("chat.page", "https://x/../../etc/passwd", "other")
        self.assertRegex(unsafe, r"^chat\.page/assets/other/[0-9a-f]{10}-passwd$")
        asset = compare._asset_evidence_rel("chat.page", "https://x/a/b/", "image")
        self.assertRegex(asset, r"^chat\.page/assets/image/[0-9a-f]{10}-asset$")

    def test_platform_banner_evidence_is_normalized(self) -> None:
        task = config.task("platform.page")
        page = html_response(PLATFORM_PAGE)
        main = FakeConn(body=PageEvidenceTests.RUNTIME_MAP.encode())
        chunk = FakeConn(body=b"var c=1;")
        self.run_task(task, [page, main, chunk, json_response(banner_payload(["公告一"]))])
        # 轻量轮公告真的增删才写；没变化的轮次不写（否则一天 288 份同样的文件）。
        changed = self.run_task(task, [
            page, main, json_response(banner_payload(["公告一", "公告二：额度调整"]))])
        self.assertIn("platform.page/banner.json", {b["path"] for b in changed.evidence_blobs})
        data = evidence_files(changed)["platform.page/banner.json"]
        self.assertEqual(json.loads(data),
                         {"banner": ["info|公告一", "info|公告二：额度调整"], "notice": []})
        # did 是每台机器随机生成、时间戳每轮都可能变：写进证据全量轮会永远判「有变化」。
        self.assertNotIn(b"did", data)
        self.assertNotIn(b"T00:", data)
        # 全量轮即使公告没变也要写，且同一份数据字节一致。
        full = self.run_task(task, [
            page, main, chunk, json_response(banner_payload(["公告一", "公告二：额度调整"]))],
            full=True)
        self.assertEqual(evidence_files(full)["platform.page/banner.json"], data)

    def test_steady_round_produces_no_evidence(self) -> None:
        """轻量轮零变化（304 或未给 ETag 的 200）不能往 pending 里写任何文件。"""
        chat, platform = CHAT_PAGE, PLATFORM_PAGE
        runtime = PageEvidenceTests.RUNTIME_MAP.encode()
        not_modified = [lambda: FakeConn(status=304, headers={"ETag": '"p"'}),
                        lambda: FakeConn(status=304, headers={"ETag": '"j"'})]

        def chat_304():
            task = config.task("chat.page")
            first = self.run_task(task, [html_response(chat.format(name="11111111")),
                                         FakeConn(body=runtime), FakeConn(body=b"var c=1;")])
            self.assertTrue(first.complete, first.notes)
            return task, [make() for make in not_modified]

        def chat_200():
            task = config.task("chat.page")
            build = lambda: [html_response(chat.format(name="11111111")),
                             FakeConn(body=b"var a=1;")]
            self.run_task(task, build())
            return task, build()

        def platform_304():
            task = config.task("platform.page")
            banner = lambda: json_response(banner_payload(["公告一"]))
            self.run_task(task, [html_response(platform), FakeConn(body=runtime),
                                 FakeConn(body=b"var c=1;"), banner()])
            return task, [make() for make in not_modified] + [banner()]

        for label, prepare in (("chat 304", chat_304), ("chat 200", chat_200),
                               ("platform 304", platform_304)):
            with self.subTest(case=label):
                self.reset_state()
                task, responses = prepare()
                steady = self.run_task(task, responses)
                self.assertTrue(steady.complete, steady.notes)
                self.assertEqual(steady.signals, [])
                self.assertEqual(evidence_files(steady), {}, "零变化轮不该往 pending 里写任何文件")
                self.assertNotIn("chat.page/page.html", evidence_files(steady),
                                 "304 轮没重新拿到正文，绝不能写 page.html")

    def test_changed_asset_is_still_written_in_light_round(self) -> None:
        task = config.task("chat.page")
        page = html_response(CHAT_PAGE.format(name="11111111"))
        self.run_task(task, [page, FakeConn(body=b"var a=1;")])
        changed = self.run_task(task, [page, FakeConn(body=b"var a=2;")])
        paths = evidence_files(changed)
        self.assertTrue([path for path in paths if path.endswith("main.11111111.js")], paths)

    def test_banner_not_fetched_means_no_file(self) -> None:
        task = config.task("chat.page")
        outcome = self.run_task(task, [html_response(CHAT_PAGE.format(name="11111111")),
                                       FakeConn(body=b"var a=1;")])
        self.assertNotIn("chat.page/banner.json", evidence_files(outcome))


class AppVersionTests(unittest.TestCase):
    def test_extract_app_version(self) -> None:
        channels = {c["channel"]: c for c in config.task("app.versions")["channels"]}
        ios = '<meta name="version" content="2646.1.0-external"><span>版本 2.10.0</span>'
        tencent = ('<script id="aegis" src="//static.pc.yyb.qq.com/yybpcclient/'
                   'aegis.1.35.26.min.js"></script>'
                   '<span class="AppInfo_version__0KNZh">V<!-- -->2.10.0</span>')
        xiaomi = '<div style="float: left">版本号</div><div style="float:right;">2.10.0</div>'
        # 应用宝渠道 2026-12-13 起暂停；保留解析模式用例，恢复渠道时直接复用。
        tencent_pattern = (
            r"AppInfo_version[^>]*>\s*V?(?:<!--\s*-->)?\s*(\d+\.\d+(?:\.\d+)?)")
        cases = [
            ("app-store", ios, channels["app-store"]["version_pattern"], "2.10.0"),
            ("tencent", tencent, tencent_pattern, "2.10.0"),
            ("xiaomi", xiaomi, channels["xiaomi"]["version_pattern"], "2.10.0"),
            ("通用路径忽略页面构建版本", '<meta name="version" content="2646.1.0-external">', "", ""),
            ("无捕获组正则退化为整段匹配", "版本 2.10.0",
             r"版本\s*\d+\.\d+\.\d+", "版本 2.10.0"),
        ]
        for label, html, pattern, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(compare.extract_app_version(html, pattern), expected)


class ReleaseNoteTests(CompareTestBase):
    """A1：GitHub release 的 body 要解析成站点认的更新日志（release_note.blocks）。"""

    BASE = [{"tag_name": "dsh-v0.2.2", "published_at": "2026-11-01T00:00:00Z"}]
    NEW = {"tag_name": "dsh-v0.3.0", "published_at": "2026-12-01T00:00:00Z"}
    BODY = ('<h2 id="v0-3-0">0.3.0 · 中文</h2>'
            '<h3 id="zh-new">新功能</h3><ul><li>支持更长的上下文</li></ul>'
            '<h3 id="zh-fix">修复</h3><p>修复了登录偶发失败的问题。</p>'
            '<h3 id="en-v0-3-0">New Features</h3><ul><li>English only</li></ul>')

    def _round(self, releases: list) -> compare.Outcome:
        return self.run_task(config.task("harness.release"), [json_response(releases)])

    def test_body_is_parsed_into_release_note_blocks(self) -> None:
        self._round(self.BASE)
        outcome = self._round(self.BASE + [dict(self.NEW, body=self.BODY)])
        signal = [s for s in outcome.signals if s.get("kind") == "release"][0]
        self.assertEqual(signal["tag"], "dsh-v0.3.0")
        self.assertEqual(signal["release_note"]["blocks"], [
            {"type": "heading", "text": "新功能"},
            {"type": "bullet", "text": "支持更长的上下文"},
            {"type": "heading", "text": "修复"},
            {"type": "paragraph", "text": "修复了登录偶发失败的问题。"},
        ])
        self.assertNotIn("English only", json.dumps(signal, ensure_ascii=False),
                         "英文区不能混进中文更新日志")

    def test_empty_body_still_emits_release_and_records_awaiting(self) -> None:
        self._round(self.BASE)
        outcome = self._round(self.BASE + [dict(self.NEW, body="")])
        signal = [s for s in outcome.signals if s.get("kind") == "release"][0]
        self.assertNotIn("release_note", signal, "没有说明时不能造空的更新日志")
        self.assertTrue(outcome.complete, outcome.notes)
        baseline = compare.Baseline("harness.release", self.data_dir).load()
        self.assertIn("dsh-v0.3.0", baseline.meta.get("awaiting_notes") or {})

    def test_backfilled_notes_are_reported_as_signal_for_same_tag(self) -> None:
        self._round(self.BASE)
        self._round(self.BASE + [dict(self.NEW, body="")])
        filled = self._round(self.BASE + [dict(self.NEW, body=self.BODY)])
        # 说明补上后补一条同 tag 信号：run.py 据此回填旧事件（D2），不新建同版本事件。
        signals = [s for s in filled.signals if s.get("kind") == "release"]
        self.assertEqual(len(signals), 1, filled.signals)
        self.assertEqual(signals[0]["tag"], "dsh-v0.3.0")
        self.assertEqual(signals[0]["release_note"]["blocks"][0],
                         {"type": "heading", "text": "新功能"})
        baseline = compare.Baseline("harness.release", self.data_dir).load()
        self.assertNotIn("dsh-v0.3.0", baseline.meta.get("awaiting_notes") or {})


class NpmFullMetadataTests(CompareTestBase):
    """A2：全量元数据里出现新版本也要报，不能只看 dist-tags。"""

    TAGS = {"latest": "1.0.0"}

    def _meta(self, versions: list, times: dict | None = None) -> dict:
        return {"time": times or {version: "2026-01-01T00:00:00Z" for version in versions},
                "versions": {version: {} for version in versions}}

    def _round(self, meta: dict) -> compare.Outcome:
        return self.run_task(config.task("harness.npm"),
                             [json_response(self.TAGS), json_response(meta)], full=True)

    def test_full_metadata_change_reports_release(self) -> None:
        cases = [
            ("新增版本", self._meta(["1.0.0", "0.2.2-rc.6"]), "0.2.2-rc.6", True),
            ("版本被重新发布", {"time": {"1.0.0": "2026-02-02T00:00:00Z"},
                                "versions": {"1.0.0": {}}}, "被改动", False),
        ]
        for label, meta, expected_detail, exactly_one in cases:
            with self.subTest(case=label):
                self.reset_state()
                self._round(self._meta(["1.0.0"]))
                outcome = self._round(meta)
                signals = [s for s in outcome.signals if s.get("kind") == "release"]
                if exactly_one:
                    self.assertEqual(len(signals), 1)
                    self.assertIn(expected_detail, signals[0]["detail"])
                else:
                    self.assertTrue(any(expected_detail in s["detail"] for s in signals), signals)

    def test_first_full_round_only_builds_baseline(self) -> None:
        outcome = self._round(self._meta(["1.0.0"]))
        self.assertEqual(outcome.signals, [])
        baseline = compare.Baseline("harness.npm", self.data_dir).load()
        self.assertEqual(baseline.get("npm_versions"), ["1.0.0"])

    def test_dist_tag_version_is_not_reported_again_by_full_metadata(self) -> None:
        """dist-tags 已经报过的版本，全量元数据到点再看到它不能重复出一条事件。

        2026-12-12 0.3.0-rc.1 就是两条：20:04 dist-tags 档一条、20:09 全量档
        又一条，网页 / RSS / 邮件全重复（QQ 按版本号去重只发了一张卡）。
        """
        self._round(self._meta(["1.0.0"]))
        tag_round = self.run_task(
            config.task("harness.npm"),
            [json_response({"latest": "1.0.0", "next": "1.0.1"})])
        self.assertEqual(len(self.of_kind(tag_round, "release")), 1, tag_round.signals)
        full_round = self.run_task(
            config.task("harness.npm"),
            [json_response({"latest": "1.0.0", "next": "1.0.1"}),
             json_response(self._meta(["1.0.0", "1.0.1"]))], full=True)
        details = [signal["detail"] for signal in self.of_kind(full_round, "release")]
        self.assertFalse(any("出现新版本" in detail for detail in details), details)
        baseline = compare.Baseline("harness.npm", self.data_dir).load()
        self.assertIn("1.0.1", baseline.get("npm_reported") or {})

    def test_metadata_timestamps_are_not_reported_as_republished(self) -> None:
        """注册表的 created / modified 是包的元数据时间，不是版本被重新发布。"""
        base = {"1.0.0": "2026-01-01T00:00:00Z", "created": "2025-12-01T00:00:00Z",
                "modified": "2026-01-01T00:00:00Z"}
        self._round(self._meta(["1.0.0"], times=base))
        bumped = dict(base, modified="2026-02-02T00:00:00Z")
        outcome = self._round(self._meta(["1.0.0"], times=bumped))
        self.assertEqual(self.of_kind(outcome, "release"), [], outcome.signals)

    def test_dist_tags_fetch_error_is_fetch_failed_not_parse_failed(self) -> None:
        """dist-tags 超时 / 5xx 是抓取失败，不能冒到通用 except 被写成解析失败。"""
        outcome = self.run_task(config.task("harness.npm"),
                                [fetchmod.FetchError("https://registry.npmjs.org/x", "超时")])
        statuses = [result.status for result in outcome.results if result.key == "npm"]
        self.assertEqual(statuses, [compare.STATUS_FETCH_FAILED])

    def test_dist_tags_parse_error_stays_parse_failed(self) -> None:
        """正文坏了（不是 JSON / 顶层不是对象）本来就该记解析失败，别被当成抓取失败。"""
        outcome = self.run_task(
            config.task("harness.npm"),
            [fetchmod.ParseError("https://registry.npmjs.org/x", "Content-Type 不是 JSON")])
        statuses = [result.status for result in outcome.results if result.key == "npm"]
        self.assertEqual(statuses, [compare.STATUS_PARSE_FAILED])

    def test_empty_dist_tags_does_not_clear_baseline(self) -> None:
        """一次 200 空对象不能清基线：否则下一轮真实 tag 会被当成首次运行吞掉。"""
        task = config.task("harness.npm")
        self.run_task(task, [json_response({"latest": "1.0.0"})])
        empty = self.run_task(task, [json_response({})])
        self.assertEqual([result.status for result in empty.results if result.key == "npm"],
                         [compare.STATUS_PARSE_FAILED])
        baseline = compare.Baseline("harness.npm", self.data_dir).load()
        self.assertEqual(baseline.get("npm_tags"), {"latest": "1.0.0"})

        changed = self.run_task(task, [
            json_response({"latest": "1.0.1"}),
            json_response(self._meta(["1.0.0", "1.0.1"]))])
        details = [signal["detail"] for signal in self.of_kind(changed, "release")]
        self.assertIn("npm latest → 1.0.1", details)

    def _prime(self, tags: dict) -> None:
        """先跑一轮全量建基线：顺带把全量档的节流时间设上，后续轻量轮不再抓全量。"""
        versions = sorted(set(tags.values()))
        self.run_task(config.task("harness.npm"),
                      [json_response(tags), json_response(self._meta(versions))], full=True)

    def test_tag_following_a_reported_version_is_not_a_new_event(self) -> None:
        """标签跟随同一版本号不算新发布：next 先到、latest 后到是同一件事。

        2026-12-14 latest 跟到 0.3.0-rc.1，这个版本 12-12 已由 next 报过，
        结果又推了一条重复的三级事件。
        """
        task = config.task("harness.npm")
        self._prime({"latest": "1.0.0", "next": "1.0.0"})
        first = self.run_task(task, [json_response({"latest": "1.0.0", "next": "1.0.1"})])
        self.assertEqual([s["detail"] for s in self.of_kind(first, "release")],
                         ["npm next → 1.0.1"])
        follow = self.run_task(task, [json_response({"latest": "1.0.1", "next": "1.0.1"})])
        self.assertEqual(self.of_kind(follow, "release"), [])
        baseline = compare.Baseline("harness.npm", self.data_dir).load()
        self.assertEqual(baseline.get("npm_tags"),
                         {"latest": "1.0.1", "next": "1.0.1"})

    def test_true_version_change_is_still_reported(self) -> None:
        """去重只挡同一版本号，latest 真换到别的版本照常报。"""
        task = config.task("harness.npm")
        self._prime({"latest": "1.0.0"})
        self.run_task(task, [json_response({"latest": "1.0.1"})])
        changed = self.run_task(task, [json_response({"latest": "1.0.2"})])
        self.assertEqual([s["detail"] for s in self.of_kind(changed, "release")],
                         ["npm latest → 1.0.2"])

    def test_same_version_across_tags_collapses_into_one_signal(self) -> None:
        """同一轮里 latest 与 next 一起切到同一版本：一条信号列出全部标签。"""
        task = config.task("harness.npm")
        self._prime({"latest": "1.0.0", "next": "1.0.0"})
        merged = self.run_task(task, [json_response({"latest": "1.0.1", "next": "1.0.1"})])
        signals = self.of_kind(merged, "release")
        self.assertEqual(len(signals), 1, signals)
        self.assertEqual(signals[0]["detail"], "npm latest、next → 1.0.1")
        self.assertEqual(signals[0]["version"], "1.0.1")

    def test_full_metadata_version_is_not_reported_again_by_tag_follow(self) -> None:
        """全量档先发现的新版本，dist-tags 随后跟到同一版本不能再报（与反方向对称）。"""
        task = config.task("harness.npm")
        self._prime({"latest": "1.0.0"})
        found = self.run_task(task, [json_response({"latest": "1.0.0"}),
                                     json_response(self._meta(["1.0.0", "0.2.2-rc.6"]))],
                              full=True)
        self.assertTrue(any("0.2.2-rc.6" in s["detail"]
                            for s in self.of_kind(found, "release")), found.signals)
        follow = self.run_task(task, [json_response({"latest": "0.2.2-rc.6"}),
                                      json_response(self._meta(["1.0.0", "0.2.2-rc.6"]))],
                               full=True)
        self.assertEqual(self.of_kind(follow, "release"), [])


class PageAssetContentTests(CompareTestBase):
    """A3：文件名不变、内容变了也要报（D0-1）；只抓第一方 js/css，最多 _MAX_VERIFY_FILES 个。

    内容变了还得说清用户看到什么变了：脚本比中文文案、样式比 CSS 规则（D0-2）。
    """

    SITEMAP = '<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>'
    JS = "https://api-docs.deepseek.com/zh-cn/assets/js/main.11111111.js"
    CSS = "https://api-docs.deepseek.com/zh-cn/assets/css/main.11111111.css"
    EXTRA = "https://api-docs.deepseek.com/zh-cn/assets/js/extra.22222222.js"
    CHUNK_OLD = "https://api-docs.deepseek.com/zh-cn/assets/js/chunk.11111111.js"
    CHUNK_NEW = "https://api-docs.deepseek.com/zh-cn/assets/js/chunk.22222222.js"

    def _seed(self, task: dict) -> compare.Outcome:
        """两轮把基线铺到「页面 + 主脚本内容」：第二轮才第一次抓到脚本字节。"""
        self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page())])
        return self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page()),
                                    FakeConn(body=b"var a=1;", headers={"ETag": '"js"'})])

    def _page(self, extra: str = "") -> str:
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                '<script src="' + self.JS + '"></script>' + extra + '</body></html>')

    def _css_page(self) -> str:
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                '<link rel="stylesheet" href="' + self.CSS + '"></body></html>')

    def _refs_page(self, *urls: str) -> str:
        scripts = "".join('<script src="' + url + '"></script>' for url in urls)
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                + scripts + '</body></html>')

    def _seed_two_assets(self, task: dict, *urls: str) -> None:
        page = self._refs_page(*urls)
        self.run_task(task, [xml_response(self.SITEMAP), html_response(page)])
        order = sorted(urls)
        self.run_task(task, [xml_response(self.SITEMAP), html_response(page),
                             *[FakeConn(body=("var v=" + str(index) + ";").encode())
                               for index, _url in enumerate(order)]])

    def test_ref_added_still_checks_preserved_asset_content(self) -> None:
        """轻量轮新增资源时，保留的第一方资源内容变了也必须产出变化事实。"""
        task = self.docs_task()
        self._seed_two_assets(task, self.JS)
        page_url = "https://api-docs.deepseek.com/zh-cn/a/"
        outcome = self.run_task(task, [
            xml_response(self.SITEMAP),
            html_response(self._refs_page(self.JS, self.EXTRA)),
            FakeConn(body=b"var a=2;"),
        ])
        changes = [s for s in self.facts(outcome, "change") if s.get("asset") == self.JS]
        added = [s for s in self.facts(outcome, "add") if s.get("asset") == self.EXTRA]
        self.assertEqual(len(changes), 1, outcome.signals)
        self.assertEqual(changes[0]["page"], page_url)
        self.assertEqual(len(added), 1, outcome.signals)
        self.assertTrue(outcome.complete, outcome.notes)
        record = compare.Baseline("docs.pages", self.data_dir).load().meta["asset_content"][self.JS]
        self.assertEqual(record["sha"], extract.sha256_hex(b"var a=2;"))

    def test_ref_removed_still_checks_preserved_asset_content(self) -> None:
        """轻量轮删除资源时，保留的第一方资源内容变了也必须产出变化事实。"""
        task = self.docs_task()
        self._seed_two_assets(task, self.JS, self.EXTRA)
        outcome = self.run_task(task, [
            xml_response(self.SITEMAP),
            html_response(self._refs_page(self.JS)),
            FakeConn(body=b"var a=2;"),
        ])
        changes = [s for s in self.facts(outcome, "change") if s.get("asset") == self.JS]
        removed = [s for s in self.facts(outcome, "remove") if s.get("asset") == self.EXTRA]
        self.assertEqual(len(changes), 1, outcome.signals)
        self.assertEqual(len(removed), 1, outcome.signals)
        self.assertTrue(outcome.complete, outcome.notes)

    def test_pure_rebuild_checks_preserved_asset_without_false_change(self) -> None:
        """纯重建改配对时保留资源仍核对，但内容未变不能多出假变化事件。"""
        task = self.docs_task()
        self._seed_two_assets(task, self.JS, self.CHUNK_OLD)
        outcome = self.run_task(task, [
            xml_response(self.SITEMAP),
            html_response(self._refs_page(self.JS, self.CHUNK_NEW)),
            FakeConn(body=b"var v=1;"),
            FakeConn(body=b"var v=0;"),
        ])
        self.assertEqual(self.facts(outcome, "change"), [], outcome.signals)
        self.assertEqual(self.facts(outcome, "add"), [], outcome.signals)
        self.assertEqual(self.facts(outcome, "remove"), [], outcome.signals)
        renames = self.facts(outcome, "rename")
        self.assertEqual(len(renames), 1, outcome.signals)
        self.assertTrue(renames[0].get("rebuild"), outcome.signals)
        self.assertTrue(outcome.complete, outcome.notes)

    def test_shared_preserved_asset_reported_once_across_pages(self) -> None:
        """两个页面同时改引用且共用保留资源：同一文件的真实变化只报一条。"""
        task = self.docs_task()
        seed_page = self._refs_page(self.JS)
        self.run_task(task, [xml_response(SITEMAP), html_response(seed_page),
                             html_response(seed_page)])
        self.run_task(task, [xml_response(SITEMAP), html_response(seed_page),
                             FakeConn(body=b"var a=1;"), html_response(seed_page)])
        outcome = self.run_task(task, [
            xml_response(SITEMAP),
            html_response(self._refs_page(self.JS, self.EXTRA)),
            FakeConn(body=b"var a=2;"),
            html_response(self._refs_page(self.JS, self.EXTRA)),
        ])
        changes = [s for s in self.facts(outcome, "change") if s.get("asset") == self.JS]
        added = [s for s in self.facts(outcome, "add") if s.get("asset") == self.EXTRA]
        self.assertEqual(len(changes), 1, outcome.signals)
        self.assertEqual(len(added), 1, outcome.signals)
        self.assertTrue(outcome.complete, outcome.notes)

    def test_max_assets_truncation_marks_round_incomplete(self) -> None:
        """max_assets 让本轮只核对一部分前端文件：必须记 truncated、本轮不完整（D24）。"""
        task = self.docs_task()
        task["max_assets"] = 1
        page = self._refs_page(self.JS, self.EXTRA)
        self.run_task(task, [xml_response(self.SITEMAP), html_response(page)])
        outcome = self.run_task(task, [xml_response(self.SITEMAP), html_response(page),
                                       FakeConn(body=b"var a=1;")])
        self.assertFalse(outcome.complete, outcome.notes)
        truncated = [result for result in outcome.results
                     if result.status == compare.STATUS_TRUNCATED]
        self.assertEqual([result.key for result in truncated],
                         ["https://api-docs.deepseek.com/zh-cn/a/#assets"])
        self.assertTrue(any("只核对前 1 个" in note for note in outcome.notes), outcome.notes)

    def test_same_filename_content_change_produces_signal(self) -> None:
        """文件名不变、内容变了也要报（D0-1）：报的是一条文件变化事实。"""
        task = self.docs_task()
        seeded = self._seed(task)
        self.assertTrue(seeded.complete, seeded.notes)
        self.assertEqual(self.of_kind(seeded, "file_change"), [], "第一次抓到内容只建基线，不报变化")
        changed = self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page()),
                                       FakeConn(body=b"var a=2;")])
        facts = [s for s in changed.signals if s.get("kind") == "file_change"]
        self.assertEqual(len(facts), 1, changed.signals)
        self.assertEqual(facts[0]["asset"], self.JS)
        self.assertEqual(facts[0]["action"], "change")
        self.assertEqual(facts[0]["before_sha"], extract.sha256_hex(b"var a=1;"))
        self.assertEqual(facts[0]["after_sha"], extract.sha256_hex(b"var a=2;"))
        self.assertTrue(facts[0]["path"].endswith("main.11111111.js"), facts[0]["path"])
        # 新版原文必须留档：模型判读时要能直接读到变了什么。
        self.assertTrue(any(blob["path"].startswith("docs.pages/assets/js/")
                            for blob in changed.evidence_blobs), changed.evidence_blobs)
        self.assertTrue(any(blob["data"] == b"var a=2;"
                            for blob in changed.evidence_blobs), changed.evidence_blobs)

    def test_304_page_still_checks_assets_and_304_asset_is_not_downloaded(self) -> None:
        task = self.docs_task()
        self._seed(task)
        seen: list = []
        order = [xml_response(self.SITEMAP), FakeConn(status=304, headers={"ETag": '"page"'}),
                 FakeConn(status=304, headers={"ETag": '"js"'})]

        def fake_fetch(url, **kwargs):
            seen.append((url, dict(kwargs)))
            item = order.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_json", side_effect=fake_fetch):
            outcome = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual(outcome.signals, [])
        asset_calls = [(url, kwargs) for url, kwargs in seen if url == self.JS]
        self.assertEqual(len(asset_calls), 1, "同一个文件一轮只能抓一次")
        self.assertEqual(asset_calls[0][1].get("extra_headers", {}).get("If-None-Match"),
                         '"js"', "必须发条件请求，304 才说明没变")

    def test_asset_fetch_failure_makes_round_incomplete(self) -> None:
        task = self.docs_task()
        self._seed(task)
        failed = self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page()),
                                      fetchmod.FetchError(self.JS, "timeout")])
        self.assertFalse(failed.complete, "前端文件没抓到，本轮就不许说「没变化」")
        self.assertGreaterEqual(failed.count(compare.STATUS_FETCH_FAILED), 1)
        baseline = compare.Baseline("docs.pages", self.data_dir).load()
        record = (baseline.meta.get("asset_content") or {}).get(self.JS) or {}
        self.assertEqual(record.get("sha"), extract.sha256_hex(b"var a=1;"),
                         "抓失败不能把基线覆盖成空")

    def test_more_than_limit_is_noted_and_only_limit_fetched(self) -> None:
        task = self.docs_task()
        count = compare._MAX_VERIFY_FILES + 1
        refs = ["https://api-docs.deepseek.com/zh-cn/assets/js/chunk"
                + str(index) + ".js" for index in range(count)]
        page = ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                + "".join('<script src="' + ref + '"></script>' for ref in refs)
                + "</body></html>")
        self.run_task(task, [xml_response(self.SITEMAP), html_response(page)])
        seen: list = []
        order = [xml_response(self.SITEMAP), html_response(page)]

        def fake_fetch(url, **kwargs):
            seen.append(url)
            if order:
                item = order.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item
            return FakeConn(body=b"var a=1;")

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_json", side_effect=fake_fetch):
            outcome = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        self.assertEqual(len(seen) - 2, compare._MAX_VERIFY_FILES,
                         "单页最多抓 _MAX_VERIFY_FILES 个前端文件")
        self.assertTrue(any("只核对前 " + str(compare._MAX_VERIFY_FILES) + " 个" in note
                            for note in outcome.notes), outcome.notes)
        self.assertFalse(outcome.complete, "超过核对上限必须标不完整（D24）")
        self.assertIn(compare.STATUS_TRUNCATED, [result.status for result in outcome.results])

    def test_skipped_assets_produce_no_signal(self) -> None:
        """第三方脚本不归我们监控；max_assets=0 是明确不抓资源。两者都不算失败。

        max_assets=0 时语言包也一起不抓（语言包也是资源），所以这里不该出现
        「语言包未核对」的缺口：资源侧必须没有任何失败 / 截断项，覆盖率也要满。
        """
        docs_page = ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                     '<script src="https://cdn.example.com/analytics.js"></script>'
                     '</body></html>')
        harness_page = ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                        '<script src="https://www.deepseek.com/harness/assets/main.js">'
                        '</script></body></html>')

        def docs_round():
            return self.docs_task(), [xml_response(self.SITEMAP), html_response(docs_page)]

        def harness_round():
            task = config.task("harness.page")
            task["max_assets"] = 0
            return task, [html_response(harness_page)]

        def incomplete(outcome) -> list:
            return [(r.key, r.status) for r in outcome.results
                    if r.status in compare.INCOMPLETE_STATUSES]

        # harness.page 开着语言包核对，但 max_assets=0 时它跟着资源一起跳过。
        for label, prepare, expected_gap in (
                ("第三方脚本不抓", docs_round, []),
                ("max_assets=0 不抓资源", harness_round, [])):
            with self.subTest(case=label):
                self.reset_state()
                first_task, first_responses = prepare()
                first = self.run_task(first_task, first_responses)
                self.assertEqual(incomplete(first), expected_gap, first.notes)
                self.assertEqual(first.complete, not expected_gap, first.notes)
                self.assertEqual(first.signals, [])
                # 首轮基线必须真的落盘；只断言 complete/signals 的话，
                # Baseline.save 空操作也会让第二轮重新「首次建基线」而继续绿。
                baseline_file = self.data_dir / "baseline" / (first_task["id"] + ".json")
                self.assertTrue(baseline_file.is_file(), "首轮基线没有落盘，第二轮会被当成首次运行")
                task, responses = prepare()
                outcome = self.run_task(task, responses)
                self.assertEqual(incomplete(outcome), expected_gap, outcome.notes)
                self.assertEqual(outcome.signals, [])

    def test_seed_fetch_failure_makes_round_incomplete(self) -> None:
        """补事实抓不到：按抓取失败语义让本轮不完整，不能当成「没变化」。"""
        task = self.docs_task()
        self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page())])
        self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page()),
                             FakeConn(body='t("旧提示")'.encode())])
        path = self.data_dir / "baseline" / "docs.pages.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        (data["meta"].get("asset_content") or {}).get(self.JS, {}).pop("visible", None)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        failed = self.run_task(task, [xml_response(self.SITEMAP), html_response(self._page()),
                                      fetchmod.FetchError(self.JS, "timeout")])
        self.assertFalse(failed.complete, "补事实失败也算没比完，不许说「没变化」")
        self.assertGreaterEqual(failed.count(compare.STATUS_FETCH_FAILED), 1)


class SignalListTruncationTests(CompareTestBase):
    """列表型信号的截断回归：总数 / omitted 必须进判读模型看到的证据。

    之前的实现只把前 N 条塞进信号，后面的条目被无声丢掉；判读模型拿到的信号里
    既没有总数也没有「另有 N 条未列出」，只能按残缺证据下结论。
    """

    CHAT_PAGE = ('<html><body><div id="root"></div>'
                 '<script src="https://chat.deepseek.com/static/js/main.aaaa.js"></script>'
                 '{scripts}</body></html>')

    def _chat_page(self, names: list[str]) -> str:
        scripts = "".join('<script src="https://chat.deepseek.com/static/js/'
                          + name + '"></script>' for name in names)
        return self.CHAT_PAGE.format(scripts=scripts)

    def _chat_round(self, names: list[str]) -> list:
        # 页面本身 + 主脚本（mirror 预取）+ 每个直接引用的 chunk。
        return [html_response(self._chat_page(names)), FakeConn(body=b"var main=1;")] + [
            FakeConn(body=b"var a=" + str(index).encode() + b";")
            for index in range(len(names))]

    @staticmethod
    def _model_package(outcome):
        from pipeline import judge
        # 级别已不由代码给：证据包里的 rule 只是「尚未判读」的占位。
        return judge.build_package(outcome, {"level": 0, "reasons": [], "by_level": {}})

    def test_docs_asset_signals_overflow_have_totals_and_omitted(self) -> None:
        old = {"ref_urls": ["https://api-docs.deepseek.com/static/js/old"
                            + str(index) + ".js" for index in range(12)]}
        new_urls = ["https://api-docs.deepseek.com/static/js/new"
                    + str(index) + ".js" for index in range(14)]
        facts = compare._asset_signals(old, {url: "script" for url in new_urls},
                                       refs_only=False)
        added = [s for s in facts if s.get("action") == "add" and s.get("asset")]
        removed = [s for s in facts if s.get("action") == "remove" and s.get("asset")]
        summary = [s for s in facts if s.get("action") == "summary"]
        self.assertEqual(len(added), 10, "逐条事实只展示前 10 个")
        self.assertEqual(len(removed), 10)
        self.assertEqual(len(summary), 1, "截断了必须有一条汇总说清总数")
        self.assertIn("新增 14 个", summary[0]["detail"])
        self.assertIn("移除 12 个", summary[0]["detail"])

    def test_docs_shared_list_reported_once_across_pages(self) -> None:
        """两个页面共用同一份资源清单：汇总 / 改名都只能报一条。"""
        xml = xml_response(SITEMAP)

        def page(names: list[str]) -> str:
            scripts = "".join('<script src="https://api-docs.deepseek.com/static/js/'
                              + name + '"></script>' for name in names)
            return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                    + scripts + '</body></html>')

        def summary_case():
            task = self.docs_task()
            old_names = ["chunk0.js", "chunk1.js"]
            new_names = ["chunk" + str(index) + ".js" for index in range(14)]
            self.run_task(task, [xml, html_response(page(old_names)),
                                 html_response(page(old_names))])
            outcome = self.run_task(task, [xml, html_response(page(new_names)),
                                           FakeConn(body=b"var a=0;"),
                                           FakeConn(body=b"var a=1;"),
                                           html_response(page(new_names))])
            signals = self.facts(outcome, "summary")
            return signals, "detail", "新增 12 个", "新增 12 个"

        def rename_case():
            task = self.docs_task()

            def prefixed(prefix: str) -> str:
                return page([name + "." + prefix + ".js" for name in ("main", "chunk")])

            self.run_task(task, [xml, html_response(prefixed("11111111")),
                                 FakeConn(body=b'var a=1;'), FakeConn(body=b'var a=2;'),
                                 html_response(prefixed("11111111"))])
            outcome = self.run_task(task, [xml, html_response(prefixed("22222222")),
                                           FakeConn(body=b'var a=1;'),
                                           FakeConn(body=b'var a=2;'),
                                           html_response(prefixed("22222222"))])
            signals = self.facts(outcome, "rename")
            return signals, "renamed_count", 2, None

        for label, run_case in (("汇总", summary_case), ("改名", rename_case)):
            with self.subTest(case=label):
                self.reset_state()
                signals, field, expected, detail = run_case()
                self.assertEqual(len(signals), 1, "两个页面共用同一份清单，只报一次")
                if detail:
                    self.assertIn(expected, signals[0][field])
                else:
                    self.assertEqual(signals[0][field], expected)
                    self.assertEqual(len(signals[0]["renamed"]), 2)

    def test_asset_add_remove_overflow_reports_summary(self) -> None:
        cases = [
            ("新增", ["chunk0.js", "chunk1.js"],
             ["chunk" + str(index) + ".js" for index in range(14)],
             "add", 12, 0, None, True),
            ("移除", ["chunk" + str(index) + ".js" for index in range(13)],
             ["chunk0.js"], "remove", 12, None, 2, False),
        ]
        for label, baseline_names, new_names, action, count, other_count, omitted, check_judge in cases:
            with self.subTest(case=label):
                self.reset_state()
                task = config.task("chat.page")
                self.run_task(task, self._chat_round(baseline_names))
                outcome = self.run_task(task, self._chat_round(new_names))
                listed = [s for s in outcome.signals
                          if s.get("kind") == "file_change" and s.get("action") == action
                          and s.get("asset")]
                summary = self.facts(outcome, "summary")
                self.assertEqual(len(listed), 10, "逐条事实只展示前 10 个")
                self.assertEqual(len(summary), 1, "截断了必须有一条汇总")
                label_text = "新增" if action == "add" else "移除"
                self.assertIn(label_text + " " + str(count) + " 个", summary[0]["detail"])
                if other_count:
                    other_text = "移除" if action == "add" else "新增"
                    self.assertIn(other_text + " " + str(other_count) + " 个", summary[0]["detail"])
                if check_judge:
                    package = self._model_package(outcome)
                    self.assertTrue(any("新增 12 个" in str(s.get("detail") or "")
                                        for s in package["signals"]),
                                    "判读模型拿到的信号必须带总数")
                    self.assertTrue(any("新增 12 个" in text for text in package["texts"].values()))

    def test_banner_overflow_reports_omitted(self) -> None:
        task = config.task("platform.page")

        def platform_round(texts: list[str]) -> list:
            return [html_response(PLATFORM_PAGE), FakeConn(body=b"AAA"),
                    json_response(banner_payload(texts))]

        self.run_task(task, platform_round(["公告一"]))
        texts = ["公告一"] + ["新公告" + str(index) for index in range(1, 9)]
        outcome = self.run_task(task, platform_round(texts))
        banners = [s for s in outcome.signals if s.get("kind") == "banner"]
        self.assertEqual(len(banners), 1)
        signal = banners[0]
        self.assertEqual(len(signal["added"]), 5, "公告逐条只展示前 5 条")
        self.assertEqual(signal["added_count"], 8)
        self.assertEqual(signal["removed_count"], 0)
        self.assertIn("另有 3 条新增未列出", signal["detail"])

    def test_npm_version_overflow_reports_omitted(self) -> None:
        def meta(versions: list[str], day: str) -> dict:
            return {"time": {version: day for version in versions},
                    "versions": {version: {} for version in versions}}

        moved = ["1." + str(index) + ".0" for index in range(7)]
        cases = [
            ("新增版本", ["1.0.0"],
             ["1.0.0"] + ["0.2." + str(index) + "-rc.1" for index in range(1, 9)],
             "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
             "added_count", 8, True, "另有 3 条未列出"),
            ("全部版本被改动", moved, moved, "2026-01-01T00:00:00Z", "2026-02-02T00:00:00Z",
             "changed_count", 7, False, "另有 2 条未列出"),
        ]
        for (label, baseline_versions, new_versions, baseline_day, new_day,
             count_field, count, check_implied, detail_text) in cases:
            with self.subTest(case=label):
                self.reset_state()
                task = config.task("harness.npm")
                self.run_task(task, [json_response({"latest": baseline_versions[0]}),
                                     json_response(meta(baseline_versions, baseline_day))],
                              full=True)
                outcome = self.run_task(task, [json_response({"latest": baseline_versions[0]}),
                                               json_response(meta(new_versions, new_day))],
                                        full=True)
                releases = [s for s in outcome.signals if s.get("kind") == "release"]
                self.assertEqual(len(releases), 1)
                signal = releases[0]
                self.assertEqual(signal[count_field], count)
                if check_implied:
                    self.assertEqual(signal["added_count"] - 5, 3)
                self.assertIn(detail_text, signal["detail"])

    def test_release_overflow_reports_omitted(self) -> None:
        task = config.task("harness.release")

        def releases(tags: list[str]) -> list:
            return [{"tag_name": tag, "published_at": "2026-01-01T00:00:00Z"}
                    for tag in tags]

        self.run_task(task, [json_response(releases(["dsh-v0.1.0"]))])
        new_tags = ["dsh-v0.2." + str(index) for index in range(21)]
        outcome = self.run_task(task, [json_response(releases(["dsh-v0.1.0"] + new_tags))])
        release_signals = [s for s in outcome.signals if s.get("kind") == "release"]
        self.assertEqual(len([s for s in release_signals if s.get("tag")]), 20)
        summary = [s for s in release_signals if not s.get("tag")]
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["added_count"], 21)
        self.assertIn("另有 1 个新版本未列出", summary[0]["detail"])

    def test_asset_rename_signal_lists_all_and_truncates(self) -> None:
        """F-11：资源改名不能只报第一条，完整清单要进同一条信号；超上限要写 omitted。"""
        cases = [("全部列出", 3, 3, None),
                 ("超过上限截断", compare._MAX_RENAMED_SIGNAL_ITEMS + 5,
                  compare._MAX_RENAMED_SIGNAL_ITEMS, 5)]
        for label, count, shown, omitted in cases:
            with self.subTest(case=label):
                old = {"ref_urls": ["https://api-docs.deepseek.com/static/js/chunk"
                                    + str(index) + ".aaaaaaaa.js" for index in range(count)]}
                new = {"https://api-docs.deepseek.com/static/js/chunk" + str(index)
                       + ".bbbbbbbb.js": "script" for index in range(count)}
                signals = compare._asset_signals(old, new, refs_only=True,
                                                content_verified=True)
                self.assertEqual(len(signals), 1, "改名只报一条信号，但清单要完整")
                signal = signals[0]
                self.assertEqual(signal["kind"], "file_change")
                self.assertEqual(signal["action"], "rename")
                self.assertTrue(signal["rebuild"], "refs_only 调用方已核对过内容")
                self.assertEqual(signal["renamed_count"], count)
                self.assertEqual(len(signal["renamed"]), shown)
                if omitted is not None:
                    self.assertIn("另有 " + str(omitted) + " 个未列出（改名）", signal["detail"])
                self.assertIn("前端资源改名 " + str(count) + " 个", signal["detail"])
                if count == 3:
                    self.assertIn("→", signal["renamed"][0])
                self.assertFalse(signal.get("content_verified"), "只比过文件名，不能声称内容核对过")


class FingerprintPayloadTests(CompareTestBase):
    """A4：FIM 用 prompt、Chat 回退用 messages，两条路径的载荷不能混。"""

    def test_fim_and_fallback_payloads(self) -> None:
        task = config.task("fingerprint.fp")
        calls: list = []

        def fake_request(path, **kwargs):
            calls.append((path, kwargs.get("payload")))
            if path == config.FIM_PATH:
                raise compare.api.ApiError(path, "HTTP 404", status=404)
            return {"system_fingerprint": "fp-1"}

        with mock.patch.dict("os.environ", {config.API_KEY_ENV: "test-key"}), \
                mock.patch.object(compare.api, "request", side_effect=fake_request):
            outcome = self.run_task(task, [], full=True)
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual([p for p, _payload in calls][:2], [config.FIM_PATH, config.CHAT_PATH])
        self.assertEqual(calls[0][1], {"model": "deepseek-flash", "prompt": "hi",
                                       "max_tokens": 1, "stream": False})
        self.assertEqual(calls[1][1], {"model": "deepseek-flash", "max_tokens": 1,
                                       "stream": False,
                                       "messages": [{"role": "user", "content": "hi"}]})

    def test_fim_success_does_not_fall_back_to_chat(self) -> None:
        task = config.task("fingerprint.fp")
        calls: list = []

        def fake_request(path, **kwargs):
            calls.append(path)
            return {"system_fingerprint": "fp-1"}

        with mock.patch.dict("os.environ", {config.API_KEY_ENV: "test-key"}), \
                mock.patch.object(compare.api, "request", side_effect=fake_request):
            outcome = self.run_task(task, [], full=True)
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual(set(calls), {config.FIM_PATH}, "FIM 成功就不该再打 Chat")


class ConditionalRequestTests(CompareTestBase):
    """B-01 / B-02：GitHub 发版 / 提交、App 商店页都带 ETag，没变时只回 304。

    这四项一天几十到两百 MB 入站，304 能省掉 95% 以上；关键是「304 也算比过」，
    不能因为省流量就把「没变化」变成「没比完」。
    """

    def _run_twice(self, task: dict, first_response, *, seen: list) -> tuple:
        def fake_fetch(url, **kwargs):
            seen.append(dict(kwargs))
            return first_response() if len(seen) == 1 else FakeConn(
                status=304, body=b"", url=url)

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch):
            first = compare.compare_task(self.conn, task, data_dir=self.data_dir)
            second = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        return first, second

    @staticmethod
    def _json_200(url: str, payload) -> FakeConn:
        raw = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "Content-Length": str(len(raw)),
                   "ETag": '"abc"'}
        return FakeConn(body=raw, url=url, headers=headers)

    def test_release_304_is_unchanged_not_incomplete(self) -> None:
        task = config.task("harness.release")
        seen: list[dict] = []
        releases = [{"tag_name": "v1", "published_at": "2026-12-01T00:00:00Z",
                     "name": "v1", "body": "说明"}]
        first, second = self._run_twice(
            task, lambda: self._json_200(task["url"], releases), seen=seen)
        self.assertEqual(first.count(compare.STATUS_UNCHANGED), 1)
        self.assertEqual(second.results[0].status, compare.STATUS_UNCHANGED)
        self.assertIn("304", second.results[0].detail)
        self.assertTrue(second.complete, "304 是比过了，不能算本轮不完整")
        self.assertEqual((seen[1].get("extra_headers") or {}).get("If-None-Match"), '"abc"')

    def test_commits_304_is_unchanged_not_incomplete(self) -> None:
        task = config.task("harness.commits")
        seen: list[dict] = []
        commits = [{"sha": "abc1234", "commit": {"message": "fix: 小修"}}]
        first, second = self._run_twice(
            task, lambda: self._json_200(task["url"], commits), seen=seen)
        self.assertEqual(first.count(compare.STATUS_UNCHANGED), 1)
        self.assertEqual(second.results[0].status, compare.STATUS_UNCHANGED)
        self.assertIn("304", second.results[0].detail)
        self.assertTrue(second.complete)
        self.assertEqual((seen[1].get("extra_headers") or {}).get("If-None-Match"), '"abc"')

    def test_full_round_does_not_use_conditional_headers(self) -> None:
        task = config.task("harness.release")
        seen: list[dict] = []
        releases = [{"tag_name": "v1", "published_at": "2026-12-01T00:00:00Z",
                     "name": "v1", "body": "说明"}]

        def fake_fetch(url, **kwargs):
            seen.append(dict(kwargs))
            return self._json_200(task["url"], releases)

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch):
            compare.compare_task(self.conn, task, data_dir=self.data_dir)
            compare.compare_task(self.conn, task, data_dir=self.data_dir, full=True)
        self.assertEqual((seen[0].get("extra_headers") or {}).get("If-None-Match"), None)
        self.assertEqual((seen[1].get("extra_headers") or {}).get("If-None-Match"), None,
                         "全量轮要重新拉一遍，不吃 304")

    def test_app_store_page_304_keeps_previous_version(self) -> None:
        task = {"id": "app.versions", "compare": "app",
                "allowed_hosts": config.APP_ALLOWED_HOSTS,
                "channels": ({"platform": "ios", "channel": "app-store",
                              "url": "https://apps.apple.com/cn/app/id1",
                              "method": "GET", "gives_version": True,
                              "version_pattern": r"版本\s*(\d+\.\d+(?:\.\d+)?)"},)}
        seen: list[dict] = []
        first, second = self._run_twice(
            task, lambda: html_response("<html><body>版本 2.1.0</body></html>",
                                        headers={"ETag": '"store-v1"'}),
            seen=seen)
        # app 任务末尾还会追加一条 summary 汇总行，所以只断言渠道那一条。
        self.assertEqual([r.status for r in first.results if r.key == "ios/app-store"],
                         [compare.STATUS_UNCHANGED])
        self.assertEqual(second.results[0].status, compare.STATUS_UNCHANGED)
        self.assertIn("304", second.results[0].detail)
        self.assertTrue(second.complete)
        self.assertEqual((seen[1].get("extra_headers") or {}).get("If-None-Match"), '"store-v1"')

    def _run_sequence(self, task: dict, responses: list, *, seen: list) -> tuple:
        queue = list(responses)

        def fake_fetch(url, **kwargs):
            seen.append(dict(kwargs))
            item = queue.pop(0)
            item.url = item.url or url
            return item

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch):
            first = compare.compare_task(self.conn, task, data_dir=self.data_dir)
            second = compare.compare_task(self.conn, task, data_dir=self.data_dir)
        return first, second

    @staticmethod
    def _broken_json(url: str, etag: str) -> FakeConn:
        raw = b"{not-json"
        return FakeConn(body=raw, url=url, headers={
            "Content-Type": "application/json", "Content-Length": str(len(raw)),
            "ETag": etag})

    def test_release_parse_failure_does_not_remember_validators(self) -> None:
        """正文解析失败时记下新 ETag，下一轮 304 会把真实变化藏到全量轮。"""
        task = config.task("harness.release")
        seen: list[dict] = []
        releases = [{"tag_name": "v1", "published_at": "2026-12-01T00:00:00Z",
                     "name": "v1", "body": "说明"}]
        first, second = self._run_sequence(
            task, [self._broken_json(task["url"], '"bad"'),
                   self._json_200(task["url"], releases)], seen=seen)
        self.assertEqual(first.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertIsNone((seen[1].get("extra_headers") or {}).get("If-None-Match"),
                          "解析失败不能记下校验头")
        self.assertEqual(second.results[0].status, compare.STATUS_UNCHANGED)

    def test_commits_parse_failure_does_not_remember_validators(self) -> None:
        task = config.task("harness.commits")
        seen: list[dict] = []
        commits = [{"sha": "abc1234", "commit": {"message": "fix: 小修"}}]
        first, second = self._run_sequence(
            task, [self._broken_json(task["url"], '"bad"'),
                   self._json_200(task["url"], commits)], seen=seen)
        self.assertEqual(first.count(compare.STATUS_PARSE_FAILED), 1)
        self.assertIsNone((seen[1].get("extra_headers") or {}).get("If-None-Match"))
        self.assertEqual(second.results[0].status, compare.STATUS_UNCHANGED)

    def test_app_store_parse_failure_does_not_remember_validators(self) -> None:
        task = {"id": "app.versions", "compare": "app",
                "allowed_hosts": config.APP_ALLOWED_HOSTS,
                "channels": ({"platform": "ios", "channel": "app-store",
                              "url": "https://apps.apple.com/cn/app/id1",
                              "method": "GET", "gives_version": True,
                              "version_pattern": r"版本\s*(\d+\.\d+(?:\.\d+)?)"},)}
        seen: list[dict] = []
        first, second = self._run_sequence(
            task, [html_response("<html><body>暂无版本信息</body></html>",
                                 headers={"ETag": '"store-bad"'}),
                   html_response("<html><body>版本 2.1.0</body></html>")], seen=seen)
        self.assertEqual([r.status for r in first.results if r.key == "ios/app-store"],
                         [compare.STATUS_PARSE_FAILED])
        self.assertIsNone((seen[1].get("extra_headers") or {}).get("If-None-Match"))
        self.assertEqual([r.status for r in second.results if r.key == "ios/app-store"],
                         [compare.STATUS_UNCHANGED])


class RebuildVerifyAccountingTests(CompareTestBase):
    """2026-12-09：重建核对没做完必须记账。

    只写 note 时 Outcome.finalize 看不见，本轮照样宣布「完整」——这个文件的内容
    等于没核对过，下一轮基线已经记了新哈希，里面的真实改动再也比不出来（D24/D25）。
    """

    def test_fetch_failure_records_incomplete_result(self) -> None:
        task = config.task("docs.pages")
        baseline = compare.Baseline(task["id"], self.data_dir)
        stored = compare._asset_shas(baseline)
        new_main = "https://api-docs.deepseek.com/zh-cn/assets/main.33333333.js"
        stored[extract.strip_hash_from_url(new_main)] = {
            "kind": "sha", "sha": "a" * 64, "sha_norm": "a" * 64}
        outcome = compare.Outcome(task_id=task["id"], source="docs",
                                  cycle_at="2026-12-09T00:00:00+08:00")
        with mock.patch.object(fetchmod, "fetch_with_retry",
                               side_effect=fetchmod.FetchError(new_main, "boom")):
            verified, different = compare._verify_rebuild(
                {new_main: "script"}, {new_main}, baseline, task, outcome, {})
        self.assertFalse(verified, "没抓到就不能说内容一致")
        self.assertFalse(different)
        self.assertIn(compare.STATUS_FETCH_FAILED, [r.status for r in outcome.results])
        outcome.finalize()
        self.assertFalse(outcome.complete, "核对没做完就不能宣布本轮完整")

    def test_too_many_renames_records_truncated_result(self) -> None:
        task = config.task("docs.pages")
        baseline = compare.Baseline(task["id"], self.data_dir)
        outcome = compare.Outcome(task_id=task["id"], source="docs",
                                  cycle_at="2026-12-09T00:00:00+08:00")
        many = {"https://api-docs.deepseek.com/zh-cn/assets/chunk%d.%08d.js"
                % (index, index): "script" for index in range(40)}
        with mock.patch.object(fetchmod, "fetch_with_retry",
                               side_effect=fetchmod.FetchError("x", "boom")):
            verified, _different = compare._verify_rebuild(
                many, set(many), baseline, task, outcome, {})
        self.assertFalse(verified)
        details = [result.detail for result in outcome.results]
        self.assertTrue(any("只核对前" in detail for detail in details))
        self.assertIn(compare.STATUS_TRUNCATED, [r.status for r in outcome.results])


class ConfigPageIsNotNewPageTests(CompareTestBase):
    """配置里加一个监控页面，不能变成一次「站点新增页面」假事件。"""

    NEWS = "https://www.deepseek.com/news/"
    ONLY_A = '<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>'
    A_AND_B = ('<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url>'
               '<url><loc>https://api-docs.deepseek.com/b/</loc></url></urlset>')

    @staticmethod
    def _kinds(outcome) -> list:
        return [signal.get("kind") for result in outcome.results
                for signal in (result.signals or [])]

    def test_extra_page_added_to_config_only_builds_baseline(self) -> None:
        task = self.docs_task()
        first = self.run_task(task, [xml_response(self.ONLY_A), html_response(PAGE_A)])
        self.assertTrue(first.complete)
        self.assertTrue(first.baseline.meta.get("first_pass_complete"))
        # 基线已铺完，此时往配置里加一个新页面：首次见到只建基线，不报新增。
        task2 = dict(task)
        task2["extra_pages"] = (self.NEWS,)
        second = self.run_task(task2, [xml_response(self.ONLY_A), html_response(PAGE_A),
                                       html_response(NEWS_PAGE)])
        self.assertNotIn("new_page", self._kinds(second))
        self.assertIn(self.NEWS, second.baseline.objects)
        self.assertTrue(second.complete)

    def test_sitemap_page_still_reports_new_page(self) -> None:
        # 反向守卫：真正的站点新增页面必须照常报 new_page（别把机制一起关掉）。
        task = self.docs_task()
        first = self.run_task(task, [xml_response(self.ONLY_A), html_response(PAGE_A)])
        self.assertTrue(first.complete)
        second = self.run_task(task, [xml_response(self.A_AND_B),
                                      html_response(PAGE_A),
                                      html_response(PAGE_B)])
        self.assertIn("new_page", self._kinds(second))


if __name__ == "__main__":
    unittest.main()
