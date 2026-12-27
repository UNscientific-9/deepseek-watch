"""config.py 的测试：来源枚举、任务完整性、频率、字段语义。

这些是硬契约：改坏了线上就会少一个来源、抓错地方、或者让级别静默降级。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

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
    "fingerprint.fp": 600,
    "fingerprint.balance": 600,
}


class SourceContractTests(unittest.TestCase):
    def test_six_sources_exact(self):
        expected = ("docs", "chat", "platform", "harness", "app", "fingerprint")
        self.assertEqual(config.ALL_SOURCES, expected)
        self.assertEqual(config.SOURCE_ORDER, config.ALL_SOURCES)

    def test_unknown_source_rejected(self):
        for lookup in (lambda: config.source("twitter"), lambda: config.task("docs.nope")):
            with self.assertRaises(KeyError):
                lookup()


class TaskContractTests(unittest.TestCase):
    def test_task_ids_unique_and_prefixed(self):
        ids = [task["id"] for _sid, task in config.ALL_TASKS]
        self.assertEqual(len(ids), len(set(ids)), f"任务 id 重复：{ids}")
        self.assertEqual(tuple(ids), config.TASK_IDS)
        for sid, task in config.ALL_TASKS:
            self.assertTrue(task["id"].startswith(sid + "."), task["id"])

    def test_task_fields_are_known(self):
        """配置的 kind 和 rules 的信号 kind 是两个词表，混用会让级别静默降成 1 级。"""
        for _sid, task in config.ALL_TASKS:
            with self.subTest(task=task["id"]):
                self.assertIn(task["compare"], config.COMPARE_KINDS)
                self.assertTrue(task["label"])
                self.assertTrue(task["allowed_hosts"])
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
    def test_allowed_hosts_are_bare_domains(self):
        """裸域 deepseek.com 会让 *.deepseek.com 全部放行，白名单就失去意义。"""
        for _sid, task in config.ALL_TASKS:
            self.assertNotIn("deepseek.com", task["allowed_hosts"], task["id"])
            for host in task["allowed_hosts"]:
                for bad in ("://", "/", ":"):
                    self.assertNotIn(bad, host, host)
                self.assertEqual(host, host.lower(), host)

    def test_task_cannot_borrow_other_sources_hosts(self):
        """宣传页的任务不许顺手抓 GitHub（白名单放宽是安全边界问题）。"""
        harness_page = config.task("harness.page")["allowed_hosts"]
        self.assertNotIn("api.github.com", harness_page)
        self.assertNotIn("registry.npmjs.org", harness_page)
        self.assertNotIn("chat.deepseek.com", config.task("docs.pages")["allowed_hosts"])

    def test_all_urls_https_and_whitelisted(self):
        from pipeline import fetch

        for _sid, task in config.ALL_TASKS:
            # 任务里所有会真正联网抓的 URL：入口 / sitemap / 全量接口 / 额外页 / feed / 渠道。
            urls = [task[key] for key in ("url", "sitemap", "full_url") if task.get(key)]
            urls.extend(task.get("extra_pages") or ())
            urls.extend(task.get("data_urls") or ())
            urls.extend(feed[2] for feed in task.get("feeds") or ())
            urls.extend(ch.get("url") for ch in task.get("channels") or () if ch.get("url"))
            for url in urls:
                self.assertTrue(fetch.validate_url(url, allowed_hosts=task["allowed_hosts"]).hostname,
                                f"{task['id']} 抓不了 {url}")


class AppAndDshTests(unittest.TestCase):
    def test_app_platforms_split(self):
        # 刻意写字面量而不是 import 模块常量：常量被误删 / 写错时这条要能红。
        platforms = {ch["platform"] for ch in config.task("app.versions")["channels"]}
        self.assertEqual(platforms, {"ios", "android"})

    def test_apk_channel_uses_head(self):
        """官方安装包 22.4MB，用 GET 必然撞 4MB 上限让 App 来源永久失败。"""
        channels = {ch["channel"]: ch for ch in config.task("app.versions")["channels"]}
        self.assertEqual(channels["official-apk"]["method"], "HEAD")
        self.assertFalse(channels["official-apk"]["gives_version"])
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
        for field, cap in (("max_models", 8), ("max_paid_requests_per_round", 12)):
            self.assertLessEqual(api[field], cap, field)

    def test_fingerprint_seed_models_are_real_api_ids(self):
        """2026-12-04：旧别名 deepseek-chat / deepseek-reasoner 都命中默认模型，必须换成真实 ID。"""
        self.assertEqual(config.FINGERPRINT_SEED_MODELS, ("deepseek-flash", "deepseek-v4-pro"))
        self.assertEqual(config.FINGERPRINT_LEGACY_MODELS, ("deepseek-chat", "deepseek-reasoner"))

    def test_pricing_url_keeps_trailing_slash(self):
        self.assertTrue(config.PRICING_PAGE_URL.endswith("/"))


class FingerprintSwitchTests(unittest.TestCase):
    """指纹付费探针总开关：默认关闭，只有 1/true/yes/on 才开启。"""

    def _enabled(self, raw: str) -> bool:
        with mock.patch.dict("os.environ", {config.FINGERPRINT_SWITCH_ENV: raw}, clear=False):
            return config.fingerprint_probe_enabled()

    def test_default_is_off(self):
        self.assertFalse(self._enabled(""))

    def test_truthy_values(self):
        for raw in ("1", "true", " TRUE ", "yes", "on", "On"):
            self.assertTrue(self._enabled(raw), raw)

    def test_falsey_values(self):
        for raw in ("0", "false", "no", "off", "enabled", "  "):
            self.assertFalse(self._enabled(raw), raw)


class FingerprintObserverModeTests(unittest.TestCase):
    """观测点模式开关：默认 auto；未知值直接报错，不静默当默认。"""

    def _mode(self, raw: str) -> str:
        with mock.patch.dict("os.environ", {config.FINGERPRINT_OBSERVER_MODE_ENV: raw}, clear=False):
            return config.fingerprint_observer_mode()

    def test_default_is_auto(self):
        self.assertEqual(self._mode(""), "auto")

    def test_values_and_chinese_aliases(self):
        for raw, expected in (("auto", "auto"), ("concurrent", "concurrent"),
                              ("rotate", "rotate"), ("并发", "concurrent"), ("轮流", "rotate")):
            self.assertEqual(self._mode(raw), expected, raw)

    def test_unknown_value_raises(self):
        with self.assertRaises(ValueError):
            config.parse_fingerprint_observer_mode("everywhere")


class EnvIntTests(unittest.TestCase):
    """_env_int：空值 / 纯空白按「没配置」用默认值，正常整数照常解析。"""

    NAME = "PIPELINE_TEST_ENV_INT"

    def test_env_int(self):
        cases = (("unset", None, 7), ("blank", "", 7), ("spaces", "   ", 7),
                 ("tab_newline", "\t\n", 7), ("int", "12", 12))
        for name, raw, expected in cases:
            with self.subTest(case=name):
                env = {} if raw is None else {self.NAME: raw}
                with mock.patch.dict(os.environ, env, clear=raw is None):
                    self.assertEqual(config._env_int(self.NAME, 7), expected)


class DataDirTests(unittest.TestCase):
    def test_drive_root_paths_are_rejected(self):
        if os.name != "nt":
            self.skipTest("只在 Windows 上校验盘符根")
        # "C:" 不是绝对路径，但会拼出「C 盘当前目录」这种不可预期位置。
        for path in ("/var/lib/deepseek-watch", "E:\\var", "C:", "C:foo"):
            self.assertTrue(config.looks_like_drive_root(path), path)
        self.assertFalse(config.looks_like_drive_root(config.DEFAULT_DATA_DIR))

    def test_resolve_data_dir_prefers_explicit(self):
        explicit = Path.cwd() / ".tmp" / "pipeline-test-data"
        self.assertEqual(config.resolve_data_dir(explicit), explicit)

    def test_default_data_dir_is_inside_repo_on_windows(self):
        if os.name != "nt":
            self.skipTest("只在 Windows 上校验默认目录")
        repo_root = Path(__file__).resolve().parents[2]
        self.assertIn(str(repo_root), str(config.DEFAULT_DATA_DIR))

    def test_default_data_dir_posix_branch(self):
        """POSIX 分支默认 /var/lib/deepseek-pipeline。

        Windows 的 Path 分隔符是反斜杠，直接比字符串会误报；统一用
        as_posix() 比，两个平台都能跑。
        """
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.dict(os.environ, {"PIPELINE_DATA_DIR": ""}, clear=False):
            self.assertEqual(config._default_data_dir().as_posix(),
                             "/var/lib/deepseek-pipeline")


if __name__ == "__main__":
    unittest.main()
