"""技术证据行与比对事实的自测（publish + compare）。

保护三件事：
  1. 技术证据行排在 AI 引文前面、总数不超过站点上限（D0-2：必须说清变了什么）；
     2026-12-10 起 compare 只产出变化事实（file_change），按旧 kind 拼人话的分支
     只为读库里的历史事件保留，仍要能正确渲染；
  2. 发布端证据顺序 / 上限 / 可检索性：技术证据在前、AI 引文在后，超出按上限截断；
  3. 比对层只产出事实：哪个文件变了（action / 前后哈希 / 体积 / 行数）、纯重建
     改名带 rebuild 标记、稳态轮一条都不报。
"""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from pipeline import compare, config, publish, store
from pipeline import fetch as fetchmod
from pipeline.tests.test_compare import FakeConn, evidence_files, html_response


# ---------------------------------------------------------------- 证据行


def make_event(**overrides) -> dict:
    event = {
        "id": "chat:job-1",
        "source": "chat",
        "kind": "asset",
        "level": 2,
        "created_at": "2024-01-02T03:04:05+08:00",
    }
    event.update(overrides)
    return event


def make_analysis(evidence_count: int = 2, **overrides) -> dict:
    analysis = {
        "level": 2,
        "summary_points": ["Chat 网页前端版本更新"],
        "evidence": [
            {"claim": "证据" + str(index),
             "quote": "原文" + str(index),
             "locator": "https://chat.deepseek.com/"}
            for index in range(evidence_count)
        ],
    }
    analysis.update(overrides)
    return analysis


BUILD_SIGNAL = {"kind": "build_meta", "page": "https://chat.deepseek.com/",
                "field": "commit_id", "before": "ed0d9096", "after": "2576f33e",
                "detail": "前端版本：ed0d9096 → 2576f33e"}
API_SIGNAL = {
    "kind": "api_change", "page": "https://chat.deepseek.com/",
    "detail": "接口变化：新增 1 个、移除 0 个",
    "added": ["POST /api/v1/payments/export"], "removed": [],
    "added_count": 1, "removed_count": 0,
}
# 真实构建产物的文件名带 8 位以上内容哈希（main.b2127178f0.js）：配对靠这个哈希，
# 只写 4 位的话 extract.strip_hash_from_url 不认，会被当成两个不同文件（D29）。
ASSET_ADD = {"kind": "asset_url", "asset": "https://chat.deepseek.com/static/js/main.525bbccb8e.js",
             "action": "add", "ref_kind": "js", "role": "entry", "detail": "新增前端资源"}
ASSET_REMOVE = {"kind": "asset_url", "asset": "https://chat.deepseek.com/static/js/main.b2127178f0.js",
                "action": "remove", "ref_kind": "js", "role": "entry",
                "detail": "前端资源不再被页面引用"}
# 页面 HTML 哈希：站点上只展示前 8 位（和 commit-id 一样的信息粒度）。
PAGE_HTML_SIGNAL = {
    "kind": "page_html", "page": "https://chat.deepseek.com/",
    "refs_only": True, "content_verified": True,
    "html_sha": "8ce8a678073145ad6f525f86adba11d221619a877b55b5cffe45a3b067add425",
    "detail": "页面外壳变化（前端纯重建，资源内容一致）",
}
VISIBLE_SIGNAL = {
    "kind": "frontend_visible", "asset": "https://chat.deepseek.com/static/js/main.bbbb.js",
    "detail": "main.bbbb.js 用户可见文案变化：新增 12 条、移除 3 条",
    "added": ["本轮用量"], "removed": ["旧提示"], "added_count": 12, "removed_count": 3,
}


class PayloadCase(unittest.TestCase):
    """payload 用例的公共外壳：时钟固定，structured 从信号现算。"""

    def build(self, analysis=None, signals=None) -> dict:
        structured = publish.build_structured(signals or [], kind="asset")
        event = make_event(structured_json=json.dumps(structured, ensure_ascii=False))
        with mock.patch.object(publish.time, "time", return_value=1_800_000_000):
            return publish.build_payload(
                event, make_analysis() if analysis is None else analysis)


