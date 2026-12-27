"""publish 的模型快照字段与非页面事件 page_url 自测（审计 P1#8 / P1#9）。

保护两件事：
  1. 模型快照必须带 main 的 P2-19 字段（catalog_checked_at / catalog_last_error /
     catalog_fail_streak / catalog_incomplete_streak 与每模型 version）：站点状态页的
     目录面板和 /healthz 的 catalog_failing 直接读它们，缺了就是「永远正常」的假绿；
  2. 每条上站事件都要有可点的「打开原始页面」：AI 引文 → 技术信号 → 变化明细 →
     结构化字段 → 官方入口页。审计判定非 page_text 事件（前端资源 / App / npm /
     桌面端 / 模型目录）的 locator 里没有 URL，按钮会整块消失。
     站点会把非法 page_url 当成整条事件拒收（watchcloud/src/ingest.js:196-198），
     所以兜底值只能是完整的 https 官方地址，不能是站内相对路径。

全程不联网：只走 build_payload / build_heartbeat 两个纯组装入口。
"""

from __future__ import annotations

import json
import shutil
import unittest
import uuid
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from pipeline import compare, config, publish, store

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"
CREATED_AT = "2026-12-03T10:00:00+08:00"

# 与 publish._OFFICIAL_PAGE_HOSTS 同口径，但这里独立写死：测试要能发现
# 「白名单被悄悄放宽成任意域名」这种改动。
OFFICIAL_HOSTS = set(
    "api-docs.deepseek.com www.deepseek.com cdn.deepseek.com "
    "chat.deepseek.com platform.deepseek.com "
    "fe-static.deepseek.com apps.apple.com sj.qq.com app.mi.com "
    "download.deepseek.com api.github.com registry.npmjs.org github.com "
    "www.npmjs.com".split())

# main 的 watchsite/collect.py:_models_snapshot 产出的快照字段（P2-19 后）。
MAIN_SNAPSHOT_FIELDS = set(
    "checked_at catalog_checked_at catalog_available catalog_last_error "
    "catalog_fail_streak catalog_incomplete_streak models last_change".split())
# 2026-12-11 起不再有「价格页版本」列：价格页由 docs.pages 监控，不再单独抽版本号。
MAIN_MODEL_FIELDS = set(
    "id fingerprint fingerprint_checked_at first_seen in_catalog".split())


def make_event(**overrides) -> dict:
    event = {
        "id": "pipeline:docs:docs.pages:abc123:20261203",
        "source": "docs",
        "kind": "page",
        "level": 2,
        "created_at": CREATED_AT,
    }
    event.update(overrides)
    return event


def make_analysis(evidence: list | None = None, **overrides) -> dict:
    analysis = {
        "level": 2,
        "summary_points": ["文档站有一处文案变化"],
        "analysis": {"sections": [{"title": "变化", "text": "文案从 A 变成 B。"}]},
        "impact": "影响说明",
        "advice": "建议说明",
        "evidence": [] if evidence is None else evidence,
    }
    analysis.update(overrides)
    return analysis


