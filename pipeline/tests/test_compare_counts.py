"""资源级计数回归（D23）：镜像 / 资源任务必须报出「这轮比了多少资源」。

审计 P1#13：outcome.total 原来只在文档站页面任务里赋值，chat / platform 的
前端资源任务 total 恒 0 —— 库里看不到「这轮比了 300 个资源」，完整性判定
（compare.Outcome.finalize 的 covered >= total）也失去分母。

口径见 compare._compare_asset 开头的注释：total = 本轮纳入比对的对象数
（页面外壳 + 公告接口 + 前端资源清单），covered = 本轮拿到结论的对象数。
按 runtime_hash / 304 跳过的不算「新核对」，但它们是基线证据给出的「没变」，
必须计入 covered —— 否则几百个 chunk 每轮都跳过，覆盖率永远不满，每轮都被
判「不完整」，D24 立刻变成噪音。这些用例同时钉住「稳态轮不误报」和
「真缺资源时必须判不完整」两侧。
"""

from __future__ import annotations

import unittest

from pipeline import compare, config, fetch as fetchmod, store
from pipeline.tests.test_compare import (
    CHAT_PAGE, PLATFORM_PAGE, CompareTestBase, FakeConn, html_response)


class AssetCountTests(CompareTestBase):
    """chat 镜像任务：页面外壳 + 主脚本 + 运行时 chunk 都要进分母。"""

    def _main(self, chunks: dict[str, str]) -> bytes:
        """运行时映射：chunk id -> 内容哈希，chunk 地址由两者拼出来。"""
        pairs = ",".join('"%s":"%s"' % item for item in chunks.items())
        return ('i.u=e=>"static/"+e+"."+({' + pairs + '})[e]+".js";').encode()

    def run_round(self, name: str, main_body: bytes, *chunk_bodies: bytes) -> compare.Outcome:
        """跑一轮 chat 镜像任务：页面外壳 + 主脚本 + 每个 chunk 一份假响应。"""
        responses = [html_response(CHAT_PAGE.format(name=name)), FakeConn(body=main_body)]
        responses += [FakeConn(body=body) for body in chunk_bodies]
        return self.run_task(config.task("chat.page"), responses)

    def test_resource_task_reports_total_and_covered(self) -> None:
        """首轮建基线也要有分母：1 个页面外壳 + 1 个主脚本 + 1 个 chunk。"""
        outcome = self.run_round("11111111", self._main({"100": "aaaa1111"}), b"var a=1;")
        self.assertEqual(outcome.total, 3, "页面外壳 / 主脚本 / chunk 都要计数")
        self.assertEqual(outcome.covered, 3)
        self.assertTrue(outcome.complete, outcome.notes)

    def test_steady_round_counts_hash_skip_as_covered(self) -> None:
        """稳态轮 chunk 按 runtime_hash 跳过：不重抓，但仍是有证据的「没变」。"""
        main_body = self._main({"100": "aaaa1111"})
        self.run_round("11111111", main_body, b"var a=1;")
        # 第二轮只给页面和主脚本：chunk 若被重抓，假响应不够会直接报错。
        same = self.run_round("11111111", main_body)
        self.assertEqual(same.signals, [])
        self.assertEqual(same.total, 3)
        self.assertEqual(same.covered, same.total,
                         "按哈希跳过的 chunk 必须算覆盖，否则每轮都判不完整")
        self.assertTrue(same.complete, same.notes)
        # 资源任务没有「首轮累计页面集合」，不该每轮白写一行 pass_seen。
        self.assertEqual(store.state_get(self.conn, "pass_seen:chat.page", ""), "")

    def test_new_resource_keeps_coverage_full(self) -> None:
        """新增 chunk：多一个分母，也多一个结论，覆盖率仍然满。"""
        self.run_round("11111111", self._main({"100": "aaaa1111"}), b"var a=1;")
        outcome = self.run_round("11111111",
                                 self._main({"100": "aaaa1111", "200": "cccc3333"}),
                                 b"var c=3;")
        self.assertEqual(outcome.total, 4)
        self.assertEqual(outcome.covered, 4)
        self.assertTrue(outcome.complete, outcome.notes)
        added = self.facts(outcome, "add")
        self.assertEqual(len(added), 1, "新 chunk 必须报新增，不能靠计数糊过去")
        self.assertEqual(added[0].get("asset"),
                         "https://chat.deepseek.com/static/200.cccc3333.js")
        self.assertEqual(added[0].get("page"), "https://chat.deepseek.com/")

    def test_missing_resource_makes_round_incomplete(self) -> None:
        """chunk 换了哈希却抓不到：覆盖率掉一格，本轮不许说「没变化」。"""
        self.run_round("11111111", self._main({"100": "aaaa1111"}), b"var a=1;")
        broken = self.run_task(config.task("chat.page"), [
            html_response(CHAT_PAGE.format(name="11111111")),
            FakeConn(body=self._main({"100": "bbbb2222"})),
            fetchmod.FetchError(
                "https://chat.deepseek.com/static/100.bbbb2222.js", "timeout"),
        ])
        self.assertEqual(broken.total, 3)
        self.assertEqual(broken.covered, 2, "抓不到的 chunk 不能算核对过")
        self.assertFalse(broken.complete, "有资源没抓到就不许说「没有变化」")
        self.assertGreaterEqual(broken.count(compare.STATUS_FETCH_FAILED), 1)


class BannerCountTests(CompareTestBase):
    """platform 的公告接口也是比对对象：没抓到就是覆盖率缺口。"""

    def _banner(self, texts: list[str]) -> dict:
        items = [{"show": True, "type": "info", "content": {"zh_CN": text}}
                 for text in texts]
        return {"data": {"biz_data": {"settings": {"banner": {"value": {"items": items}}}}}}

    def run_round(self, *responses) -> compare.Outcome:
        return self.run_task(config.task("platform.page"), list(responses))

    def test_banner_is_counted(self) -> None:
        outcome = self.run_round(html_response(PLATFORM_PAGE), FakeConn(body=b"AAA"),
                                 self._banner(["公告一"]))
        self.assertEqual(outcome.total, 3, "页面外壳 / 主脚本 / 公告接口")
        self.assertEqual(outcome.covered, 3)
        self.assertTrue(outcome.complete, outcome.notes)

    def test_banner_failure_is_a_coverage_gap(self) -> None:
        self.run_round(html_response(PLATFORM_PAGE), FakeConn(body=b"AAA"),
                       self._banner(["公告一"]))
        outcome = self.run_round(html_response(PLATFORM_PAGE), FakeConn(body=b"AAA"),
                                 fetchmod.FetchError(
                                     "https://platform.deepseek.com/api", "boom"))
        self.assertEqual(outcome.total, 3)
        self.assertEqual(outcome.covered, 2)
        self.assertFalse(outcome.complete, "公告没抓到，不能说「公告没变化」")


if __name__ == "__main__":
    unittest.main()