class TechnicalEvidenceLineTests(unittest.TestCase):
    """三类证据行的生成：版本 / 接口 / 资源 + 文案（旧 kind，读库里历史事件时才走）。

    2026-12-10 起 compare 不再产出这些信号，但库里的历史事件仍带着它们；
    publish 侧保留按 kind 拼人话的分支，这组用例守着那条渲染路径。
    """

    def test_version_and_api_lines(self) -> None:
        """版本行按 detail / before→after 生成，接口行带新增 / 移除清单；重复行合并。"""
        fallback = {"kind": "build_meta", "before": "（无）", "after": "2.10.0"}
        removed = {"kind": "api_change", "detail": "接口变化：新增 0 个、移除 2 个",
                   "added": [], "removed": ["/api/v1/a", "/api/v1/b"],
                   "added_count": 0, "removed_count": 2}
        cases = (
            ("build_meta", [BUILD_SIGNAL], ["前端版本：ed0d9096 → 2576f33e"]),
            ("build_meta_fallback", [fallback], ["前端版本：（无） → 2.10.0"]),
            ("api_added", [API_SIGNAL],
             ["接口变化：新增 1 个（POST /api/v1/payments/export）、移除 0 个"]),
            ("api_removed", [removed],
             ["接口变化：新增 0 个、移除 2 个（/api/v1/a、/api/v1/b）"]),
            # 71 个文档页同时换版本：证据区只留一行。
            ("duplicate", [BUILD_SIGNAL, dict(BUILD_SIGNAL), dict(BUILD_SIGNAL)],
             ["前端版本：ed0d9096 → 2576f33e"]),
        )
        for name, signals, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(publish._technical_evidence({}, {}, signals), expected)

    def test_asset_lines(self) -> None:
        """资源行：配对 / 改名 / 增删 / 短哈希 / 同名内容变化 / 扩展名回退。"""
        rename = {"kind": "asset_url", "action": "rename", "ref_kind": "js",
                  "asset": "https://chat.deepseek.com/static/js/main.bbbb.js",
                  "content_verified": True}
        cases = (
            # 旧→新配对：同一个文件换哈希名，写成「旧文件名 → 新文件名」。
            ("paired", [ASSET_ADD, ASSET_REMOVE, VISIBLE_SIGNAL], [
                "脚本资源：main.b2127178f0.js → main.525bbccb8e.js",
                "前端包用户可见文案：新增 12 条、移除 3 条",
            ]),
            ("kinds", [
                {"kind": "asset_url", "action": "add", "ref_kind": "css", "asset": "a.css"},
                {"kind": "asset_url", "action": "add", "ref_kind": "js", "asset": "a.js"},
                {"kind": "asset_url", "action": "remove", "ref_kind": "font",
                 "asset": "a.woff2"},
            ], [
                "脚本资源：a.js（新增）",
                "样式资源：a.css（新增）",
                "字体资源：a.woff2（移除）",
            ]),
            # 重建时资源是「改名」：不能报成新增 / 移除。
            ("rename", [rename], ["脚本资源：main.bbbb.js（改名）"]),
            # 配不上对（真的多了一个 / 少了一个文件）才写新增 / 移除。
            ("unpaired", [
                {"kind": "asset_url", "action": "add", "ref_kind": "js",
                 "asset": "https://chat.deepseek.com/static/js/chunk.11112222.js"},
                {"kind": "asset_url", "action": "remove", "ref_kind": "css",
                 "asset": "https://chat.deepseek.com/static/css/old.33334444.css"},
            ], [
                "脚本资源：chunk.11112222.js（新增）",
                "样式资源：old.33334444.css（移除）",
            ]),
            # 4 位哈希不算内容哈希（D29 口径）：宁可写新增 / 移除，也不猜它们是一对。
            ("short_hash", [
                {"kind": "asset_url", "action": "remove", "ref_kind": "js",
                 "asset": "https://x.test/static/js/main.aaaa.js"},
                {"kind": "asset_url", "action": "add", "ref_kind": "js",
                 "asset": "https://x.test/static/js/main.bbbb.js"},
            ], ["脚本资源：main.aaaa.js（移除）；main.bbbb.js（新增）"]),
            # 文件名没带哈希：同名文件的增删只能说明内容变了，不能写成 a.js → a.js。
            ("same_name", [
                {"kind": "asset_url", "action": "remove", "ref_kind": "js",
                 "asset": "https://x.test/static/js/app.js"},
                {"kind": "asset_url", "action": "add", "ref_kind": "js",
                 "asset": "https://x.test/static/js/app.js"},
            ], ["脚本资源：app.js（内容变化）"]),
            # 文档站那一路的信号不带 ref_kind：按扩展名认脚本 / 样式。
            ("extension_fallback", [
                {"kind": "asset_url", "action": "add",
                 "asset": "https://api-docs.deepseek.com/assets/js/runtime~main.1234abcd.js"},
                {"kind": "asset_url", "action": "add",
                 "asset": "https://api-docs.deepseek.com/assets/css/styles.5678ef90.css"},
            ], [
                "脚本资源：runtime~main.1234abcd.js（新增）",
                "样式资源：styles.5678ef90.css（新增）",
            ]),
        )
        for name, signals, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(publish._technical_evidence({}, {}, signals), expected)

    def test_asset_items_are_capped_per_line(self) -> None:
        """同类资源一次变太多时只列前几项：证据合计上限 20 条，别让一行吃掉版面。"""
        signals = [
            {"kind": "asset_url", "action": "add", "ref_kind": "js",
             "asset": "https://x.test/static/js/m%d.%s.js" % (index, "a" * (8 + index))}
            for index in range(9)
        ]
        lines = publish._technical_evidence({}, {}, signals)
        self.assertEqual(len(lines), 1)
        self.assertIn("另有 3 项", lines[0])
        self.assertNotIn("m8.", lines[0])

    def test_order_is_version_assets_hash_api_visible(self) -> None:
        """证据区顺序：版本 → 资源文件名 → 页面哈希 → 接口 → 文案。"""
        lines = publish._technical_evidence({}, {}, [
            VISIBLE_SIGNAL, ASSET_ADD, API_SIGNAL, BUILD_SIGNAL, PAGE_HTML_SIGNAL])
        self.assertEqual(lines[0], "前端版本：ed0d9096 → 2576f33e")
        self.assertTrue(lines[1].startswith("脚本资源："))
        self.assertTrue(lines[2].startswith("页面 HTML 哈希："))
        self.assertTrue(lines[3].startswith("接口变化："))
        self.assertTrue(lines[4].startswith("前端包用户可见文案："))

    def test_page_html_hash_lines(self) -> None:
        """页面外壳哈希：单页 / 旧值 / 缺哈希跳过 / 多页合并。"""
        missing = {"kind": "page_html", "page": "https://x.test/", "refs_only": True,
                   "detail": "页面外壳变化"}
        other = dict(PAGE_HTML_SIGNAL, page="https://chat.deepseek.com/settings/")
        cases = (
            ("single", [PAGE_HTML_SIGNAL], ["页面 HTML 哈希：8ce8a678"]),
            ("with_old",
             [dict(PAGE_HTML_SIGNAL, before_html_sha="744011f7" + "0" * 56)],
             ["页面 HTML 哈希：744011f7 → 8ce8a678"]),
            ("missing", [missing], []),
            # 整站重建：只写首个页面的哈希，但要说清一共几个页面变了。
            ("multi_page", [PAGE_HTML_SIGNAL, other],
             ["页面 HTML 哈希：8ce8a678（共 2 个页面）"]),
        )
        for name, signals, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(publish._technical_evidence({}, {}, signals), expected)

    def test_structured_carry_is_used_when_signals_missing(self) -> None:
        structured = publish.build_structured([BUILD_SIGNAL, API_SIGNAL], kind="asset")
        self.assertEqual(structured["technical_signals"][0]["kind"], "build_meta")
        lines = publish._technical_evidence({}, structured, None)
        self.assertEqual(len(lines), 2)

    def test_no_line_for_repeated_or_dirty_inputs(self) -> None:
        """AI 已引用 / 未知 kind / 脏输入都不额外造证据行，也不能抛异常。"""
        repeated = make_analysis(1, evidence=[{
            "claim": "版本更新", "quote": "前端版本：ed0d9096 → 2576f33e",
            "locator": "https://chat.deepseek.com/"}])
        cases = (
            ("ai_quoted", repeated, {}, [BUILD_SIGNAL]),
            ("unknown_kinds", {}, {},
             [{"kind": "page_text", "detail": "正文变化"},
              {"kind": "asset_content", "detail": "内容变化"}]),
            ("none_inputs", None, None, None),
            ("signals_not_list", {}, {}, "oops"),
            ("junk_items", {}, {}, [None, 1, "x"]),
        )
        for name, analysis, structured, signals in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    publish._technical_evidence(analysis, structured, signals), [])


