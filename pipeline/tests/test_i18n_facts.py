"""语言包事实索引（pipeline/i18n_facts.py + compare 里的采集）的回归测试。

口径（2026-12-10）：只解「块号 → URL」、只把原文纳入采集与版本留存，不做 key 级
比对、不判断哪句话变了、不算级别。所以这里测的也只有事实：

  - 清单能解出块号地址；块号不在清单里必须记「未核对」，不许当「没变化」；
  - 首轮只建基线（不许把全部语言包报成新增）；
  - 语言包真的变了才出一条 file_change 事实，带块号 / URL / 原文路径；
  - 原文每轮都进证据（不然第一次变化必然缺旧侧，模型没法比）。
"""

from __future__ import annotations

import unittest

from pipeline import compare, config, i18n_facts
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response

RUNTIME_URL = "https://www.deepseek.com/_next/static/chunks/webpack-39a99f2c1457ccb1.js"
BASE = "https://www.deepseek.com/_next/static/chunks/"

# 真实运行时清单的最小复刻：改名表（8 位短名）+ 内容哈希表（16 位）。
RUNTIME = ('p.u=function(e){return"static/chunks/"+(({891:"0196bd61"})[e]||e)+"."'
           '+({334:"aaaa1111bbbb2222",759:"bbbb1111cccc2222",891:"679529cabba898cb",'
           '1486:"cccc3333dddd4444",9265:"dddd3333eeee4444",'
           '6893:"eeee3333ffff4444",113:"ffff3333aaaa4444"})[e]+".js"}')

DIGESTS = {"334": "aaaa1111bbbb2222", "759": "bbbb1111cccc2222", "1486": "cccc3333dddd4444",
           "9265": "dddd3333eeee4444", "6893": "eeee3333ffff4444", "113": "ffff3333aaaa4444"}


def pack_url(chunk: str) -> str:
    return BASE + chunk + "." + DIGESTS[chunk] + ".js"


def pack_body(text: str, chunk: str = "1486") -> bytes:
    return ("(self.webpackChunk_N_E=self.webpackChunk_N_E||[]).push([[" + chunk
            + "],{1:function(e){e.exports=JSON.parse('{\"Index\":{\"download\":\""
            + text + "\"}}')}}])").encode()


def page_html() -> str:
    return ('<html><body><p>正文内容足够长足够长足够长足够长足够长足够长。</p>'
            '<script src="' + RUNTIME_URL + '"></script></body></html>')


class I18nFactFunctionTests(unittest.TestCase):
    """纯函数：解清单、拼索引。不联网、不读库。"""

    def test_runtime_is_recognized_by_filename(self) -> None:
        self.assertTrue(i18n_facts.is_webpack_runtime(RUNTIME_URL))
        self.assertTrue(i18n_facts.is_webpack_runtime("https://x/webpack.abc.js"))
        self.assertFalse(i18n_facts.is_webpack_runtime(BASE + "1486.cccc3333dddd4444.js"))
        self.assertFalse(i18n_facts.is_webpack_runtime(""))

    def test_chunk_urls_resolve_ids_and_renamed_chunks(self) -> None:
        mapping = i18n_facts.chunk_urls(RUNTIME, RUNTIME_URL)
        self.assertEqual(mapping["1486"], pack_url("1486"))
        # 改名表里的短名替换块号（891 -> 0196bd61），和 Next.js 运行时一致。
        self.assertEqual(mapping["891"], BASE + "0196bd61.679529cabba898cb.js")

    def test_chunk_urls_on_garbage_returns_empty(self) -> None:
        """解不出清单就是空字典：调用方按「未核对」处理，不能当成没有变化。"""
        self.assertEqual(i18n_facts.chunk_urls("var a=1;", RUNTIME_URL), {})
        self.assertEqual(i18n_facts.chunk_urls("", ""), {})

    def test_resolve_reports_missing_chunks(self) -> None:
        m = i18n_facts.chunk_urls(RUNTIME, RUNTIME_URL)
        entries, gaps = i18n_facts.resolve(m, (("1486", "Harness 中文"), ("9999", "已失效的块")))
        self.assertEqual([entry["chunk"] for entry in entries], ["1486"])
        self.assertEqual(entries[0]["url"], pack_url("1486"))
        self.assertEqual(len(gaps), 1)
        self.assertIn("9999", gaps[0])

    def test_evidence_path_is_block_number_not_content_hash(self) -> None:
        """路径只能用块号：文件名里的哈希每轮都变，拿它当路径就成了「新增+删除」。"""
        self.assertEqual(i18n_facts.evidence_rel("1486"), "i18n/1486.js")

    def test_index_payload_lists_chunk_url_and_path(self) -> None:
        entries = [{"chunk": "1486", "label": "Harness 中文", "url": pack_url("1486")}]
        payload = i18n_facts.index_payload(entries, RUNTIME_URL)
        self.assertEqual(payload["runtime"], RUNTIME_URL)
        self.assertEqual(payload["packs"][0]["chunk"], "1486")
        self.assertEqual(payload["packs"][0]["url"], pack_url("1486"))
        self.assertEqual(payload["packs"][0]["path"], "i18n/1486.js")


