"""任务口径指纹：同一份口径稳定、相关字段变了必须变、调度字段不影响。"""
from __future__ import annotations

import unittest
from unittest import mock

from pipeline import config, contract


class ContractFingerprintTests(unittest.TestCase):
    # 12 个任务的口径指纹。批次一「只搬清单、不改口径」时逐字不变；批次二有意改了
    # 三个清单任务（docs.pages / app.versions / harness.desktop）：抓取白名单
    # allowed_hosts 不再算口径（加监控域名不该走 D50），app 渠道多了 date_pattern。
    # 其余九个任务的指纹必须继续逐字不变。
    EXPECTED_FINGERPRINTS = {
        "docs.pages": "479070afd7fd4aff47a3331c0b003eb8cf9d55c734dc2a8241c6b0510ae37f22",
        "chat.page": "578dcb3785e8f3cabf256262661d349beaf4034f2ec271b579d52c13d4f7869b",
        "platform.page": "9599cbeae3e0e227f4c7cadfcfc0de283b22a7b8a1fbf3a4f81096567c056cdd",
        "harness.page": "b26a942c224b2ff0f72d34772fc5f657bff4495a159161831bab0e4cc78196a5",
        "harness.release": "243ae12cd05087fcf24bfd7b49ca43ec612c8f064bff76e4e8d7fb99f6c55999",
        "harness.npm": "86cd1c05ba0ba3528b8ef17daeca9d7e40ad30000dfd5408e7a25ec25d350790",
        "harness.commits": "7b109091e8c19bf7b50af2426de356e25983db7224122278f1bab052c2feb678",
        "harness.desktop": "0c248574c3703b1e51d91195be1f3389c20eeac97a2b7140f4ba6c04bf4ed6c1",
        "app.versions": "1ffc5af50a10058d9c2153ef4e0c639fc6ca7729565e27527cc175e41cbbcc4d",
        "fingerprint.catalog": "9a2c1ba81781884859f5be66794d523ba54ddb15afdaf6f8ddf5e91bf5a265b3",
        "fingerprint.fp": "6ab6da6d738c75cfd95d2f66d988554df269d8999170c9a8ac969abb8fb67d8a",
        "fingerprint.balance": "b7d56708e3a44476492d5f39dee3fe6fd359371aef16f16280f3254c9110eb6a",
    }

    def test_batch_one_keeps_all_task_fingerprints(self) -> None:
        with mock.patch.object(contract, "CONTRACT_VERSION", 2):
            actual = {task["id"]: contract.fingerprint(task) for _sid, task in config.ALL_TASKS}
        self.assertEqual(actual, self.EXPECTED_FINGERPRINTS)
        self.assertEqual(contract.CONTRACT_VERSION, 5)
        for _sid, task in config.ALL_TASKS:
            self.assertNotEqual(contract.fingerprint(task), actual[task["id"]], task["id"])

    def test_fingerprint_is_stable_across_key_order(self) -> None:
        task = config.task("docs.pages")
        reordered = dict(reversed(list(task.items())))
        self.assertEqual(contract.fingerprint(task), contract.fingerprint(reordered))
        self.assertEqual(len(contract.fingerprint(task)), 64)

    def test_irrelevant_fields_do_not_change_fingerprint(self) -> None:
        task = config.task("docs.pages")
        changes = (
            # 调度字段（间隔 / 显示名）不参与口径。
            ("interval_and_label", {"interval_seconds": int(task["interval_seconds"]) + 300,
                                    "label": "换个显示名"}),
            # 配置页增删由 page handler 的 config_pages 保护，不靠口径指纹。
            ("extra_pages", {"extra_pages": tuple(task.get("extra_pages") or ()) + (
                "https://api-docs.deepseek.com/new-page/",)}),
        )
        for name, patch in changes:
            with self.subTest(case=name):
                self.assertEqual(contract.fingerprint(task),
                                 contract.fingerprint(dict(task, **patch)))

    def test_catalog_task_ignores_allowed_hosts(self) -> None:
        """批次二：清单任务加一个监控域名不算改口径，不必走 D50 迁移。"""
        task = config.task("docs.pages")
        changed = dict(task, allowed_hosts=tuple(task["allowed_hosts"]) + ("new.example.com",))
        self.assertEqual(contract.fingerprint(task), contract.fingerprint(changed))

    def test_non_catalog_task_keeps_allowed_hosts(self) -> None:
        """不在清单里的任务仍按原样把白名单算进口径，别把闸门放宽到全仓。"""
        task = config.task("harness.release")
        changed = dict(task, allowed_hosts=tuple(task["allowed_hosts"]) + ("new.example.com",))
        self.assertNotEqual(contract.fingerprint(task), contract.fingerprint(changed))

    def test_comparison_limit_change_fingerprint(self) -> None:
        task = config.task("harness.page")
        changed = dict(task)
        changed["max_assets"] = int(task.get("max_assets") or 0) + 1
        self.assertNotEqual(contract.fingerprint(task), contract.fingerprint(changed))

    def test_contract_version_bump_invalidates_and_is_explained(self) -> None:
        task = config.task("docs.pages")
        before = contract.fingerprint(task)
        meta = self._stamped(task)
        old = contract.CONTRACT_VERSION
        try:
            contract.CONTRACT_VERSION = old + 1
            self.assertNotEqual(before, contract.fingerprint(task))
            self.assertIn("口径版本", contract.check(task, meta))
        finally:
            contract.CONTRACT_VERSION = old

    def test_callable_field_is_stable_not_memory_address(self) -> None:
        """platform_banner_url 是函数：快照必须记模块名，不能记 <function at 0x...>。"""
        snapshot = contract.snapshot(config.task("platform.page"))
        self.assertTrue(str(snapshot.get("banner_url")).startswith(
            "callable:pipeline.config.platform_banner_url"), snapshot.get("banner_url"))
        self.assertNotIn("0x", str(snapshot.get("banner_url")))

    def test_changed_fields_names_the_field(self) -> None:
        task = config.task("chat.page")
        meta = self._stamped(task)
        changed = dict(task)
        changed["mirror"] = not bool(task.get("mirror"))
        message = contract.check(changed, meta)
        self.assertIn("mirror", message)
        self.assertIn("D50", message)

    def test_check_is_silent_when_contract_matches(self) -> None:
        task = config.task("docs.pages")
        cases = (("missing_hash_is_legacy_compatible", {}),
                 ("matching_contract_is_silent", self._stamped(task)))
        for name, meta in cases:
            with self.subTest(case=name):
                self.assertEqual(contract.check(task, meta), "")

    def test_stamp_writes_hash_and_snapshot_together(self) -> None:
        """哈希与快照必须成对写：只有一半的基线会让闸门判不出「哪几个字段变了」。"""
        task = config.task("harness.page")
        meta: dict = {}
        contract.stamp(meta, task)
        self.assertEqual(meta[contract.META_KEY], contract.fingerprint(task))
        self.assertEqual(meta[contract.SNAPSHOT_KEY], contract.snapshot(task))
        self.assertEqual(contract.check(task, meta), "")

    def _stamped(self, task: dict) -> dict:
        meta: dict = {}
        contract.stamp(meta, task)
        return meta


if __name__ == "__main__":
    unittest.main()