class BuildPayloadEvidenceOrderTests(PayloadCase):
    """技术证据在前、AI 引文在后；总数不超过 MAX_EVIDENCE。"""

    def test_technical_lines_come_first(self) -> None:
        payload = self.build(
            signals=[BUILD_SIGNAL, API_SIGNAL, ASSET_ADD, VISIBLE_SIGNAL])
        self.assertEqual(payload["evidence"][:4], [
            "前端版本：ed0d9096 → 2576f33e",
            "脚本资源：main.525bbccb8e.js（新增）",
            "接口变化：新增 1 个（POST /api/v1/payments/export）、移除 0 个",
            "前端包用户可见文案：新增 12 条、移除 3 条",
        ])
        self.assertEqual(payload["evidence"][4],
                         "证据0 ｜ 原文：原文0 ｜ 位置：https://chat.deepseek.com/")

    def test_total_evidence_is_capped(self) -> None:
        payload = self.build(analysis=make_analysis(25),
                             signals=[BUILD_SIGNAL, API_SIGNAL])
        self.assertEqual(len(payload["evidence"]), publish.MAX_EVIDENCE)
        self.assertTrue(payload["evidence"][0].startswith("前端版本："))
        self.assertTrue(payload["evidence"][1].startswith("接口变化："))

    def test_technical_signals_do_not_leak_into_payload(self) -> None:
        payload = self.build(signals=[BUILD_SIGNAL])
        self.assertNotIn("technical_signals", payload["payload"])

    def test_page_url_falls_back_to_technical_signal(self) -> None:
        payload = self.build(analysis=make_analysis(0), signals=[BUILD_SIGNAL])
        self.assertEqual(payload["page_url"], "https://chat.deepseek.com/")

    def test_technical_lines_are_searchable(self) -> None:
        payload = self.build(signals=[BUILD_SIGNAL])
        self.assertIn("前端版本：ed0d9096 → 2576f33e", payload["search_text"])

    def test_no_technical_signals_keeps_old_behaviour(self) -> None:
        payload = self.build()
        self.assertEqual(payload["evidence"][0],
                         "证据0 ｜ 原文：原文0 ｜ 位置：https://chat.deepseek.com/")