class I18nPackCollectTests(CompareTestBase):
    """采集与版本留存：走真实的 harness.page 任务（配置里开着 i18n_packs）。"""

    JS = {"Content-Type": "application/javascript"}

    def setUp(self) -> None:
        super().setUp()
        self.task = config.task("harness.page")

    def _packs(self, harness: str = "下载桌面版") -> list:
        """harness 配置里开着的 6 份语言包：块号 1486（Harness 中文）用 harness 的正文。"""
        return [FakeConn(body=pack_body(harness if chunk == "1486" else "下载桌面版", chunk),
                         headers=self.JS)
                for chunk in ("334", "759", "1486", "9265", "6893", "113")]

    def _round1(self):
        """首轮：页面 + 运行时清单 + 6 份语言包。"""
        runtime = FakeConn(body=RUNTIME.encode(), headers={**self.JS, "ETag": '"rt-1"'})
        return self.run_task(self.task, [html_response(page_html()), runtime] + self._packs())

    def test_first_round_only_builds_baseline(self) -> None:
        """首轮不许把「全部语言包」报成新增：那是基线，不是变化。"""
        outcome = self._round1()
        self.assertEqual(outcome.signals, [])
        meta = compare.Baseline(self.task["id"], self.data_dir).load().meta
        packs = meta["i18n_packs"]["packs"]
        self.assertEqual(len(packs), 6, packs)
        self.assertEqual(packs["1486"]["url"], pack_url("1486"))
        # 清单里的块号表要留下来：下一轮回 304 时靠它拼地址。
        self.assertEqual(meta["i18n_packs"]["chunk_urls"]["1486"], pack_url("1486"))
        # 原文首轮就进证据：第一次变化时旧侧才读得到。
        paths = [blob["path"] for blob in outcome.evidence_blobs]
        self.assertIn("harness.page/i18n/1486.js", paths)
        self.assertIn("harness.page/i18n/index.json", paths)

    def test_changed_pack_is_one_file_fact_with_chunk_url_and_path(self) -> None:
        self._round1()
        # 运行时本身也是页面引用的前端文件，先被资源核对抓一次；语言包核对那一路
        # 清单回 304（复用上一版的块号表），只有 Harness 中文变了。
        responses = [html_response("", status=304),
                     FakeConn(body=RUNTIME.encode(), headers=self.JS),
                     FakeConn(status=304)] + self._packs("下载桌面版（新）")
        outcome = self.run_task(self.task, responses)
        facts = [f for f in self.facts(outcome) if str(f.get("asset") or "").startswith(BASE)]
        self.assertEqual(len(facts), 1, outcome.signals)
        fact = facts[0]
        self.assertEqual(fact["asset"], pack_url("1486"))
        self.assertEqual(fact["path"], "harness.page/i18n/1486.js")
        self.assertIn("块号 1486", fact["detail"])
        self.assertIn("Harness 中文", fact["detail"])
        self.assertTrue(fact["before_sha"])
        self.assertTrue(fact["after_sha"])
        self.assertNotEqual(fact["before_sha"], fact["after_sha"])
        self.assertEqual(fact["page"], "https://www.deepseek.com/harness/")
        # 新原文进证据，旧原文在上一轮的 pending 里——两侧都读得到。
        paths = [blob["path"] for blob in outcome.evidence_blobs]
        self.assertIn("harness.page/i18n/1486.js", paths)

    def test_missing_chunk_marks_round_incomplete(self) -> None:
        """块号不在清单里 = 没核对成，不许当「语言包没变化」。"""
        responses = [html_response(page_html()),
                     FakeConn(body=b'p.u=function(e){return"static/chunks/"+e+".js"}')]
        outcome = self.run_task(self.task, responses)
        gaps = [r for r in outcome.results if r.status in compare.INCOMPLETE_STATUSES]
        self.assertTrue(gaps, outcome.results)
        self.assertFalse(outcome.complete)
        self.assertTrue(any("语言包未核对" in note for note in outcome.notes), outcome.notes)

    def test_no_webpack_runtime_marks_round_incomplete(self) -> None:
        responses = [html_response(
            '<html><body><p>正文内容足够长足够长足够长足够长足够长足够长。</p>'
            '<script src="https://www.deepseek.com/harness/assets/main.js"></script>'
            '</body></html>')]
        outcome = self.run_task(self.task, responses)
        self.assertFalse(outcome.complete)
        self.assertTrue(any("webpack 运行时清单" in note for note in outcome.notes), outcome.notes)


if __name__ == "__main__":
    unittest.main()
