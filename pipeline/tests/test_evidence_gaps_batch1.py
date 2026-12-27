"""证据缺口第一批修复的回归（审计 S1 / S3 / S5）。

对应 `.tmp/audit-mech/report.md` 的 G03 / G04 / G07 / G08 / G13。2026-12-10 起
语义信号层下线，其中两条口径随信号种类一起删除（G03 语言包未核对、
G07 CSS 变量差），本文件只留还在的口径：

  1. G04 / S5：页面引用的前端文件超过核对上限时，原来只写 note、不写 results，
     于是 `Outcome.complete` 仍为 True、来源仍显示 ok——D24 / D49 明写
     「绝不写成没有变化」。现在必须落一条 STATUS_TRUNCATED，本轮判「没比完」。
  2. G08 / S3：信号里已有、但没登记进 texts 的字段（改名清单 / 发版日志条目），
     AI 一引用就被校验器打回。
  3. G13 / S1：指纹只给 12 位十六进制前缀，config.FP_PLAINTEXTS 这张明文表没接线；
     未收录时必须原样显示前缀并标注「未收录」，绝不猜。

已删除（连测试类一起）：G03 语言包（`_compare_locale_packs` / `pipeline/i18n_packs.py`
下线）、G07 CSS 变量差（`css_change` / `_css_var_delta` / `_page_css_diff_signal` 下线）。
"""

from __future__ import annotations

import hashlib
import shutil
import unittest
from pathlib import Path
from unittest import mock

from pipeline import compare, config, fetch as fetchmod, judge, store
from pipeline.tests.test_compare import FakeConn, html_response


class _TempDataDir(unittest.TestCase):
    """数据目录固定落在仓库 .tmp 下（系统临时目录在沙箱里删不掉）。"""

    def setUp(self) -> None:
        self.data_dir = Path.cwd() / ".tmp" / "pipeline-evidence-gaps" / self._testMethodName
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.conn = store.open_db(self.data_dir / "t.sqlite3")
        fetchmod.clear_round_deadline()

    def tearDown(self) -> None:
        fetchmod.clear_round_deadline()
        self.conn.close()
        shutil.rmtree(self.data_dir, ignore_errors=True)


# ---------------------------------------------------------------- S5：资源超上限

