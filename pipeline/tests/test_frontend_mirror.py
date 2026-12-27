"""镜像方案回归：运行时清单里的 chunk 不在页面 HTML 里也必须比到。"""

from __future__ import annotations

import json
import unittest

from pipeline import config, frontend
from pipeline.tests.test_compare import CompareTestBase, FakeConn, html_response

CHAT = "https://chat.deepseek.com"
PLATFORM = "https://platform.deepseek.com"


class RuntimeMapTests(unittest.TestCase):
    def test_chat_style_name_and_hash_maps(self) -> None:
        maps = frontend.parse_runtime_maps('i.u=e=>"static/"+e+"."+({10:"aaaa1111"})[e]+".js";'
                                           'h.k={5:"cccc3333"};')
        self.assertEqual(maps["js"]["hashes"], {"10": "aaaa1111"})
        self.assertEqual(maps["css"]["hashes"], {"5": "cccc3333"})
        chunks = frontend.chunk_urls(CHAT + "/static/js/main.11111111.js", maps["js"], "js")
        self.assertEqual(chunks[0]["url"], CHAT + "/static/10.aaaa1111.js")

    def test_platform_style_object_assignment(self) -> None:
        maps = frontend.parse_runtime_maps('x.u={100:"aaaa1111",200:"bbbb2222"};')
        self.assertEqual(maps["js"]["hashes"], {"100": "aaaa1111", "200": "bbbb2222"})

    def test_exponent_key_is_normalized_to_integer_chunk_id(self) -> None:
        # 压缩器会把 1000 写成 1e3；不归一化就会拼出 1e3.<hash>.js 这种 404 地址。
        maps = frontend.parse_runtime_maps('f.u=e=>"static/"+e+"."+({1e3:"9c2e2d8281"})[e]+".js";')
        chunks = frontend.chunk_urls(PLATFORM + "/static/main.06ce5e378f.js", maps["js"], "js")
        self.assertEqual(chunks[0]["url"], PLATFORM + "/static/1000.9c2e2d8281.js")


class AssetMirrorTests(CompareTestBase):
    PAGE = ('<html><body><div id="root"></div>'
            '<script src="https://chat.deepseek.com/static/js/main.{name}.js">'
            '</script></body></html>')

    def _main(self, chunk_hash: str) -> str:
        return 'i.u=e=>"static/"+e+"."+({100:"' + chunk_hash + '"})[e]+".js";'

    def _round(self, name: str, chunk_hash: str, chunk_body: bytes) -> list:
        return [html_response(self.PAGE.format(name=name)),
                FakeConn(body=self._main(chunk_hash).encode()),
                FakeConn(body=chunk_body)]

    def test_chunk_change_not_referenced_by_html_is_reported(self) -> None:
        """运行时清单里的 chunk 地址不出现在页面 HTML 里，内容变了也必须报出事实。"""
        task = config.task("chat.page")
        first = self.run_task(task, self._round("11111111", "aaaa1111", 't("旧提示")'.encode()))
        self.assertTrue(first.complete, first.notes)
        self.assertEqual(first.signals, [], "首轮建基线，不报已有 chunk 为新增")
        changed = self.run_task(task, self._round("22222222", "bbbb2222", 't("新提示")'.encode()))
        self.assertTrue(changed.complete, changed.notes)
        facts = [s for s in changed.signals
                 if s.get("kind") == "file_change"
                 and str(s.get("asset") or "") == CHAT + "/static/100.bbbb2222.js"]
        self.assertEqual(len(facts), 1, "运行时 chunk 的内容变化必须报出来")
        fact = facts[0]
        self.assertEqual(fact.get("action"), "change")
        self.assertEqual(fact.get("page"), CHAT + "/")
        self.assertEqual(fact.get("path"), "100.aaaa1111.js → 100.bbbb2222.js")
        self.assertNotEqual(fact.get("before_sha"), fact.get("after_sha"),
                            "内容变了，前后哈希必须不同")
        self.assertEqual(fact.get("before_size"), len('t("旧提示")'.encode()))
        self.assertEqual(fact.get("after_size"), len('t("新提示")'.encode()))

    def test_unchanged_chunk_is_not_refetched(self) -> None:
        task = config.task("chat.page")
        self.run_task(task, self._round("11111111", "aaaa1111", b"var a=1;"))
        # 第二轮只给页面和主脚本响应；chunk 若被重抓就会「没有更多假响应」而报错。
        same = self.run_task(task, [
            html_response(self.PAGE.format(name="11111111")),
            FakeConn(body=self._main("aaaa1111").encode()),
        ])
        self.assertTrue(same.complete, same.notes)
        self.assertEqual(same.signals, [])

    def test_old_baseline_migrates_without_false_chunk_events(self) -> None:
        """升级前没有 runtime_maps 的老基线：首次镜像轮只重建，不报几百个新增 chunk。"""
        task = config.task("chat.page")
        page_url = CHAT + "/"
        old = {"objects": {page_url: {"assets": {CHAT + "/static/js/main.11111111.js":
                                                 {"sha": "old", "size": 3}}}}, "meta": {}}
        path = self.data_dir / "baseline" / "chat.page.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        outcome = self.run_task(task, self._round("22222222", "bbbb2222", 't("新提示")'.encode()))
        self.assertTrue(outcome.complete, outcome.notes)
        self.assertEqual(outcome.signals, [], "迁移首轮不能把已有 chunk 全报成新增")
        entry = json.loads(path.read_text(encoding="utf-8"))["objects"][page_url]
        self.assertTrue(entry.get("runtime_maps"))
        self.assertGreater(len(entry.get("assets") or {}), 1)
