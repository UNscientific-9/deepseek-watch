"""镜像方案前端资源覆盖回归：页面资源 / CSS 引用 / 常量 CSS 候选。"""

from __future__ import annotations

import unittest

from pipeline import frontend

PAGE_URL = "https://platform.deepseek.com/"
PLATFORM_MAIN = "https://fe-static.deepseek.com/platform/static/main.aaaa1111.js"


class KindForUrlTests(unittest.TestCase):
    def test_kind_for_url(self) -> None:
        cases = {
            "https://x.com/static/main.1111aaaa.js": "js",
            "https://x.com/static/main.mjs": "js",
            "https://x.com/static/main.css": "css",
            "https://x.com/fonts/f.1111aaaa.woff2": "font",
            "https://x.com/img/a.1111aaaa.svg": "image",
            "https://x.com/site.webmanifest": "manifest",
            "https://x.com/data.json": "manifest",
            "https://x.com/media/clip.mp4": "other",
            "https://x.com/noext": "other",
        }
        for url, expected in cases.items():
            self.assertEqual(frontend.kind_for_url(url), expected, url)


class PageAssetsTests(unittest.TestCase):
    def test_entry_upgrade_keeps_first_position_and_wins_over_runtime_chunk(self) -> None:
        html = ('<link rel="preload" as="image" href="main.aaaa1111.js#early">'
                '<img src="logo.png"><script src="main.aaaa1111.js"></script>')
        direct = frontend.page_assets(html, PLATFORM_MAIN)
        self.assertEqual([(item["url"].rsplit("/", 1)[-1], item["kind"], item["role"])
                          for item in direct], [("main.aaaa1111.js", "js", "entry"),
                                                ("logo.png", "image", "asset")])
        maps = {"js": {"hashes": {"main": "aaaa1111", "other": "bbbb2222"}},
                "css": {"constant": "cccc3333.css"}}
        assets = frontend.mirror_assets(PLATFORM_MAIN, maps, direct)
        self.assertEqual(assets[:2], direct)
        self.assertEqual([item["url"].rsplit("/", 1)[-1] for item in assets[2:]],
                         ["other.bbbb2222.js", "main.cccc3333.css", "other.cccc3333.css"])
        self.assertTrue(all(item["optional"] for item in assets[-2:]))

    def test_link_rels_and_base_href(self) -> None:
        html = """<!doctype html><html><head>
        <base href="/console/">
        <link rel="stylesheet" href="assets/main.css">
        <link rel="modulepreload" href="assets/chunk.1111aaaa.js">
        <link rel="preload" as="script" href="assets/pre.2222bbbb.js">
        <link rel="preload" as="style" href="assets/pre.3333cccc.css">
        <link rel="preload" as="font" href="assets/font.4444dddd.woff2">
        <link rel="preload" as="image" href="assets/hero.5555eeee.png">
        <link rel="manifest" href="site.webmanifest">
        <link rel="icon" href="favicon.6666ffff.ico">
        <link rel="apple-touch-icon" href="apple.7777aaaa.png">
        <link rel="shortcut icon" href="short.8888bbbb.ico">
        </head></html>"""
        assets = {item["url"]: item for item in frontend.page_assets(html, PAGE_URL)}
        base = PAGE_URL + "console/"
        # 每个 link 的 kind / role 一起断言：preload 的 as= 决定 kind，入口资源才是 entry。
        cases = {
            "assets/main.css": ("css", "entry"),
            "assets/chunk.1111aaaa.js": ("js", "entry"),
            "assets/pre.2222bbbb.js": ("js", "entry"),
            "assets/pre.3333cccc.css": ("css", "entry"),
            "assets/font.4444dddd.woff2": ("font", "asset"),
            "assets/hero.5555eeee.png": ("image", "asset"),
            "site.webmanifest": ("manifest", "asset"),
            "favicon.6666ffff.ico": ("image", "asset"),
        }
        for path, (kind, role) in cases.items():
            with self.subTest(path=path):
                self.assertEqual(assets[base + path]["kind"], kind)
                self.assertEqual(assets[base + path]["role"], role)
        self.assertEqual(assets[base + "apple.7777aaaa.png"]["role"], "asset")
        self.assertEqual(assets[base + "short.8888bbbb.ico"]["kind"], "image")

    def test_script_img_srcset_and_media(self) -> None:
        html = """<html><head>
        <script src="/static/js/main.1234abcd.js"></script>
        <script src="/static/js/main.1234abcd.js#dup"></script>
        </head><body>
        <img src="/img/a.1111aaaa.png" srcset="/img/a.2222bbbb.png 1x, data:image/png;base64,AAAA 2x, /img/a.3333cccc.png 3x">
        <source src="/media/b.4444dddd.webp" srcset="/media/b.5555eeee.webp 2x">
        <video poster="/img/poster.6666ffff.jpg" src="/media/clip.7777aaaa.mp4"></video>
        <audio src="/media/sound.8888bbbb.mp3"></audio>
        </body></html>"""
        assets = {item["url"]: item for item in frontend.page_assets(html, PAGE_URL)}
        main = "https://platform.deepseek.com/static/js/main.1234abcd.js"
        self.assertEqual(assets[main]["kind"], "js")
        self.assertEqual(assets[main]["role"], "entry")
        self.assertEqual(sum(1 for item in frontend.page_assets(html, PAGE_URL)
                             if item["url"] == main), 1)
        for path in ("img/a.1111aaaa.png", "img/a.2222bbbb.png", "img/a.3333cccc.png"):
            self.assertEqual(assets[PAGE_URL + path]["kind"], "image")
            self.assertEqual(assets[PAGE_URL + path]["role"], "asset")
        self.assertFalse(any("AAAA" in item["url"] for item in assets.values()))
        for url in ("https://platform.deepseek.com/media/b.4444dddd.webp",
                    "https://platform.deepseek.com/media/b.5555eeee.webp"):
            self.assertEqual(assets[url]["kind"], "image")
        self.assertEqual(assets[PAGE_URL + "img/poster.6666ffff.jpg"]["kind"], "image")
        self.assertEqual(assets[PAGE_URL + "media/clip.7777aaaa.mp4"]["role"], "asset")
        self.assertEqual(assets[PAGE_URL + "media/sound.8888bbbb.mp3"]["kind"], "other")

    def test_inline_style_css_refs_are_added(self) -> None:
        html = """<html><head><base href="/console/"><style>
        @import "theme.1111aaaa.css";
        .hero{background:url('/img/bg.2222bbbb.png')}
        .logo{background:url(data:image/png;base64,AAAA)}
        @font-face{src:url("//cdn.deepseek.com/fonts/f.3333cccc.woff2")}
        </style></head><body></body></html>"""
        assets = {item["url"]: item for item in frontend.page_assets(html, PAGE_URL)}
        base = PAGE_URL + "console/"
        self.assertIn(base + "theme.1111aaaa.css", assets)
        self.assertEqual(assets[base + "theme.1111aaaa.css"]["kind"], "css")
        self.assertEqual(assets[PAGE_URL + "img/bg.2222bbbb.png"]["kind"], "image")
        self.assertEqual(assets["https://cdn.deepseek.com/fonts/f.3333cccc.woff2"]["kind"],
                         "font")
        self.assertFalse(any(item["url"].startswith("data:") for item in assets.values()))

    def test_allowed_hosts_matches_exact_and_subdomain(self) -> None:
        html = """<html><head>
        <script src="https://cdn.deepseek.com/a.1111aaaa.js"></script>
        <script src="https://platform.deepseek.com/b.2222bbbb.js"></script>
        <script src="https://deepseek.com.evil.example/c.3333cccc.js"></script>
        <script src="https://evil.example/d.4444dddd.js"></script>
        </head></html>"""
        urls = {item["url"] for item in
                frontend.page_assets(html, PAGE_URL, allowed_hosts=("deepseek.com",))}
        self.assertIn("https://cdn.deepseek.com/a.1111aaaa.js", urls)
        self.assertIn("https://platform.deepseek.com/b.2222bbbb.js", urls)
        self.assertNotIn("https://deepseek.com.evil.example/c.3333cccc.js", urls)
        self.assertNotIn("https://evil.example/d.4444dddd.js", urls)