# 每类事件在库里留下的信号（compare 侧产出）与真实采集形状一致：
# 只有 page_text 的信号带 page 地址，其它类别的信号里没有页面 URL。
SIGNAL_CASES = {
    "page": {"source": "docs", "signals": [
        {"kind": "page_text", "page": "https://api-docs.deepseek.com/zh-cn/api/list-models",
         "before": "旧正文", "after": "新正文"}]},
    "asset": {"source": "chat", "signals": [
        {"kind": "asset_url", "action": "add",
         "asset": "https://chat.deepseek.com/static/app.abc123.js"},
        {"kind": "build_meta", "page": "https://chat.deepseek.com/",
         "field": "commit-id", "before": "aaa", "after": "bbb"}]},
    "app": {"source": "app", "signals": [
        {"kind": "app_version", "platform": "android", "version": "1.2.3",
         "sources": ["android/tencent"], "detail": "android tencent 1.2.2 → 1.2.3"}]},
    "desktop": {"source": "harness", "signals": [
        {"kind": "desktop_release", "platform": "win-x64", "version": "1.1",
         "release_date": "2026-12-01", "detail": "win-x64/stable 版本 1.0 → 1.1",
         "download_url": "https://download.deepseek.com/dsh-desk/win-x64/DSH-1.1.exe"}]},
    "release": {"source": "harness", "signals": [
        {"kind": "release", "tag": "v0.1.3-alpha.2", "detail": "新版本 v0.1.3-alpha.2",
         "release_note": {"blocks": [{"type": "bullet", "text": "修复问题"}]}}]},
    "npm": {"source": "harness", "signals": [
        {"kind": "release", "detail": "npm latest → 0.1.3-alpha.2"}]},
    "commits": {"source": "harness", "signals": [
        {"kind": "commits", "sha": "abc123", "previous_sha": "def456",
         "detail": "DSH 仓库有新的提交"}]},
    "catalog": {"source": "fingerprint", "signals": [
        {"kind": "catalog_change", "detail": "模型目录变化：新增 ['deepseek-v5']，下线 []"}]},
    "fingerprint": {"source": "fingerprint", "signals": [
        {"kind": "fingerprint_change", "before": "aaa", "after": "bbb",
         "detail": "deepseek-chat 指纹 aaa → bbb"}]},
    "model_versions": {"source": "fingerprint", "signals": [
        {"kind": "model_version_change", "detail": "价格页出现新版本：DeepSeek-V5"}]},
}


class PageUrlTests(unittest.TestCase):
    """B9 / 审计 P1#8：非 page_text 事件不能丢「打开原始页面」。"""

    def _payload(self, kind: str, evidence: list | None) -> dict:
        case = SIGNAL_CASES[kind]
        structured = publish.build_structured(case["signals"], kind=kind)
        changes = publish.build_signal_changes(case["signals"], level=2)
        event = make_event(
            id="pipeline:" + case["source"] + ":" + kind + ":sig:20261203",
            source=case["source"], kind=kind,
            structured_json=json.dumps(structured, ensure_ascii=False),
        )
        return publish.build_payload(event, make_analysis(evidence), changes=changes)

    def assertOfficialUrl(self, url: str) -> None:
        """page_url 必须是完整 https 官方地址（站点会整条拒收非法值）。"""
        parts = urlsplit(url)
        self.assertEqual(parts.scheme, "https", "page_url 必须是 https：" + url)
        self.assertIn(parts.hostname, OFFICIAL_HOSTS, "page_url 不是官方域名：" + url)
        self.assertTrue(parts.path.startswith("/"), "page_url 不能是相对路径：" + url)

    def test_official_page_hosts_include_catalog_allowed_hosts(self) -> None:
        for task_id in ("docs.pages", "app.versions", "harness.desktop"):
            allowed = set(config.task(task_id)["allowed_hosts"])
            self.assertTrue(allowed <= publish._OFFICIAL_PAGE_HOSTS, task_id)

    def test_every_kind_has_official_page_url_without_ai_evidence(self) -> None:
        """审计核心：AI 只给「signal:0 说明」这类 locator 时，按钮不能消失。"""
        # 每行：原方法名 / 该场景下 AI 给的证据。
        cases = (
            # 只给「signal:0 说明」这类 locator：取不到页面地址，必须走兜底入口。
            ("test_every_kind_has_official_page_url_without_ai_evidence",
             [{"claim": "变化", "quote": "原文", "locator": "signal:0 说明"}]),
            # AI 一条证据都没给（evidence 为空）时也必须能点进来源页。
            ("test_every_kind_has_official_page_url_without_any_evidence", []),
        )
        for name, evidence in cases:
            for kind in SIGNAL_CASES:
                with self.subTest(case=name, kind=kind):
                    payload = self._payload(kind, evidence)
                    self.assertTrue(payload["page_url"], kind + " 的 page_url 为空")
                    self.assertOfficialUrl(payload["page_url"])

    def test_legacy_event_without_changes_still_gets_page_url(self) -> None:
        """老事件没有 changes_json 时走 AI 证据兜底，page_url 仍要有官方入口。"""
        event = make_event(kind="page", source="harness",
                           structured_json="{}")
        payload = publish.build_payload(event, make_analysis([]), changes=None)
        self.assertEqual(payload["page_url"], "https://www.deepseek.com/harness/")

    def test_ai_official_url_wins(self) -> None:
        """AI 引文里本来就有官方页面地址时，优先用它的（证据指向哪里就跳哪里）。"""
        url = "https://api-docs.deepseek.com/zh-cn/api/list-models"
        payload = self._payload("page", [{"claim": "变化", "quote": "原文",
                                          "locator": "signal:0 page:" + url + " 第 12 行"}])
        self.assertEqual(payload["page_url"], url)

    def test_ai_non_official_or_insecure_url_is_ignored(self) -> None:
        """AI 引文里夹带站外链接 / http 地址时不能直接当 page_url 上站。"""
        for locator in ("signal:0 https://example.com/phish 第 1 行",
                        "signal:0 http://api-docs.deepseek.com/zh-cn/ 第 1 行"):
            with self.subTest(locator=locator):
                payload = self._payload("catalog", [
                    {"claim": "变化", "quote": "原文", "locator": locator}])
                self.assertNotIn("example.com", payload["page_url"])
                self.assertOfficialUrl(payload["page_url"])

        # 畸形地址（未闭合的 IPv6 方括号）不能让整条事件变成「payload 不合法」。
        with self.subTest(case="test_malformed_url_does_not_break_publishing"):
            broken = self._payload("catalog", [{
                "claim": "变化", "quote": "原文", "locator": "signal:0 https://[bad 第 1 行"}])
            self.assertOfficialUrl(broken["page_url"])

        # AI 引文常见写法是「…/pricing/，第 12 行」：中文标点不能粘进链接。
        with self.subTest(case="test_url_glued_to_chinese_punctuation_is_trimmed"):
            locator = ("signal:0 page:https://api-docs.deepseek.com/zh-cn/"
                       "quick_start/pricing/，第 12 行")
            trimmed = self._payload("catalog", [
                {"claim": "变化", "quote": "原文", "locator": locator}])
            self.assertEqual(
                trimmed["page_url"],
                "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/")

    def test_page_url_priority(self) -> None:
        """结构化字段里的官方地址 > 发版 tag 拼的 GitHub 地址 > 官方入口页。"""
        # 每行：kind / 期望的 page_url。
        cases = (
            # App 商店链接 / 桌面端下载链接本身就是官方地址，优先于入口页。
            ("app", "https://sj.qq.com/appdetail/com.deepseek.chat"),
            ("desktop",
             "https://download.deepseek.com/dsh-desk/win-x64/DSH-1.1.exe"),
            ("release",
             "https://github.com/deepseek-ai/deepseek-harness/releases/tag/v0.1.3-alpha.2"),
            # 目录 / 指纹 / 版本类信号没有自己的页面：一律回落到价格页。
            ("catalog", "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"),
            ("fingerprint", "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"),
            ("model_versions",
             "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"),
        )
        for kind, expected in cases:
            with self.subTest(case="test_structured_fields_feed_page_url", kind=kind):
                self.assertEqual(self._payload(kind, [])["page_url"], expected)