class AnalysisTemplatePayloadTests(PayloadCase):
    """判读模板改版（结论 + 逐条影响）：payload.analysis 的字段契约。"""

    def test_conclusion_and_impacts_are_published(self) -> None:
        payload = self.build({
            "level": 2,
            "summary_points": ["要点一", "要点二"],
            "conclusion": "这次只改了导出入口，价格与接口没动。",
            "impacts": ["需要报销的用户：可以导出账单。", "只聊天的用户：不受影响。"],
        })
        analysis = payload["payload"]["analysis"]
        self.assertEqual(analysis["conclusion"], "这次只改了导出入口，价格与接口没动。")
        self.assertEqual(analysis["impacts"],
                         ["需要报销的用户：可以导出账单。", "只聊天的用户：不受影响。"])

    def test_old_events_do_not_get_empty_blocks(self) -> None:
        """老事件没有 conclusion / impacts：不写空字段，站点就不会渲染空块。"""
        analysis = self.build(make_analysis())["payload"]["analysis"]
        self.assertNotIn("conclusion", analysis)
        self.assertNotIn("impacts", analysis)

    def test_top_level_impact_falls_back_to_impacts(self) -> None:
        """新模板只给逐条 impacts 时，RSS 读的顶层 impact 要能拼出一句话；单句优先。"""
        cases = (
            # 只有逐条 impacts：拼成一句话。
            ({"level": 2, "summary_points": ["要点一"],
              "impacts": ["影响一", "影响二"]}, "影响一；影响二"),
            # 单句 impact 与 impacts 同时存在：单句优先。
            ({"level": 2, "summary_points": ["要点一"],
              "impact": "一句话影响。", "impacts": ["影响一"]}, "一句话影响。"),
        )
        for analysis, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(self.build(analysis)["impact"], expected)

    def test_impacts_are_capped(self) -> None:
        payload = self.build({
            "level": 2, "summary_points": ["要点一"],
            "impacts": ["影响" + str(index) for index in range(publish.MAX_IMPACTS + 5)],
        })
        self.assertEqual(len(payload["payload"]["analysis"]["impacts"]), publish.MAX_IMPACTS)

    def test_conclusion_and_impacts_are_searchable(self) -> None:
        payload = self.build({
            "level": 2, "summary_points": ["要点一"],
            "conclusion": "结论：导出入口上线。",
            "impacts": ["报销用户：可导出账单。"],
        })
        self.assertIn("导出入口上线", payload["search_text"])
        self.assertIn("可导出账单", payload["search_text"])

    def test_page_html_hash_survives_structured_carry(self) -> None:
        """page_html 信号要能把 html_sha 带进 structured_json，发布时才拿得到。"""
        structured = publish.build_structured([PAGE_HTML_SIGNAL], kind="asset")
        self.assertEqual(structured["technical_signals"][0]["html_sha"],
                         PAGE_HTML_SIGNAL["html_sha"])
        payload = self.build({"level": 0, "summary_points": ["要点一"]},
                             signals=[PAGE_HTML_SIGNAL])
        self.assertEqual(payload["evidence"][0], "页面 HTML 哈希：8ce8a678")

    def test_multiple_page_html_signals_are_merged(self) -> None:
        """整站重建：几十条 page_html 合成一条，别把技术信号预算吃光。"""
        other = dict(PAGE_HTML_SIGNAL, page="https://chat.deepseek.com/settings/",
                     html_sha="1" * 64)
        structured = publish.build_structured(
            [PAGE_HTML_SIGNAL, other, ASSET_ADD], kind="asset")
        tech = structured["technical_signals"]
        self.assertEqual([item["kind"] for item in tech], ["page_html", "asset_url"])
        self.assertEqual(tech[0]["pages"], 2)
        self.assertEqual(tech[0]["html_sha"], PAGE_HTML_SIGNAL["html_sha"])
        lines = publish._technical_evidence({}, structured, None)
        self.assertEqual(lines[-1], "页面 HTML 哈希：8ce8a678（共 2 个页面）")