class CssRefsTests(unittest.TestCase):
    CSS_URL = "https://platform.deepseek.com/static/css/app.1234abcd.css"

    def test_extracts_url_and_import_with_absolute_urls(self) -> None:
        css = """
        @import "theme.1111aaaa.css";
        @import url('nested/other.2222bbbb.css') screen;
        @font-face { src: url("../fonts/f.3333cccc.woff2") format("woff2"),
                          url(data:font/woff;base64,AAAA) format("woff"); }
        .a { background: url('/img/bg.4444dddd.png#frag'); }
        .a2 { background: url('/img/bg.4444dddd.png'); }
        .b { background: url(#gradient); }
        .c { background: url(blob:https://platform.deepseek.com/x); }
        .d { background: url(javascript:alert(1)); }
        .e { background: url(mailto:a@b.c); }
        """
        refs = frontend.css_refs(css, self.CSS_URL)
        self.assertEqual(set(refs), {
            "https://platform.deepseek.com/static/css/theme.1111aaaa.css",
            "https://platform.deepseek.com/static/css/nested/other.2222bbbb.css",
            "https://platform.deepseek.com/static/fonts/f.3333cccc.woff2",
            "https://platform.deepseek.com/img/bg.4444dddd.png",
        })
        self.assertEqual(len(refs), len(set(refs)), "同一 URL 只能出现一次")

    def test_allowed_hosts_filters_css_refs(self) -> None:
        css = """
        @font-face { src: url(https://cdn.deepseek.com/fonts/a.1111aaaa.woff2); }
        .x { background: url(https://evil.example/b.2222bbbb.png); }
        """
        refs = frontend.css_refs(css, self.CSS_URL, allowed_hosts=("deepseek.com",))
        self.assertEqual(refs, ["https://cdn.deepseek.com/fonts/a.1111aaaa.woff2"])


