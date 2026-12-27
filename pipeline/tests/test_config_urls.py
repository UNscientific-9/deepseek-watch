"""config.py 的 URL 拼法测试：少一段就 404，拼错就是「抓不到」。"""

from __future__ import annotations

import unittest
from urllib.parse import urlsplit

from pipeline import config, fetch


class UrlBuilderTests(unittest.TestCase):
    def test_desktop_feed_urls_include_platform_segment(self) -> None:
        feeds = config.task("harness.desktop")["feeds"]
        self.assertTrue(feeds)
        for platform, channel, url in feeds:
            parts = urlsplit(url)
            # 少写平台目录就是 404（实测 /dsh-desk/feeds/stable.yml 返回 404）。
            self.assertTrue(parts.path.startswith(f"/dsh-desk/feeds/{platform}/"), url)
            self.assertTrue(parts.path.endswith(".yml"), url)
            self.assertIn(channel, ("stable", "nightly"))

    def test_npm_urls_encode_scope_package(self) -> None:
        for url in (config.npm_dist_tags_url(), config.npm_metadata_url()):
            self.assertIn("%40deepseek-ai%2Fdsh", url)
        self.assertNotIn("@", config.npm_dist_tags_url().split("/-/")[1])

    def test_github_urls(self) -> None:
        cases = ((urlsplit(config.github_releases_url(page=2, per_page=50)),
                  "releases", ("per_page=50", "page=2")),
                 (urlsplit(config.github_commits_url()), "commits", ("per_page=10",)))
        for parts, endpoint, needles in cases:
            with self.subTest(endpoint=endpoint):
                self.assertIn(f"/repos/{config.DSH_GITHUB_REPO}/{endpoint}", parts.path)
                for needle in needles:
                    self.assertIn(needle, parts.query)

    def test_all_built_urls_pass_whitelist(self) -> None:
        urls = [config.github_releases_url(), config.github_commits_url(),
                config.npm_metadata_url(), config.npm_dist_tags_url(),
                *(url for _p, _c, url in config.task("harness.desktop")["feeds"])]
        for url in urls:
            self.assertTrue(fetch.validate_url(url, allowed_hosts=config.DSH_ALLOWED_HOSTS).hostname,
                            url)


if __name__ == "__main__":
    unittest.main()