class DbCase(unittest.TestCase):
    """独立临时库 + 干净心跳环境：两个类共用同一套夹具。"""

    def setUp(self) -> None:
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / "test.db")

    def tearDown(self) -> None:
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)


class ModelsSnapshotTests(DbCase):
    """B8 / 审计 P1#9：快照字段与 main 一致，目录失败信息要能上站。"""

    # ------------------------------------------------------------ 夹具

    def _seed_baselines(self, *, last_change=None) -> None:
        catalog = compare.Baseline("fingerprint.catalog", self.dir)
        catalog.put("models", ["deepseek-chat", "deepseek-reasoner"])
        catalog.meta["first_seen"] = {"deepseek-chat": "2026-12-01T00:00:00+08:00"}
        if last_change is not None:
            catalog.meta["last_change"] = last_change
        catalog.save()
        probes = compare.Baseline("fingerprint.fp", self.dir)
        probes.put("probes", {"deepseek-chat": "fp_abc123"})
        probes.save()
        store.state_set(self.db, "last_run:fingerprint.catalog",
                        "2026-12-03T09:55:00+08:00")
        store.state_set(self.db, "last_run:fingerprint.fp",
                        "2026-12-03T09:30:00+08:00")

    def _set_task_status(self, status: str, *, error: str = "",
                         stamp: str = "2026-12-03T10:00:00+08:00") -> None:
        """走公开 API 写任务状态；时间戳用 mock 固定，才能测「同一轮只计一次」。"""
        with mock.patch.object(store, "now_iso", return_value=stamp):
            store.set_task_status(self.db, publish.CATALOG_TASK_ID, status, error=error)

    def _snapshot(self) -> dict:
        body = publish.build_heartbeat(self.db, self.dir)
        return body["meta"]["models_snapshot"]

    # ------------------------------------------------------------ 字段契约

    def test_snapshot_fields_match_main(self) -> None:
        self._seed_baselines()
        snapshot = self._snapshot()
        self.assertEqual(set(snapshot), MAIN_SNAPSHOT_FIELDS)
        self.assertEqual(snapshot["catalog_checked_at"], snapshot["checked_at"])
        self.assertEqual(snapshot["catalog_fail_streak"], 0)
        self.assertEqual(snapshot["catalog_incomplete_streak"], 0)
        self.assertEqual(snapshot["catalog_last_error"], "")
        for row in snapshot["models"]:
            self.assertEqual(set(row), MAIN_MODEL_FIELDS)
        rows = {row["id"]: row for row in snapshot["models"]}
        self.assertEqual(rows["deepseek-chat"]["fingerprint"], "fp_abc123")
        self.assertEqual(rows["deepseek-chat"]["first_seen"],
                         "2026-12-01T00:00:00+08:00")

    def test_snapshot_is_plain_json_for_ingest(self) -> None:
        """快照要能直接塞进心跳 JSON（站点按 JSON.stringify 计长度）。"""
        self._seed_baselines()
        snapshot = self._snapshot()
        self.assertIsInstance(snapshot["catalog_fail_streak"], int)
        self.assertIsInstance(snapshot["catalog_incomplete_streak"], int)
        self.assertIsInstance(snapshot["catalog_last_error"], str)
        json.dumps(snapshot, ensure_ascii=False)

    def test_last_change_comes_from_catalog_meta(self) -> None:
        """状态页「最近目录变化」：compare 写进基线 meta 的目录变化要能上站。"""
        change = {"at": "2026-12-03T09:55:00+08:00",
                  "added": ["deepseek-v4-pro"], "removed": ["deepseek-v3"]}
        self._seed_baselines(last_change=change)
        self.assertEqual(self._snapshot()["last_change"], change)

        # 没变化过就是 null：站点显示「无（与上次相同）」，不能编造时间。
        with self.subTest(case="test_last_change_is_none_without_meta"):
            self._seed_baselines()
            self.assertIsNone(self._snapshot()["last_change"])

        # 脏 meta 不能让心跳炸掉：形状不对就当没变化。
        with self.subTest(case="test_last_change_ignores_malformed_meta"):
            for bad in ("x", [], {"added": "not-a-list"},
                        {"at": "", "added": [], "removed": []}):
                self._seed_baselines(last_change=bad)
                self.assertIsNone(self._snapshot()["last_change"], bad)

        # 站点只展示前几条：超过 20 个模型的变化列表要截断。
        with self.subTest(case="test_last_change_clips_long_lists"):
            self._seed_baselines(last_change={
                "at": "2026-12-03T09:55:00+08:00",
                "added": ["m" + str(index) for index in range(30)],
                "removed": [],
            })
            clipped = self._snapshot()["last_change"]
            self.assertEqual(len(clipped["added"]), 20)
            self.assertEqual(clipped["added"][0], "m0")

    # 2026-12-11 R18：价格页不再单独建任务，「价格页版本」列与它的三条映射用例一并
    # 下线——价格页由 docs.pages 监控，一处变化只出一条事件。

    # ------------------------------------------------------------ 失败计数

    def test_fail_streak_counts_each_round_once(self) -> None:
        self._seed_baselines()
        self._set_task_status("error", error="ApiError: HTTP 401 未授权")
        snapshot = self._snapshot()
        self.assertEqual(snapshot["catalog_fail_streak"], 1)
        self.assertEqual(snapshot["catalog_last_error"], "ApiError: HTTP 401 未授权")

        # 同一份任务结果被下一轮心跳再读一次：不能重复计数。
        self.assertEqual(self._snapshot()["catalog_fail_streak"], 1)

        self._set_task_status("error", error="ApiError: HTTP 401 未授权",
                              stamp="2026-12-03T10:05:00+08:00")
        self.assertEqual(self._snapshot()["catalog_fail_streak"], 2)

    def test_incomplete_page_counts_as_incomplete_not_failure(self) -> None:
        """残页保护与 main 同口径：只加 incomplete_streak，不算一次失败。"""
        self._seed_baselines()
        self._set_task_status(
            "error", error="模型目录疑似残页（旧基线 2 个，本次只返回 1 个），保留旧基线")
        snapshot = self._snapshot()
        self.assertEqual(snapshot["catalog_incomplete_streak"], 1)
        self.assertEqual(snapshot["catalog_fail_streak"], 0)
        self.assertIn("残页", snapshot["catalog_last_error"])

    def test_success_clears_streaks_and_error(self) -> None:
        self._seed_baselines()
        self._set_task_status("error", error="ApiError: HTTP 500")
        self._set_task_status("ok", stamp="2026-12-03T10:05:00+08:00")
        snapshot = self._snapshot()
        self.assertEqual(snapshot["catalog_fail_streak"], 0)
        self.assertEqual(snapshot["catalog_incomplete_streak"], 0)
        self.assertEqual(snapshot["catalog_last_error"], "")

    def test_unconfigured_task_does_not_reset_streak(self) -> None:
        """没配 API key 的「未启用」是 warn：既不算成功也不算失败，不许把 streak 洗白。"""
        self._seed_baselines()
        self._set_task_status("error", error="ApiError: HTTP 500")
        self.assertEqual(self._snapshot()["catalog_fail_streak"], 1)
        self._set_task_status("warn", stamp="2026-12-03T10:05:00+08:00")
        snapshot = self._snapshot()
        self.assertEqual(snapshot["catalog_fail_streak"], 1)
        self.assertEqual(snapshot["catalog_last_error"], "ApiError: HTTP 500")

    def test_snapshot_omitted_without_catalog(self) -> None:
        """还没有目录时不许推空快照（站点会保留上一份完整目录）。"""
        body = publish.build_heartbeat(self.db, self.dir)
        self.assertNotIn("models_snapshot", body["meta"])


