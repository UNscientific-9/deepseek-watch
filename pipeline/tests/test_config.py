"""config.py 的测试：来源枚举、任务完整性、频率、字段语义。

这些是硬契约：改坏了线上就会少一个来源、抓错地方、或者让级别静默降级。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from pipeline import config

# 口径 D13 + 现状：每个任务的间隔都要在这里写明，新增任务不填就报错。
EXPECTED_INTERVALS = {
    "docs.pages": 300,
    "chat.page": 300,
    "platform.page": 300,
    "harness.page": 1800,
    "harness.release": 300,
    "harness.npm": 300,
    "harness.commits": 300,
    "harness.desktop": 300,
    "app.versions": 1800,
    "fingerprint.catalog": 300,
    "fingerprint.fp": 1800,
    "fingerprint.balance": 600,
    "fingerprint.versions": 1800,
}


def urls_of(task: dict) -> list[str]:
    """任务里所有会真正联网抓的 URL。"""
    urls: list[str] = []
    for key in ("url", "sitemap", "full_url"):
        if task.get(key):
            urls.append(task[key])
    urls.extend(task.get("extra_pages") or ())
    urls.extend(task.get("data_urls") or ())
    urls.extend(feed[2] for feed in task.get("feeds") or ())
    urls.extend(ch.get("url") for ch in task.get("channels") or () if ch.get("url"))
    return urls


class SourceContractTests(unittest.TestCase):
    def test_six_sources_exact(self):
        self.assertEqual(config.ALL_SOURCES,
                         ("docs", "chat", "platform", "harness", "app", "fingerprint"))
        self.assertEqual(config.SOURCE_ORDER, config.ALL_SOURCES)

    def test_unknown_source_rejected(self):
        with self.assertRaises(KeyError):
            config.source("twitter")
        with self.assertRaises(KeyError):
            config.task("docs.nope")


class TaskContractTests(unittest.TestCase):
    def test_task_ids_unique_and_prefixed(self):
        ids = [task["id"] for _sid, task in config.ALL_TASKS]
        self.assertEqual(len(ids), len(set(ids)), f"任务 id 重复：{ids}")
        self.assertEqual(tuple(ids), config.TASK_IDS)
        for sid, task in config.ALL_TASKS:
            self.assertTrue(task["id"].startswith(sid + "."), task["id"])

    def test_every_task_has_known_compare_kind(self):
        for _sid, task in config.ALL_TASKS:
            self.assertIn(task["compare"], config.COMPARE_KINDS, task["id"])
            self.assertTrue(task["label"], task["id"])
            self.assertTrue(task["allowed_hosts"], task["id"])

    def test_tasks_do_not_reuse_rules_kind_name(self):
        """配置的 kind 和 rules 的信号 kind 是两个词表，混用会让级别静默降成 1 级。"""
        for _sid, task in config.ALL_TASKS:
            self.assertNotIn("kind", task, f"{task['id']} 仍在使用 kind 字段")

    def test_intervals_are_explicitly_locked(self):
        actual = {task["id"]: task["interval_seconds"] for _sid, task in config.ALL_TASKS}
        self.assertEqual(actual, EXPECTED_INTERVALS)

    def test_config_accessors_return_copies(self):
        """改返回值不能污染全局配置。"""
        task = config.task("docs.pages")
        task["allowed_hosts"] = ("evil.example",)
        self.assertIn("api-docs.deepseek.com", config.task("docs.pages")["allowed_hosts"])
        source = config.source("docs")
        source["tasks"][0]["interval_seconds"] = 1
        self.assertEqual(config.task("docs.pages")["interval_seconds"], 300)


class WhitelistTests(unittest.TestCase):
    def test_hosts_are_bare_domains(self):
        for _sid, task in config.ALL_TASKS:
            for host in task["allowed_hosts"]:
                self.assertNotIn("://", host, host)
                self.assertNotIn("/", host, host)
                self.assertNotIn(":", host, host)
                self.assertEqual(host, host.lower(), host)

    def test_no_bare_parent_domain(self):
        """裸域 deepseek.com 会让 *.deepseek.com 全部放行，白名单就失去意义。"""
        for _sid, task in config.ALL_TASKS:
            self.assertNotIn("deepseek.com", task["allowed_hosts"], task["id"])

    def test_task_cannot_borrow_other_sources_hosts(self):
        """宣传页的任务不许顺手抓 GitHub（白名单放宽是安全边界问题）。"""
        harness_page = config.task("harness.page")["allowed_hosts"]
        self.assertNotIn("api.github.com", harness_page)
        self.assertNotIn("registry.npmjs.org", harness_page)
        docs = config.task("docs.pages")["allowed_hosts"]
        self.assertNotIn("chat.deepseek.com", docs)

    def test_all_urls_https_and_whitelisted(self):
        from pipeline import fetch

        for _sid, task in config.ALL_TASKS:
            for url in urls_of(task):
                self.assertTrue(fetch.validate_url(url, allowed_hosts=task["allowed_hosts"]).hostname,
                                f"{task['id']} 抓不了 {url}")


class AppAndDshTests(unittest.TestCase):
    def test_app_platforms_split(self):
        platforms = {ch["platform"] for ch in config.task("app.versions")["channels"]}
        self.assertEqual(platforms, set(config.APP_PLATFORMS))

    def test_apk_channel_uses_head(self):
        """官方安装包 22.4MB，用 GET 必然撞 4MB 上限让 App 来源永久失败。"""
        channels = {ch["channel"]: ch for ch in config.task("app.versions")["channels"]}
        apk = channels["official-apk"]
        self.assertEqual(apk["method"], "HEAD")
        self.assertFalse(apk["gives_version"])
        for name, ch in channels.items():
            self.assertIn(ch["method"], ("GET", "HEAD"), name)
            if name != "official-apk":
                self.assertTrue(ch["gives_version"], name)

    def test_release_polls_full_page(self):
        """只取 10 条会把更早的 release 永久挡在第一页之外（漏报）。"""
        self.assertEqual(config.RELEASE_PAGE_SIZE, 100)
        self.assertIn("per_page=100", config.task("harness.release")["url"])

    def test_npm_has_two_tiers(self):
        task = config.task("harness.npm")
        self.assertTrue(task["url"].endswith("/dist-tags"))
        self.assertIn("%40deepseek-ai%2Fdsh", task["full_url"])
        self.assertGreater(task["full_interval_seconds"], task["interval_seconds"])

    def test_fingerprint_tasks_declare_api_and_missing_key(self):
        for task_id in ("fingerprint.catalog", "fingerprint.fp", "fingerprint.balance"):
            task = config.task(task_id)
            api = task["api"]
            # 钉字面量：比 config.API_HOST 自己等于同义反复，域名改错也照样绿——
            # 这个值决定了 Authorization: Bearer 发到哪个域名。
            self.assertEqual(api["host"], "api.deepseek.com", task_id)
            self.assertTrue(api["path"].startswith("/"), task_id)
            self.assertEqual(api["auth"], "api_key", task_id)
            self.assertEqual(api["key_env"], config.API_KEY_ENV, task_id)
            # 没配 key 算跳过、不算失败（D28），也不能显示成正常（D8）。
            self.assertEqual(task["missing_key"], "skip", task_id)

    def test_paid_probe_has_hard_caps(self):
        api = config.task("fingerprint.fp")["api"]
        self.assertTrue(api["paid"])
        self.assertLessEqual(api["max_models"], 8)
        self.assertLessEqual(api["max_paid_requests_per_round"], 12)

    def test_pricing_url_keeps_trailing_slash(self):
        self.assertTrue(config.PRICING_PAGE_URL.endswith("/"))


class DataDirTests(unittest.TestCase):
    def test_bundle_vault_is_not_derived_from_new_data_dir(self):
        """旧版正文只存在于旧 webwatch 的状态目录里，不能从新目录派生。"""
        self.assertNotIn(str(config.DEFAULT_DATA_DIR), str(config.LEGACY_BUNDLE_VAULT_DIR))

    def test_drive_root_paths_are_rejected(self):
        if os.name != "nt":
            self.skipTest("只在 Windows 上校验盘符根")
        self.assertTrue(config.looks_like_drive_root("/var/lib/deepseek-watch"))
        self.assertTrue(config.looks_like_drive_root("E:\\var"))
        # "C:" 不是绝对路径，但会拼出「C 盘当前目录」这种不可预期位置。
        self.assertTrue(config.looks_like_drive_root("C:"))
        self.assertTrue(config.looks_like_drive_root("C:foo"))
        self.assertFalse(config.looks_like_drive_root(config.DEFAULT_DATA_DIR))

    def test_resolve_data_dir_prefers_explicit(self):
        explicit = Path.cwd() / ".tmp" / "pipeline-test-data"
        self.assertEqual(config.resolve_data_dir(explicit), explicit)

    def test_default_data_dir_is_inside_repo_on_windows(self):
        if os.name != "nt":
            self.skipTest("只在 Windows 上校验默认目录")
        repo_root = Path(__file__).resolve().parents[2]
        self.assertIn(str(repo_root), str(config.DEFAULT_DATA_DIR))


if __name__ == "__main__":
    unittest.main()
