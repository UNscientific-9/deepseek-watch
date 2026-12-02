"""config.py 的 URL 拼法测试：少一段就 404，拼错就是「抓不到」。"""

from __future__ import annotations

import unittest
from urllib.parse import urlsplit

from pipeline import config, fetch


class UrlBuilderTests(unittest.TestCase):
    def test_desktop_feed_urls_include_platform_segment(self) -> None:
        feeds = config.desktop_feed_urls()
        self.assertEqual(len(feeds), len(config.DSH_DESKTOP_FEEDS))
        for platform, channel, url in feeds:
            parts = urlsplit(url)
            # 少写平台目录就是 404（实测 /dsh-desk/feeds/stable.yml 返回 404）。
            self.assertTrue(parts.path.startswith(f"/dsh-desk/feeds/{platform}/"), url)
            self.assertTrue(parts.path.endswith(".yml"), url)
            self.assertIn(channel, ("stable", "nightly"))

    def test_npm_urls_encode_scope_package(self) -> None:
        self.assertIn("%40deepseek-ai%2Fdsh", config.npm_dist_tags_url())
        self.assertIn("%40deepseek-ai%2Fdsh", config.npm_metadata_url())
        self.assertNotIn("@", config.npm_dist_tags_url().split("/-/")[1])

    def test_github_urls(self) -> None:
        releases = urlsplit(config.github_releases_url(page=2, per_page=50))
        self.assertIn(f"/repos/{config.DSH_GITHUB_REPO}/releases", releases.path)
        self.assertIn("per_page=50", releases.query)
        self.assertIn("page=2", releases.query)
        commits = urlsplit(config.github_commits_url())
        self.assertIn(f"/repos/{config.DSH_GITHUB_REPO}/commits", commits.path)
        self.assertIn("per_page=100", commits.query)

    def test_all_built_urls_pass_whitelist(self) -> None:
        urls = [
            config.github_releases_url(),
            config.github_commits_url(),
            config.npm_metadata_url(),
            config.npm_dist_tags_url(),
            *(url for _p, _c, url in config.desktop_feed_urls()),
        ]
        for url in urls:
            self.assertTrue(fetch.validate_url(url, allowed_hosts=config.DSH_ALLOWED_HOSTS).hostname,
                            url)


if __name__ == "__main__":
    unittest.main()