class CssChunkUrlTests(unittest.TestCase):
    def test_platform_constant_and_prefix(self) -> None:
        self.assertEqual(
            frontend.css_chunk_url(PLATFORM_MAIN, "chunkA", "cccc3333.css"),
            "https://fe-static.deepseek.com/platform/static/chunkA.cccc3333.css")
        self.assertEqual(
            frontend.css_chunk_url(PLATFORM_MAIN, "chunkA", "cccc3333.css", "assets/"),
            "https://fe-static.deepseek.com/platform/assets/chunkA.cccc3333.css")
        self.assertEqual(
            frontend.css_chunk_url(PAGE_URL + "main.aaaa1111.js", "chunkB", "dddd4444.css"),
            PAGE_URL + "static/chunkB.dddd4444.css")
        self.assertEqual(frontend.css_chunk_url("", "chunkA", "cccc3333.css"), "")
        self.assertEqual(frontend.css_chunk_url(PLATFORM_MAIN, "", "cccc3333.css"), "")
        self.assertEqual(frontend.css_chunk_url(PLATFORM_MAIN, "chunkA", ""), "")


class RuntimeMapsUsableTests(unittest.TestCase):
    def test_rejects_empty_and_partial_maps(self) -> None:
        self.assertFalse(frontend.runtime_maps_usable(None))
        self.assertFalse(frontend.runtime_maps_usable({}))
        self.assertFalse(frontend.runtime_maps_usable({"js": None, "css": None}))
        self.assertFalse(frontend.runtime_maps_usable(
            {"js": {"hashes": {}}, "css": {"hashes": {}}}))
        self.assertFalse(frontend.runtime_maps_usable(
            {"js": {"prefix": "static/", "names": {"100": "chunkA"}}}))
        self.assertFalse(frontend.runtime_maps_usable(
            {"css": {"constant": "cccc3333.css"}}))
        self.assertFalse(frontend.runtime_maps_usable(
            {"css": {"prefix": "static/", "names": {}, "hashes": {}},
             "js": {"names": {"100": "chunkA"}, "hashes": {}}}))

    def test_accepts_hashes_or_constant_with_js_hashes(self) -> None:
        self.assertTrue(frontend.runtime_maps_usable(
            {"js": {"hashes": {"100": "aaaa1111"}}}))
        self.assertTrue(frontend.runtime_maps_usable(
            {"css": {"hashes": {"5": "cccc3333"}}}))
        self.assertTrue(frontend.runtime_maps_usable(
            {"js": {"hashes": {"100": "aaaa1111"}},
             "css": {"constant": "cccc3333.css"}}))