class PageAssetTruncatedTests(_TempDataDir):
    """G04：引用超过 _MAX_VERIFY_FILES 个前端文件时，complete 必须为 false。"""

    SITEMAP = '<urlset><url><loc>https://api-docs.deepseek.com/a/</loc></url></urlset>'

    def _xml(self):
        return html_response(self.SITEMAP, headers={"Content-Type": "application/xml"})

    def _page(self) -> str:
        count = compare._MAX_VERIFY_FILES + 1
        refs = ["https://api-docs.deepseek.com/zh-cn/assets/js/chunk"
                + str(index) + ".js" for index in range(count)]
        return ('<html><body><p>正文内容足够长足够长足够长足够长足够长。</p>'
                + "".join('<script src="' + ref + '"></script>' for ref in refs)
                + "</body></html>")

    def _run(self) -> compare.Outcome:
        task = config.task("docs.pages")
        task["extra_pages"] = ()
        page = self._page()
        order = [self._xml(), html_response(page)]

        def fake_fetch(url, **kwargs):
            if order:
                item = order.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item
            return FakeConn(body=b"var a=1;")

        with mock.patch.object(fetchmod, "fetch", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_with_retry", side_effect=fake_fetch), \
                mock.patch.object(fetchmod, "fetch_json", side_effect=fake_fetch):
            return compare.compare_task(self.conn, task, data_dir=self.data_dir)

    def test_more_than_limit_makes_round_incomplete(self) -> None:
        self._run()  # 首轮建基线
        outcome = self._run()
        self.assertFalse(outcome.complete,
                         "只核对了前 " + str(compare._MAX_VERIFY_FILES) + " 个，不许判「完整」")
        truncated = [r for r in outcome.results if r.status == compare.STATUS_TRUNCATED]
        self.assertEqual(len(truncated), 1, [r.key for r in outcome.results])
        # sitemap 里的英文路径会被映射成 /zh-cn 中文页，键用的是真实抓取的 URL。
        self.assertEqual(truncated[0].key,
                         "https://api-docs.deepseek.com/zh-cn/a/#assets")
        self.assertIn("本轮只核对前 " + str(compare._MAX_VERIFY_FILES) + " 个",
                      truncated[0].detail)
        self.assertIn("不能判「资源没变化」", truncated[0].detail)
        # 覆盖率本身是满的：这一轮的不完整来自「截断」这个状态，不是漏比页面。
        self.assertEqual(outcome.covered, outcome.total)


# ---------------------------------------------------------------- S3：texts 登记

class SignalTextsRegistrationTests(unittest.TestCase):
    """G08 / S3：信号里有、texts 里没有的字段，AI 引用会被校验器打回。

    CSS 变量（css_change）与重复次数（frontend_visible）这两类语义信号已下线，
    对应的登记用例随之删除；改名清单现在挂在变化事实（file_change / rename）上，
    仍然必须能逐字引用，否则 AI 引用旧文件名就会被校验器打回。
    """

    def texts(self, signal: dict) -> dict:
        texts, _truncated = judge._collect_texts([(0, signal)])
        return texts

    def test_renamed_items_are_citable(self) -> None:
        signal = {"kind": "file_change", "action": "rename", "asset": "new.js",
                  "path": "old.js → new.js", "rebuild": True,
                  "detail": "前端资源改名 2 个",
                  "renamed": ["old.js → new.js", "old2.css → new2.css"],
                  "renamed_count": 2}
        texts = self.texts(signal)
        self.assertEqual(texts["signal:0 改名 第 1 项"], "old.js → new.js")
        self.assertEqual(texts["signal:0 改名 第 2 项"], "old2.css → new2.css")

    def test_release_note_blocks_are_citable(self) -> None:
        signal = {"kind": "release", "version": "v0.1.4", "detail": "新版本 v0.1.4",
                  "release_note": {"blocks": [
                      {"type": "heading", "text": "新功能"},
                      {"type": "bullet", "text": "支持自定义主题"},
                  ]}}
        texts = self.texts(signal)
        self.assertEqual(texts["signal:0 更新日志 第 1 条"], "新功能")
        self.assertEqual(texts["signal:0 更新日志 第 2 条"], "支持自定义主题")

# ---------------------------------------------------------------- S1：指纹明文

class FingerprintPlaintextTests(_TempDataDir):
    """G13 / S1：指纹接上 config.FP_PLAINTEXTS，detail 写「旧明文 → 新明文」。"""

    OLD = "fp_dsv41f_1017_prod0820_fp8_kvcache_20260402_fp"
    NEW = "fp_v41f_0908_prod0820_fp8_kvcache_20260402_fp"

    def task(self) -> dict:
        task = config.task("fingerprint.fp")
        task["api"] = dict(task["api"])
        task["api"].update({"max_models": 2, "max_paid_requests_per_round": 4,
                            "fallback_path": ""})
        return task

    def run_probes(self, flash_value: str) -> compare.Outcome:
        def fake_request(path, **kwargs):
            model = (kwargs.get("payload") or {}).get("model")
            if model == "deepseek-flash":
                return {"system_fingerprint": flash_value}
            return {"system_fingerprint": "fp_other_unlisted"}

        with mock.patch.object(compare.api, "api_key", return_value="k"), \
                mock.patch.object(compare.api, "request", side_effect=fake_request):
            return compare.compare_task(self.conn, self.task(), data_dir=self.data_dir)

    @staticmethod
    def md5(value: str) -> str:
        return hashlib.md5(value.encode("utf-8")).hexdigest()

    def test_plaintext_mapping(self) -> None:
        self.assertEqual(compare._fp_plaintext(self.OLD), self.OLD)
        self.assertEqual(compare._fp_plaintext(self.md5(self.OLD)), self.OLD)
        self.assertEqual(compare._fp_plaintext("未知指纹"), "")
        self.assertEqual(compare._fp_plaintext(""), "")

    def test_detail_and_fields_carry_plaintext(self) -> None:
        self.run_probes(self.md5(self.OLD))
        outcome = self.run_probes(self.md5(self.NEW))
        signals = [s for s in outcome.signals if s.get("kind") == "fingerprint_change"]
        self.assertEqual(len(signals), 1, outcome.signals)
        signal = signals[0]
        self.assertIn(self.OLD, signal["detail"])
        self.assertIn(self.NEW, signal["detail"])
        self.assertEqual(signal["detail"],
                         "deepseek-flash 指纹 " + self.OLD + " → " + self.NEW)
        self.assertEqual(signal["before_plain"], self.OLD)
        self.assertEqual(signal["after_plain"], self.NEW)
        # 原始 MD5 仍然保留：证据 / 总账要能对回接口返回值。
        self.assertEqual(signal["before"], self.md5(self.OLD))
        self.assertEqual(signal["after"], self.md5(self.NEW))

    def test_unlisted_fingerprint_is_marked_not_guessed(self) -> None:
        self.run_probes("a" * 32)
        outcome = self.run_probes("b" * 32)
        signal = [s for s in outcome.signals
                  if s.get("kind") == "fingerprint_change"][0]
        self.assertIn("aaaaaaaaaaaa…", signal["detail"])
        self.assertIn("bbbbbbbbbbbb…", signal["detail"])
        self.assertNotIn("未收录", signal["detail"])
        self.assertEqual(signal["before_plain"], "")
        self.assertEqual(signal["after_plain"], "")
        self.assertNotIn(self.OLD, signal["detail"])


if __name__ == "__main__":
    unittest.main()
