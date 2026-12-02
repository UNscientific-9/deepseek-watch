"""统一规则引擎自测：覆盖四个级别与各来源的典型信号。"""

from __future__ import annotations

import unittest

from pipeline import rules
from pipeline.levels import (LEVEL_IMPORTANT, LEVEL_MINOR, LEVEL_NOISE,
                             LEVEL_NOTABLE)


class RulesTest(unittest.TestCase):
    KEY = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
    REG = "https://api-docs.deepseek.com/zh-cn/guides/vision/"
    HOME = "https://www.deepseek.com/zh/"

    def sig(self, kind, page=None, **kw):
        d = {"kind": kind, "page": page or self.REG}
        d.update(kw)
        return d

    # ---- 文档站正文 ----
    def test_price_page_text_is_important(self):
        r = rules.decide([self.sig("page_text", self.KEY, before="13.5 元", after="15 元",
                                   detail="价格行 13.5→15")])
        self.assertEqual(r["level"], LEVEL_IMPORTANT)

    def test_regular_page_substantive_text_is_notable(self):
        r = rules.decide([self.sig("page_text", before="a" * 200, after="b" * 200)])
        self.assertEqual(r["level"], LEVEL_NOTABLE)

    def test_regular_page_mentioning_price_is_important(self):
        r = rules.decide([self.sig("page_text", before="x", after="输出 15 元/百万 tokens")])
        self.assertEqual(r["level"], LEVEL_IMPORTANT)

    def test_small_wording_change_is_minor(self):
        r = rules.decide([self.sig("page_text", before="把的改为", after="把的改為了")])
        self.assertEqual(r["level"], LEVEL_MINOR)

    def test_key_page_short_numeric_change_is_important(self):
        r = rules.decide([self.sig("page_text", self.KEY, before="500", after="300")])
        self.assertEqual(r["level"], LEVEL_IMPORTANT)

    # ---- 纯重建 ----
    def test_asset_rename_with_verified_content_is_noise(self):
        r = rules.decide([self.sig("asset_url", self.KEY, action="rename", ref_kind="js",
                                   content_verified=True)])
        self.assertEqual(r["level"], LEVEL_NOISE)

    def test_asset_rename_without_content_check_is_minor(self):
        """只比了文件名、没比内容：宁可算轻微，也不许当噪音静默掉（D0-1）。"""
        r = rules.decide([self.sig("asset_url", self.KEY, action="rename", ref_kind="js")])
        self.assertEqual(r["level"], LEVEL_MINOR)

    def test_image_rename_is_never_noise(self):
        """图片/其它资源只比 URL，本来就不该声称是重建（旧 CONTRACT 专门排除）。"""
        r = rules.decide([self.sig("asset_url", self.KEY, action="rename", ref_kind="img",
                                   content_verified=True)])
        self.assertGreater(r["level"], LEVEL_NOISE)

    def test_page_html_refs_only_verified_is_noise(self):
        r = rules.decide([self.sig("page_html", self.KEY, refs_only=True, content_verified=True)])
        self.assertEqual(r["level"], LEVEL_NOISE)

    def test_page_html_refs_only_unverified_is_minor(self):
        r = rules.decide([self.sig("page_html", self.KEY, refs_only=True)])
        self.assertEqual(r["level"], LEVEL_MINOR)

    # ---- 前端文案 / 抓取失败 / 解析失败 ----
    def test_frontend_visible_change_is_notable(self):
        r = rules.decide([self.sig("frontend_visible", "https://chat.deepseek.com/",
                                   added=["本轮用量"], removed=[])])
        self.assertEqual(r["level"], LEVEL_NOTABLE)

    def test_fetch_error_is_notable(self):
        """抓取失败不能滑到 1 级「其它信号」：那会推一封说不清是什么的信（D0-2）。"""
        r = rules.decide([self.sig("fetch_error", detail="sitemap 抓取失败")])
        self.assertEqual(r["level"], LEVEL_NOTABLE)

    def test_page_parse_failed_is_notable_not_noise(self):
        r = rules.decide([self.sig("page_html", refs_only=True, parse_failed=True)])
        self.assertEqual(r["level"], LEVEL_NOTABLE)

    def test_sensitive_terms_only_scan_changed_lines(self):
        """整页里本来就有「限流」「429」的页面，改一段无关正文不该升 3 级。"""
        page = "本页介绍限流与 429 错误码的返回格式。" * 5
        added = "补充说明：这一节介绍常见用法与注意事项，内容是示例代码和调用顺序的调整。"
        r = rules.decide([self.sig("page_text", before=page, after=page + added,
                                   added_lines=[added], removed_lines=[])])
        self.assertEqual(r["level"], LEVEL_NOTABLE)

    def test_sensitive_terms_in_changed_lines_still_escalate(self):
        r = rules.decide([self.sig("page_text", before="限流说明。" * 20,
                                   after="限流说明。" * 20 + "额度改为 300 RPM。",
                                   added_lines=["额度改为 300 RPM。"], removed_lines=[])])
        self.assertEqual(r["level"], LEVEL_IMPORTANT)

    # ---- 固定级别来源 ----
    def test_new_page_is_important(self):
        self.assertEqual(rules.decide([self.sig("new_page")])["level"], LEVEL_IMPORTANT)

    def test_gone_page_is_notable(self):
        self.assertEqual(rules.decide([self.sig("gone_page")])["level"], LEVEL_NOTABLE)

    def test_fingerprint_change_is_important(self):
        self.assertEqual(rules.decide([self.sig("fingerprint_change")])["level"], LEVEL_IMPORTANT)

    def test_app_version_is_minor(self):
        self.assertEqual(rules.decide([self.sig("app_version")])["level"], LEVEL_MINOR)

    def test_frontend_tech_only_is_minor(self):
        self.assertEqual(rules.decide([self.sig("frontend_tech")])["level"], LEVEL_MINOR)

    def test_frontend_visible_is_notable(self):
        self.assertEqual(rules.decide([self.sig("frontend_visible")])["level"], LEVEL_NOTABLE)

    # ---- 聚合 ----
    def test_empty_is_noise(self):
        self.assertEqual(rules.decide([])["level"], LEVEL_NOISE)

    def test_highest_level_wins(self):
        r = rules.decide([
            self.sig("asset_url", action="rename", ref_kind="js"),
            self.sig("page_text", before="a" * 100, after="b" * 100),
            self.sig("new_page"),
        ])
        self.assertEqual(r["level"], LEVEL_IMPORTANT)

    def test_html_signal_skipped_when_text_signal_same_page(self):
        r = rules.decide([
            self.sig("page_text", before="a" * 100, after="b" * 100),
            self.sig("page_html", refs_only=True),
        ])
        self.assertEqual(r["by_level"].get(LEVEL_NOISE, 0), 0)

    # ---- 推送门槛 ----
    def test_noise_not_pushed(self):
        self.assertFalse(rules.should_push(LEVEL_NOISE))

    def test_minor_is_pushed(self):
        self.assertTrue(rules.should_push(LEVEL_MINOR))


if __name__ == "__main__":
    unittest.main()