class MirrorAssetsTests(unittest.TestCase):
    def test_platform_constant_only_generates_optional_css_candidates(self) -> None:
        maps = {
            "js": {"prefix": "static/", "names": {"100": "chunkA", "200": "chunkB"},
                   "hashes": {"100": "aaaa1111", "200": "bbbb2222"}, "constant": ""},
            "css": {"prefix": "static/", "names": {}, "hashes": {}, "constant": "cccc3333.css"},
        }
        direct = [{"url": PAGE_URL + "img/logo.5555ffff.png", "kind": "image", "role": "asset"},
                  {"url": PLATFORM_MAIN, "kind": "js", "role": "entry"}]
        assets = frontend.mirror_assets(PLATFORM_MAIN, maps, direct)
        base = "https://fe-static.deepseek.com/platform/static/"
        js_urls = [item["url"] for item in assets
                   if item["kind"] == "js" and item["role"] == "chunk"]
        css_items = [item for item in assets if item["kind"] == "css"]
        css_urls = [item["url"] for item in css_items]
        self.assertEqual(js_urls, [base + "chunkA.aaaa1111.js",
                                   base + "chunkB.bbbb2222.js"])
        self.assertEqual(css_urls, [base + "chunkA.cccc3333.css",
                                    base + "chunkB.cccc3333.css"])
        self.assertTrue(all(item["optional"] is True for item in css_items))
        self.assertTrue(all(item["role"] == "chunk" for item in css_items))
        self.assertEqual({item["name"] for item in css_items}, {"chunkA", "chunkB"})
        self.assertTrue(all(not item.get("optional") for item in assets
                            if item["kind"] != "css"))
        by_url = {item["url"]: item for item in assets}
        self.assertEqual(by_url[PAGE_URL + "img/logo.5555ffff.png"]["role"], "asset")
        self.assertEqual(by_url[PLATFORM_MAIN]["role"], "entry")
        self.assertEqual(by_url[base + "chunkA.aaaa1111.js"]["runtime_hash"], "aaaa1111")
        self.assertEqual(by_url[base + "chunkA.aaaa1111.js"]["name"], "chunkA")

    def test_css_hash_mode_has_no_constant_candidates(self) -> None:
        maps = {
            "js": {"prefix": "static/", "names": {"100": "chunkA"}, "hashes": {"100": "aaaa1111"}},
            "css": {"prefix": "static/", "names": {"5": "style-chunk"},
                    "hashes": {"5": "cccc3333"}, "constant": "dddd4444.css"},
        }
        assets = frontend.mirror_assets(PLATFORM_MAIN, maps)
        css_urls = [item["url"] for item in assets if item["kind"] == "css"]
        base = "https://fe-static.deepseek.com/platform/static/"
        self.assertEqual(css_urls, [base + "style-chunk.cccc3333.css"])
        self.assertNotIn(base + "chunkA.dddd4444.css", css_urls)
        self.assertFalse(any(item.get("optional") for item in assets))

    def test_direct_assets_keep_role_even_without_maps(self) -> None:
        direct = [{"url": PAGE_URL + "a.1111aaaa.css", "kind": "css", "role": "entry"}]
        assets = frontend.mirror_assets(PLATFORM_MAIN, None, direct)
        self.assertEqual(assets, [{"url": PAGE_URL + "a.1111aaaa.css",
                                   "kind": "css", "role": "entry"}])


class MainScriptTests(unittest.TestCase):
    def test_main_script_urls_ignore_stylesheet(self) -> None:
        html = ('<link rel="stylesheet" href="/static/main.css">'
                '<link rel="modulepreload" href="/static/js/index.1111aaaa.js">'
                '<script src="/static/js/main.2222bbbb.js"></script>'
                '<script src="/static/js/other.js"></script>')
        urls = frontend.main_script_urls(html, PAGE_URL)
        self.assertEqual(urls, [
            "https://platform.deepseek.com/static/js/index.1111aaaa.js",
            "https://platform.deepseek.com/static/js/main.2222bbbb.js",
        ])
        self.assertFalse(frontend.is_main_script_url(PAGE_URL + "static/main.css"))

    def test_main_script_urls_cap_at_ten(self) -> None:
        scripts = "".join(
            f'<script src="/static/js/main.{i:08x}.js"></script>' for i in range(12))
        urls = frontend.main_script_urls(scripts, PAGE_URL)
        self.assertEqual(len(urls), 10)

    def test_main_script_urls_filter_third_party_hosts(self) -> None:
        html = ('<script src="https://cdn.example.com/main.1111aaaa.js"></script>'
                '<script src="/static/js/main.2222bbbb.js"></script>')
        urls = frontend.main_script_urls(
            html, PAGE_URL, allowed_hosts=("platform.deepseek.com",))
        self.assertEqual(urls, ["https://platform.deepseek.com/static/js/main.2222bbbb.js"])


if __name__ == "__main__":
    unittest.main()