# ---------------------------------------------------------------- 比对信号


class CompareHarness(unittest.TestCase):
    """假 fetch：按 URL 直接给响应（同一轮里同一地址只抓一次）。"""

    def setUp(self) -> None:
        self.data_dir = Path.cwd() / ".tmp" / "pipeline-technical-tests" / self._testMethodName
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.conn = store.open_db(self.data_dir / "t.sqlite3")
        fetchmod.clear_round_deadline()

    def tearDown(self) -> None:
        fetchmod.clear_round_deadline()
        self.conn.close()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def run_round(self, task: dict, responses: dict, *, full: bool = False):
        def fake_fetch(url, **kwargs):
            item = responses.get(url)
            if item is None:
                raise AssertionError("没有预期这个地址：" + url)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_json", side_effect=fake_fetch):
            return compare.compare_task(self.conn, task, data_dir=self.data_dir, full=full)


CHAT_URL = "https://chat.deepseek.com/"


def chat_round(commit: str, name: str, js: str,
               body: str = '<div id="root"></div>') -> dict:
    """一轮假响应：页面外壳（带 commit-id 与主脚本引用）+ 主脚本本体。"""
    page = ('<html><head><meta name="commit-id" content="' + commit + '"></head>'
            '<body>' + body
            + '<script src="https://chat.deepseek.com/static/js/main.' + name + '.js"></script>'
            '</body></html>')
    return {
        CHAT_URL: html_response(page),
        "https://chat.deepseek.com/static/js/main." + name + ".js":
            FakeConn(body=js.encode()),
    }


