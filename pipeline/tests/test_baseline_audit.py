"""基线体检测试：生产旧基线形状必须被报告为阻断问题。"""
from __future__ import annotations

import json
import unittest

from pipeline import baseline_audit, config, contract
from pipeline.tests.support import cleanup, temp_dir


class BaselineAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = temp_dir("pipeline-baseline-audit-")
        (self.dir / "baseline").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        cleanup(self.dir)

    def _write(self, task_id: str, payload: dict) -> None:
        (self.dir / "baseline" / (task_id + ".json")).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def _page_baseline(self, **meta) -> dict:
        """干净的页面基线：各用例只写 meta 上的差异，别再各抄一份形状。"""
        return {"task_id": "docs.pages",
                "meta": {"compare_mode": "page", **meta},
                "objects": {config.PRICING_PAGE_URL: {"html_sha": "x"}}}

    def _saved(self, task_id: str = "docs.pages") -> dict:
        return json.loads(
            (self.dir / "baseline" / (task_id + ".json")).read_text(encoding="utf-8"))

    def _audit(self, task_id: str = "docs.pages") -> tuple[list[str], list[str]]:
        return baseline_audit.audit_task(config.task(task_id), self.dir)

    def test_blocking_baseline_shapes(self) -> None:
        task = config.task("docs.pages")
        cases = (
            # 2026-12-07 生产快照原样：页面任务里有 models/versions 非 URL 键。
            ("legacy_model_versions_keys",
             {"task_id": "docs.pages", "meta": {},
              "objects": {"versions": ["DeepSeek-V4-Pro-0813", "DeepSeek-V4.1-Flash-1017"],
                          "models": {"deepseek-flash": "DeepSeek-V4.1-Flash-1017"}}},
             "非 URL 键", "compare_mode"),
            # compare_mode 与当前任务口径不一致。
            ("compare_mode_mismatch", self._page_baseline(compare_mode="model_versions"),
             "当前任务", None),
            # 口径指纹变了（快照在、指纹对不上）。
            ("contract_fingerprint_mismatch",
             self._page_baseline(**{contract.META_KEY: "0" * 64,
                                    contract.SNAPSHOT_KEY: contract.snapshot(task)}),
             "比对口径已变化", None),
        )
        for name, payload, error_needle, warning_needle in cases:
            with self.subTest(case=name):
                self._write("docs.pages", payload)
                errors, warnings = self._audit()
                self.assertTrue(any(error_needle in item for item in errors), errors)
                if warning_needle:
                    self.assertTrue(any(warning_needle in item for item in warnings), warnings)

    def test_clean_page_baseline_passes(self) -> None:
        """干净基线不报错；缺口径指纹 / 还没跑过都只是提醒，不能阻断部署。"""
        # 先跑「还没跑过」，否则上一行写完基线文件就不算没跑过了。
        cases = (("never_run_task", False, "还没跑过"),
                 ("missing_contract_fingerprint", True, "口径指纹"))
        for name, has_baseline, needle in cases:
            with self.subTest(case=name):
                if has_baseline:
                    self._write("docs.pages", self._page_baseline())
                errors, warnings = self._audit()
                self.assertEqual(errors, [])
                self.assertTrue(any(needle in item for item in warnings), warnings)

    def test_empty_baseline_with_marker_is_blocking(self) -> None:
        """R8：标记说建过、文件里一个对象都没有 → 阻断（放过去就是整站重建成基线）。"""
        self._write("docs.pages", {"task_id": "docs.pages",
                                   "meta": {"compare_mode": "page"}, "objects": {}})
        (self.dir / "baseline" / ".initialized.json").write_text(
            json.dumps({"tasks": ["docs.pages"]}), encoding="utf-8")
        errors, _warnings = self._audit()
        self.assertTrue(any("一个对象都没有" in item for item in errors), errors)

    def test_empty_baseline_dir_blocks_the_whole_audit(self) -> None:
        """R8：目录指错（一个基线都没有）时体检必须阻断；--accept-contract 只跳过没跑过的任务。"""
        self.assertEqual(baseline_audit.run(self.dir), 1)
        self.assertEqual(
            baseline_audit.accept_contract(self.dir, ["docs.pages"], confirmed=True), 0)

    def test_accept_contract_stamps_current_hash(self) -> None:
        task = config.task("docs.pages")
        cases = (
            # 干净基线：盖章并记下当前指纹与快照。
            ("clean_baseline", self._page_baseline(**{contract.META_KEY: contract.fingerprint(task)})),
            # 只有口径不一致、结构没问题时才放过并盖章；分类靠 code，不靠提示语前缀。
            ("contract_mismatch_only",
             self._page_baseline(**{contract.META_KEY: "0" * 64,
                                    contract.SNAPSHOT_KEY: contract.snapshot(task)})),
        )
        for name, payload in cases:
            with self.subTest(case=name):
                self._write("docs.pages", payload)
                self.assertEqual(
                    baseline_audit.accept_contract(self.dir, ["docs.pages"], confirmed=True), 0)
                saved = self._saved()["meta"]
                self.assertEqual(saved.get(contract.META_KEY), contract.fingerprint(task))
                self.assertTrue(saved.get(contract.SNAPSHOT_KEY))

    def test_accept_contract_requires_provenance_before_any_write(self) -> None:
        for field in ("compare_mode", contract.META_KEY):
            with self.subTest(missing=field):
                first = self._page_baseline(**{contract.META_KEY: "0" * 64})
                second = {"task_id": "chat.page", "objects": {"https://chat.deepseek.com/": {}},
                          "meta": {"compare_mode": config.task("chat.page")["compare"],
                                   contract.META_KEY: "0" * 64}}
                del second["meta"][field]
                self._write("docs.pages", first)
                self._write("chat.page", second)
                self.assertEqual(baseline_audit.accept_contract(
                    self.dir, ["docs.pages", "chat.page"], confirmed=True), 1)
                self.assertEqual(self._saved(), first)
                self.assertEqual(self._saved("chat.page"), second)

    def test_accept_contract_refuses_unsafe_states(self) -> None:
        cases = (
            # 不带 --yes 只列计划：盖章等于宣布「新口径已验证」，误触代价是假事件。
            ("without_confirmation", {}, ["docs.pages"], False, 1),
            # 结构坏（compare_mode 不一致）的基线不能被 --accept-contract 盖章放过。
            ("structural_error", {"compare_mode": "model_versions"}, ["docs.pages"], True, 1),
            # 未知任务 id 直接算错。
            ("unknown_task", {}, ["no.such.task"], True, 1),
        )
        for name, meta, tasks, confirmed, expected in cases:
            with self.subTest(case=name):
                self._write("docs.pages", self._page_baseline(**meta))
                self.assertEqual(
                    baseline_audit.accept_contract(self.dir, tasks, confirmed=confirmed), expected)
                self.assertNotIn(contract.META_KEY, self._saved()["meta"])


if __name__ == "__main__":
    unittest.main()
