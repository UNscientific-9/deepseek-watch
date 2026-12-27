# -*- coding: utf-8 -*-
"""judge_policy 自测：任务分级不误判，未知任务绝不降级成 direct。

用户 2026-12-10 拍板（简化后两档）：
  - 机械变化（GitHub Release / npm / 提交 / 桌面端 / 模型目录 / 价格页版本 / 余额 / App 版本）走 direct；
  - 其余全部走 model：重点页面与普通 docs 页面不再区分（原 deep / light 两档合并）。
"""

from __future__ import annotations

import unittest

from pipeline import config, judge_policy


def package(task_id: str, signals=None) -> dict:
    return {"task_id": task_id, "source": str(task_id).split(".")[0],
            "signals": list(signals or [])}


class PolicyCase(unittest.TestCase):
    """一批任务的分级结果断言：一个任务一个 subTest，失败能定位到具体任务。"""

    def assertLevel(self, expected: str, *task_ids: str) -> None:
        for task_id in task_ids:
            with self.subTest(task_id=task_id):
                self.assertEqual(judge_policy.classify(package(task_id)), expected)


class ModelTaskTests(PolicyCase):
    def test_key_pages_are_model(self):
        self.assertLevel(judge_policy.MODEL, "platform.page", "chat.page", "harness.page")

    def test_docs_pages_are_model_regardless_of_homepage(self):
        # 原 deep / light 区分的唯一依据就是页面地址；两档合并后首页与普通页同属 model。
        for url in ("https://www.deepseek.com/", "https://www.deepseek.com/zh/",
                    "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
                    "https://www.deepseek.com/news/"):
            with self.subTest(url=url):
                signal = {"kind": "page_text", "page": url, "detail": "正文变化"}
                self.assertEqual(judge_policy.classify(package("docs.pages", [signal])),
                                 judge_policy.MODEL)

    def test_docs_package_without_signals_is_model(self):
        self.assertLevel(judge_policy.MODEL, "docs.pages")


class DirectTaskTests(PolicyCase):
    DIRECT_TASKS = ("harness.release", "harness.npm", "harness.commits", "harness.desktop",
                    "fingerprint.catalog", "fingerprint.balance", "app.versions")

    def test_direct_tasks(self):
        self.assertLevel(judge_policy.DIRECT, *self.DIRECT_TASKS)

    def test_fingerprint_fp_stays_direct_branch(self):
        # 指纹有独立的 deterministic 分支（finalize 先判指纹包再走本策略）；
        # 这里按「不调模型」归类为 direct，不改变既有文案链路。
        self.assertLevel(judge_policy.DIRECT, "fingerprint.fp")


class UnknownTaskTests(PolicyCase):
    def test_unknown_task_is_not_direct(self):
        for task_id in ("mystery.page", "docs.unknown", "", "harness.new_task"):
            with self.subTest(task_id=task_id):
                result = judge_policy.classify(
                    package(task_id, [{"kind": "release", "detail": "x"}]))
                self.assertNotEqual(result, judge_policy.DIRECT)
                self.assertEqual(result, judge_policy.MODEL)

    def test_broken_package_is_not_direct(self):
        for value in (None, {}, "不是包", 123, {"task_id": None}, {"signals": "坏"}):
            with self.subTest(value=value):
                self.assertEqual(judge_policy.classify(value), judge_policy.MODEL)

    def test_task_id_case_and_whitespace_is_normalized(self):
        self.assertLevel(judge_policy.MODEL, "  Platform.Page  ")
        self.assertLevel(judge_policy.DIRECT, "HARNESS.RELEASE")


class RemovedLevelTests(unittest.TestCase):
    def test_deep_light_and_homepage_helpers_are_gone(self):
        """两档合并后不应再出现旧符号，防止有人把首页判断加回来。"""
        for name in ("DEEP", "LIGHT", "DEEP_TASKS", "DOCS_TASK",
                     "has_homepage_signal", "is_homepage"):
            self.assertFalse(hasattr(judge_policy, name), name)


class AllConfigTasksTests(PolicyCase):
    def test_every_configured_task_has_a_known_level(self):
        allowed = {judge_policy.DIRECT, judge_policy.MODEL}
        for task_id in config.TASK_IDS:
            with self.subTest(task_id=task_id):
                self.assertIn(judge_policy.classify(package(task_id)), allowed)

    def test_only_known_tasks_are_direct(self):
        direct = {task_id for task_id in config.TASK_IDS
                  if judge_policy.classify(package(task_id)) == judge_policy.DIRECT}
        self.assertEqual(direct, set(DirectTaskTests.DIRECT_TASKS) | {"fingerprint.fp"})


if __name__ == "__main__":
    unittest.main()