class PageFactSignalTests(CompareHarness):
    """chat 页面：比对层只产出事实（哪个文件变了 / 前后哈希 / 是否纯重建）。

    2026-12-10 起语义信号（前端版本 / 接口清单 / 可见文案 / CSS 规则）全部下线：
    同一批场景现在只断言「文件变了、哈希不同、行数变了、action 是什么」。
    """

    OLD_JS = 'var t="旧提示";fetch("/api/v1/chat/completions")'
    NEW_JS = ('var t="新提示";fetch("/api/v1/chat/completions");'
              'fetch("/api/v1/payments/export")')

    def facts(self, outcome) -> list[dict]:
        return [signal for signal in outcome.signals
                if signal.get("kind") == "file_change"]

    def run_pair(self, first: dict, second: dict):
        """同一任务连跑两轮（第一轮建基线），返回第二轮结果。"""
        task = config.task("chat.page")
        self.run_round(task, first)
        return self.run_round(task, second)

    def test_asset_content_change_is_a_fact(self) -> None:
        """同名脚本内容变了：action=change，前后哈希 / 体积不同。"""
        outcome = self.run_pair(chat_round("ed0d9096", "aaaaaaaa", self.OLD_JS),
                                chat_round("ed0d9096", "aaaaaaaa", self.NEW_JS))
        facts = [fact for fact in self.facts(outcome)
                 if str(fact.get("asset") or "").endswith("main.aaaaaaaa.js")]
        self.assertEqual(len(facts), 1, outcome.signals)
        fact = facts[0]
        self.assertEqual(fact["action"], "change")
        self.assertEqual(fact["page"], CHAT_URL)
        self.assertNotEqual(fact["before_sha"], fact["after_sha"])
        self.assertLess(fact["before_size"], fact["after_size"])
        self.assertNotIn("rebuild", fact)
        self.assertTrue(outcome.complete, outcome.notes)

    def test_page_html_change_is_a_fact(self) -> None:
        """页面外壳真的变了（正文节点不同）：报 page.html 这一行的事实。"""
        outcome = self.run_pair(
            chat_round("ed0d9096", "aaaaaaaa", self.OLD_JS),
            chat_round("ed0d9096", "aaaaaaaa", self.OLD_JS,
                       body='<div id="root">\n<p>新的正文文案</p>\n</div>'))
        facts = [fact for fact in self.facts(outcome)
                 if fact.get("asset") == CHAT_URL]
        self.assertEqual(len(facts), 1, outcome.signals)
        fact = facts[0]
        self.assertEqual(fact["action"], "change")
        self.assertEqual(fact["path"], "page.html")
        self.assertNotEqual(fact["before_sha"], fact["after_sha"])
        # 行数变了也是事实：1 行的空壳 → 3 行的带正文外壳。
        self.assertLess(fact["before_lines"], fact["after_lines"])
        self.assertTrue(outcome.complete, outcome.notes)

    def test_pure_rebuild_is_rename_with_rebuild_flag(self) -> None:
        """只换带哈希的文件名、内容逐字节一致：action=rename + rebuild=True。"""
        outcome = self.run_pair(chat_round("ed0d9096", "aaaaaaaa", self.OLD_JS),
                                chat_round("ed0d9096", "bbbbbbbb", self.OLD_JS))
        rebuilt = [fact for fact in self.facts(outcome) if fact.get("rebuild")]
        self.assertEqual(len(rebuilt), 1, outcome.signals)
        fact = rebuilt[0]
        self.assertEqual(fact["action"], "rename")
        self.assertEqual(fact["renamed_count"], 1)
        self.assertEqual(fact["renamed"], ["main.aaaaaaaa.js → main.bbbbbbbb.js"])
        self.assertTrue(outcome.complete, outcome.notes)

    def test_steady_round_reports_no_fact(self) -> None:
        """稳态轮（内容逐字节相同）：一条事实都不报，也不写新证据版本。"""
        outcome = self.run_pair(chat_round("ed0d9096", "aaaaaaaa", self.OLD_JS),
                                chat_round("ed0d9096", "aaaaaaaa", self.OLD_JS))
        self.assertEqual(outcome.signals, [])
        self.assertEqual(evidence_files(outcome), {})
        self.assertTrue(outcome.complete, outcome.notes)


