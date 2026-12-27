"""监控清单的加载、校验与注入测试。"""
from __future__ import annotations

import copy
import unittest

from pipeline import config
from pipeline.monitoring import CatalogError, apply_catalog
from pipeline.monitoring.pages import normalize_page_url, normalize_page_urls


class CatalogFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sources = copy.deepcopy(config._BASE_SOURCES)
        self.catalog = copy.deepcopy(config.CATALOG)

    def apply(self) -> dict:
        return apply_catalog(self.sources, self.catalog)

    def channel(self, name: str) -> dict:
        return next(item for item in self.catalog["tasks"]["app.versions"]["channels"]
                    if item["channel"] == name)

    def test_real_catalog_matches_existing_task_shape(self) -> None:
        sources = self.apply()
        docs = {task["id"]: task for task in sources["docs"]["tasks"]}["docs.pages"]
        app = {task["id"]: task for task in sources["app"]["tasks"]}["app.versions"]
        desktop = {task["id"]: task for task in sources["harness"]["tasks"]}["harness.desktop"]
        docs_entry = self.catalog["tasks"]["docs.pages"]
        self.assertEqual(docs["extra_pages"], tuple(
            normalize_page_url(page["url"])
            for page in docs_entry["extra_pages"] if page.get("enabled", True)))
        self.assertEqual(docs["exclude_pages"], tuple(
            normalize_page_url(url) for url in docs_entry["exclude_pages"]))
        app_entry = self.catalog["tasks"]["app.versions"]
        self.assertEqual([item["channel"] for item in app["channels"]],
                         [item["channel"] for item in app_entry["channels"]
                          if item.get("enabled", True)])
        desktop_entry = self.catalog["tasks"]["harness.desktop"]
        self.assertEqual(desktop["feeds"], tuple(
            (feed["platform"], feed["channel"], feed["url"])
            for feed in desktop_entry["feeds"] if feed.get("enabled", True)))

    def test_disabled_page_is_not_injected(self) -> None:
        page = self.catalog["tasks"]["docs.pages"]["extra_pages"][0]
        page["enabled"] = False
        docs = {task["id"]: task for task in self.apply()["docs"]["tasks"]}["docs.pages"]
        self.assertNotIn(page["url"], docs["extra_pages"])

    def test_same_page_cannot_be_extra_and_excluded(self) -> None:
        page = self.catalog["tasks"]["docs.pages"]["extra_pages"][0]["url"]
        self.catalog["tasks"]["docs.pages"]["exclude_pages"] = [page]
        with self.assertRaises(CatalogError):
            self.apply()

    def test_unknown_task_is_rejected(self) -> None:
        self.catalog["tasks"]["unknown.task"] = {}
        with self.assertRaises(CatalogError):
            self.apply()

    def test_missing_task_is_rejected(self) -> None:
        del self.catalog["tasks"]["harness.desktop"]
        with self.assertRaises(CatalogError):
            self.apply()

    def test_invalid_channel_fields_are_rejected(self) -> None:
        for channel, fields in (
            ("app-store", {"version_pattern": "("}),
            ("app-store", {"version_pattern": r"版本\s*\d+\.\d+"}),
            ("app-store", {"date_pattern": r"\d{4}-\d{2}-\d{2}"}),
            ("app-store", {"unknown": True}),
            ("official-apk", {"gives_version": True, "version_pattern": r"版本\s*(\d+\.\d+)"}),
        ):
            with self.subTest(channel=channel, fields=fields), self.assertRaises(CatalogError):
                self.catalog = copy.deepcopy(config.CATALOG)
                self.channel(channel).update(fields)
                self.apply()

    def test_date_pattern_is_injected_into_channel(self) -> None:
        """批次二：清单里的 date_pattern 要进任务，新增商店不必再改 Python。"""
        self.channel("xiaomi")["date_pattern"] = r"更新于(\d{4}-\d{2}-\d{2})"
        app = {task["id"]: task for task in self.apply()["app"]["tasks"]}["app.versions"]
        xiaomi = next(item for item in app["channels"] if item["channel"] == "xiaomi")
        self.assertEqual(xiaomi["date_pattern"], r"更新于(\d{4}-\d{2}-\d{2})")

    def test_platform_enums_match_config(self) -> None:
        """渠道基线自愈按 config 的平台枚举摘键，两边不一致会摘错基线。"""
        self.assertEqual(tuple(config.APP_PLATFORMS), ("ios", "android"))
        self.assertEqual(tuple(config.DESKTOP_PLATFORMS), ("win-x64", "mac-arm64"))

    def test_unsafe_feed_urls_are_rejected(self) -> None:
        for url in ("https://download.deepseek.com:8443/a.yml",
                    "http://download.deepseek.com/a.yml", "https://1.2.3.4/a.yml"):
            with self.subTest(url=url), self.assertRaises(CatalogError):
                self.catalog = copy.deepcopy(config.CATALOG)
                task = self.catalog["tasks"]["harness.desktop"]
                if "1.2.3.4" in url:
                    task["extra_hosts"] = ["1.2.3.4"]
                task["feeds"][0]["url"] = url
                self.apply()

    def test_extra_and_exclude_conflict_after_normalization(self) -> None:
        docs = self.catalog["tasks"]["docs.pages"]
        docs["extra_pages"].append(
            {"url": "https://api-docs.deepseek.com/news/", "enabled": True})
        docs["exclude_pages"] = ["https://api-docs.deepseek.com/zh-cn/news/"]
        with self.assertRaises(CatalogError):
            self.apply()

    def test_page_urls_keep_first_seen_order_after_normalization(self) -> None:
        base = "https://api-docs.deepseek.com"
        urls = (base + path for path in ["/b", "/a/", "/zh-cn/b/", "/sitemap.xml", "/c"])
        self.assertEqual(normalize_page_urls(urls), (
            base + "/zh-cn/b/", base + "/zh-cn/a/", base + "/zh-cn/c/"))

    def test_extra_page_is_normalized(self) -> None:
        self.catalog["tasks"]["docs.pages"]["extra_pages"].append(
            {"url": "https://www.deepseek.com/updates", "enabled": True})
        docs = {task["id"]: task for task in self.apply()["docs"]["tasks"]}["docs.pages"]
        self.assertIn("https://www.deepseek.com/updates/", docs["extra_pages"])

    def test_duplicate_channel_is_rejected(self) -> None:
        channels = self.catalog["tasks"]["app.versions"]["channels"]
        channels.append(copy.deepcopy(channels[1]))
        with self.assertRaises(CatalogError):
            self.apply()

    def test_extra_host_must_be_bare_domain(self) -> None:
        self.catalog["tasks"]["docs.pages"]["extra_hosts"] = ["https://evil.example"]
        with self.assertRaises(CatalogError):
            self.apply()

    def test_config_accessors_do_not_share_nested_channel_dicts(self) -> None:
        first = config.task("app.versions")
        first["channels"][0]["url"] = "https://evil.example/"
        second = config.task("app.versions")
        self.assertNotEqual(second["channels"][0]["url"], "https://evil.example/")


if __name__ == "__main__":
    unittest.main()