class CollectionErrorsTests(DbCase):
    """站点状态页「采集异常」：没有错误也要推空数组，否则旧值永远清不掉。"""

    def _errors(self) -> list[dict]:
        return publish.build_heartbeat(self.db, self.dir)["meta"]["collection_errors"]

    def test_empty_errors_are_still_pushed(self) -> None:
        """切正式后第一轮必须显式推 []，站点才会清掉旧 watchsite 留下的错误。"""
        self.assertEqual(self._errors(), [])

    def test_task_error_carries_source_and_label(self) -> None:
        store.set_task_status(self.db, "docs.pages", "error",
                              error="FetchError: 连接超时")
        store.set_task_status(self.db, "chat.page", "error",
                              error="FetchError: HTTP 403")
        store.set_task_status(self.db, "platform.page", "ok")
        errors = self._errors()
        self.assertEqual(len(errors), 2)
        self.assertEqual(errors[0]["source"], "官方文档")
        self.assertIn("文档站全部页面", errors[0]["detail"])
        self.assertIn("连接超时", errors[0]["detail"])
        self.assertEqual(errors[1]["source"], "Chat 网页")
        self.assertIn("HTTP 403", errors[1]["detail"])

    def test_source_error_falls_back_when_task_has_no_error(self) -> None:
        store.set_source_status(self.db, "docs", "error", error="整轮抓取失败")
        self.assertEqual(self._errors(), [
            {"source": "官方文档", "detail": "整轮抓取失败"},
        ])

    def test_source_fallback_does_not_duplicate_task_error(self) -> None:
        store.set_task_status(self.db, "docs.pages", "error", error="单页失败")
        store.set_source_status(self.db, "docs", "error", error="来源级失败")
        errors = self._errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("单页失败", errors[0]["detail"])

    def test_detail_is_clipped(self) -> None:
        store.set_task_status(self.db, "docs.pages", "error", error="x" * 5000)
        errors = self._errors()
        self.assertEqual(len(errors), 1)
        self.assertLessEqual(len(errors[0]["detail"]), 1000)


if __name__ == "__main__":
    unittest.main()