class I18nDetailEvidenceTests(PayloadCase):
    """语言包逐条明细与文件体积证据行（旧 kind，读库里历史事件时才走）。

    中文文案改写是最常见的变化类型：只给「改值 N 条」等于没说，必须能说出
    「改的是哪一句、从什么改成什么」；资源内容变化至少要给体积前后值。
    """

    def test_i18n_changed_entries_become_evidence_lines(self) -> None:
        signal = {"kind": "i18n_change", "page": "https://www.deepseek.com/harness/",
                  "pack": "Harness 中文", "detail": "语言包文案变化",
                  "added": [], "removed": [],
                  "changed": ["cancelToast：新增值：已取消", "okBtn：确定 → 好的"],
                  "added_count": 0, "removed_count": 0, "changed_count": 2}
        lines = self.build(signals=[signal])["evidence"]
        self.assertIn("Harness 中文 语言包：新增 0 条、移除 0 条、改值 2 条", lines)
        self.assertIn("Harness 中文 语言包改值：cancelToast：新增值：已取消", lines)
        self.assertIn("Harness 中文 语言包改值：okBtn：确定 → 好的", lines)

    def test_i18n_detail_lines_are_capped(self) -> None:
        changed = ["k" + str(index) + "：旧" + str(index) + " → 新" + str(index)
                   for index in range(6)]
        signal = {"kind": "i18n_change", "page": "https://chat.deepseek.com/",
                  "pack": "语言包", "detail": "语言包文案变化",
                  "added": [], "removed": [], "changed": changed,
                  "added_count": 0, "removed_count": 0, "changed_count": len(changed)}
        lines = self.build(signals=[signal])["evidence"]
        detail = [line for line in lines if "语言包改值：" in line]
        self.assertEqual(len(detail), publish._MAX_I18N_DETAIL_LINES)

    def test_asset_content_size_line(self) -> None:
        signal = {"kind": "asset_content",
                  "asset": "https://chat.deepseek.com/static/main.abc12345.js",
                  "before_size": 1_644_301, "after_size": 1_650_982}
        lines = self.build(signals=[signal])["evidence"]
        self.assertIn("文件内容：main.abc12345.js（1,644,301 → 1,650,982 字节）", lines)

    def test_asset_content_without_sizes_adds_no_line(self) -> None:
        signal = {"kind": "asset_content",
                  "asset": "https://chat.deepseek.com/static/main.abc12345.js"}
        lines = self.build(signals=[signal])["evidence"]
        self.assertFalse([line for line in lines if line.startswith("文件内容：")])

    def test_technical_note_and_code_added_reach_site_changes(self) -> None:
        """技术摘要进证据行，代码片段进 changes_detail 的 diff。"""
        signal = {
            "kind": "asset_content",
            "page": "https://chat.deepseek.com/",
            "asset": "https://chat.deepseek.com/static/main.abc12345.js",
            "detail": "main.abc12345.js 内容变化（js，1.6 MB → 1.6 MB）",
            "before_size": 1_674_624, "after_size": 1_679_389,
            "technical_note": "代码级技术变化：新增埋点名 1 个",
            "code_added": ['Q.yA.tracker.info({name:"composeSummary"})'],
            "code_removed": ["var oldField:1"],
        }
        structured = publish.build_structured([signal], kind="asset")
        tech = structured["technical_signals"][0]
        self.assertEqual(tech["technical_note"], "代码级技术变化：新增埋点名 1 个")
        self.assertEqual(tech["code_added"],
                         ['Q.yA.tracker.info({name:"composeSummary"})'])
        self.assertEqual(tech["code_removed"], ["var oldField:1"])
        changes = publish.build_signal_changes([signal], level=1)
        self.assertIn("+Q.yA.tracker.info", changes[0]["diff"])
        self.assertIn("-var oldField:1", changes[0]["diff"])
        lines = publish._technical_evidence({}, structured, None)
        self.assertTrue(any("代码变化：" in line for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
