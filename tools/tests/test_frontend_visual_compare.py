"""frontend-visual 快照还原 / 截图对照的离线测试。"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path

try:
    from PIL import Image, ImageDraw
except ImportError:  # 本地对照图工具是可选的；没有 Pillow 时跳过拼图测试。
    Image = None
    ImageDraw = None

from tools.tests.support import cleanup, temp_dir

ROOT = Path(__file__).resolve().parents[2]
VISUAL_DIR = ROOT / "tools" / "frontend-visual"
SCENARIO_DIR = VISUAL_DIR / "scenarios"
SCENARIO_NAMES = ("chat-home", "platform-banner", "platform-home", "quota-banner", "quota-banner-cn", "quota-dialog", "quota-dialog-cn")


def _load_scenario(name: str) -> dict:
    return json.loads((SCENARIO_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _materialize(value, now: int):
    """与 shot.cjs 的 materialize() 保持一致，离线校验时间占位符是否展开。"""
    text = json.dumps(value, ensure_ascii=False)
    text = re.sub(r"\{\{now\+(\d+)\}\}", lambda m: str(now + int(m.group(1))), text)
    text = text.replace("{{now}}", str(now))
    return json.loads(text)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        "frontend_visual_" + name.replace("-", "_"), VISUAL_DIR / f"{name}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 " + name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


snapshot_site = _load("snapshot_site")
compare_shots = _load("compare_shots") if Image is not None else None


class SnapshotSiteTests(unittest.TestCase):
    def test_local_rel_page_host_and_external(self) -> None:
        self.assertEqual(
            snapshot_site._local_rel("https://www.deepseek.com/_next/a.js", "www.deepseek.com"),
            "_next/a.js",
        )
        self.assertEqual(
            snapshot_site._local_rel("https://cdn.example.com/x.js", "www.deepseek.com"),
            "_external/cdn.example.com/x.js",
        )

    def test_build_missing_manifest_is_a_clean_error(self) -> None:
        """目录里没有 manifest.json 时给友好提示，不能裸 IndexError traceback。"""
        root = temp_dir("fv-site-missing-")
        try:
            snap = root / "snap"
            snap.mkdir()
            with self.assertRaises(SystemExit) as caught:
                snapshot_site.build(snap, root / "out")
            self.assertIn("manifest.json", str(caught.exception))
        finally:
            cleanup(root)

    def test_build_rewrites_absolute_urls_and_copies_assets(self) -> None:
        root = temp_dir("fv-site-")
        try:
            snap = root / "snap"
            (snap / "blobs").mkdir(parents=True)
            (snap / "blobs" / "a.css").write_text(".a{color:red}", encoding="utf-8")
            (snap / "blobs" / "x.js").write_text("console.log(1)", encoding="utf-8")
            (snap / "page.html").write_text(
                '<link rel="stylesheet" href="https://www.deepseek.com/_next/a.css">'
                '<script src="https://cdn.example.com/x.js"></script>'
                '<link rel="icon" href="/favicon.ico">',
                encoding="utf-8",
            )
            (snap / "manifest.json").write_text(json.dumps({
                "url": "https://www.deepseek.com/zh/",
                "final_url": "https://www.deepseek.com/zh/",
                "page": {"page_html": "page.html"},
                "files": [
                    {"url": "https://www.deepseek.com/_next/a.css", "blob": "blobs/a.css"},
                    {"url": "https://cdn.example.com/x.js", "blob": "blobs/x.js"},
                ],
            }), encoding="utf-8")

            out = root / "out"
            meta = snapshot_site.build(snap, out)
            self.assertEqual(meta["page_host"], "www.deepseek.com")
            self.assertTrue((out / "_next" / "a.css").is_file())
            self.assertTrue((out / "_external" / "cdn.example.com" / "x.js").is_file())
            html = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn('href="/_next/a.css"', html)
            self.assertIn('src="/_external/cdn.example.com/x.js"', html)
            self.assertNotIn("https://cdn.example.com/x.js", html)
        finally:
            cleanup(root)


@unittest.skipUnless(Image is not None, "需要 Pillow 才能测试截图拼图")
class CompareShotsTests(unittest.TestCase):
    def test_diff_box_finds_changed_region(self) -> None:
        before = Image.new("RGB", (300, 120), "white")
        after = before.copy()
        ImageDraw.Draw(after).rectangle([100, 50, 130, 70], fill="black")
        box = compare_shots.diff_box(before, after, padding=10)
        self.assertIsNotNone(box)
        x1, y1, x2, y2 = box
        self.assertLessEqual(x1, 100)
        self.assertLessEqual(y1, 50)
        self.assertGreaterEqual(x2, 130)
        self.assertGreaterEqual(y2, 70)

    def test_diff_regions_groups_two_vertical_bands(self) -> None:
        before = Image.new("RGB", (400, 260), "white")
        after = before.copy()
        draw = ImageDraw.Draw(after)
        draw.rectangle([80, 30, 150, 50], fill="black")
        draw.rectangle([80, 180, 150, 200], fill="black")
        regions = compare_shots.diff_regions(before, after)
        self.assertEqual(len(regions), 2)
        self.assertLess(regions[0][1], regions[1][1])

    def test_diff_stats_reports_ratio(self) -> None:
        before = Image.new("RGB", (100, 100), "white")
        after = before.copy()
        ImageDraw.Draw(after).rectangle([0, 0, 9, 9], fill="black")
        stats = compare_shots.diff_stats(before, after)
        self.assertGreater(stats["ratio"], 0)
        self.assertLess(stats["ratio"], 0.05)

    def test_make_compare_writes_image(self) -> None:
        root = temp_dir("fv-compare-")
        try:
            before = Image.new("RGB", (800, 500), "white")
            after = before.copy()
            ImageDraw.Draw(after).rectangle([100, 50, 130, 70], fill="black")
            before_path = root / "before.png"
            after_path = root / "after.png"
            out = root / "compare.png"
            before.save(before_path)
            after.save(after_path)
            result = compare_shots.make_compare(
                before_path, after_path, out, title="测试变化")
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 0)
            self.assertEqual(result["crop"], list(result["crop"]))
            self.assertEqual(len(result["regions"]), 1)
            self.assertIn("diff_ratio", result)
        finally:
            cleanup(root)

    def test_make_compare_stack_layout(self) -> None:
        root = temp_dir("fv-compare-stack-")
        try:
            before = Image.new("RGB", (420, 900), "white")
            after = before.copy()
            ImageDraw.Draw(after).rectangle([40, 400, 240, 430], fill="black")
            before_path = root / "before.png"
            after_path = root / "after.png"
            out = root / "compare.png"
            before.save(before_path)
            after.save(after_path)
            result = compare_shots.make_compare(
                before_path, after_path, out, layout="stack", include_full_page=False)
            self.assertTrue(out.is_file())
            width, height = result["size"]
            self.assertGreater(width, 0)
            self.assertGreater(height, 0)
            # stack 布局前后两张图上下排：画布必须按两张累加，否则 footer 被裁。
            # 这组固定图片的旧实现算出来约 287px（只算一张），修复后约 382px；
            # 用 350 作分界能抓住「少算一张」的回归，又不绑死具体留白常量。
            self.assertGreater(height, 350, result["size"])
        finally:
            cleanup(root)


@unittest.skipUnless(Image is not None, "需要 Pillow 才能测试截图拼图")
class VisualCaseTests(unittest.TestCase):
    def test_main_writes_report_from_existing_shots(self) -> None:
        root = temp_dir("fv-case-")
        try:
            out = root / "out"
            out.mkdir()
            before = Image.new("RGB", (800, 500), "white")
            after = before.copy()
            ImageDraw.Draw(after).rectangle([100, 100, 200, 140], fill="black")
            before.save(out / "before.png")
            after.save(out / "after.png")
            for name in ("before-site", "after-site"):
                site = root / name
                site.mkdir()
                (site / "render.json").write_text(json.dumps({
                    "page_url": "https://www.deepseek.com/zh/",
                    "page_host": "www.deepseek.com",
                }), encoding="utf-8")

            visual_case = _load("visual_case")
            argv = [
                "visual_case.py",
                "--before", str(root / "before-site"),
                "--after", str(root / "after-site"),
                "--out", str(out),
                "--case", "test-case",
                "--skip-build", "--skip-capture",
            ]
            original = sys.argv
            sys.argv = argv
            try:
                code = visual_case.main()
            finally:
                sys.argv = original
            self.assertEqual(code, 0)
            self.assertTrue((out / "compare.png").is_file())
            self.assertTrue((out / "report.md").is_file())
            report = json.loads((out / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["case"], "test-case")
            self.assertEqual(len(report["regions"]), 1)
        finally:
            cleanup(root)


class ScenarioTests(unittest.TestCase):
    """场景文件是 shot.cjs 的输入契约：改动前先在这里锁住必需字段。"""

    def test_scenario_files_match_readme(self) -> None:
        names = tuple(sorted(p.stem for p in SCENARIO_DIR.glob("*.json")))
        self.assertEqual(names, tuple(sorted(SCENARIO_NAMES)))

    def test_every_scenario_has_shot_contract(self) -> None:
        for name in SCENARIO_NAMES:
            with self.subTest(scenario=name):
                scenario = _load_scenario(name)
                self.assertEqual(scenario.get("name"), name)
                self.assertTrue(str(scenario.get("description") or "").strip())
                self.assertTrue(str(scenario.get("waitForText") or "").strip())
                mocks = scenario.get("mocks")
                self.assertIsInstance(mocks, dict)
                self.assertTrue(mocks)
                for route, payload in mocks.items():
                    self.assertTrue(route.startswith("/api/v0/"))
                    self.assertEqual(payload.get("code"), 0)
                    self.assertEqual(payload.get("msg"), "")
                    data = payload.get("data")
                    self.assertIsInstance(data, dict)
                    self.assertEqual(data.get("biz_code"), 0)
                    self.assertEqual(data.get("biz_msg"), "")
                    self.assertIsInstance(data.get("biz_data"), dict)

    def test_chat_home_has_required_mocks(self) -> None:
        scenario = _load_scenario("chat-home")
        self.assertTrue({
            "/api/v0/users/current",
            "/api/v0/chat_session/create",
            "/api/v0/chat_session/fetch_page",
            "/api/v0/chat/status",
            "/api/v0/telemetry",
            "/api/v0/client/settings",
        }.issubset(scenario["mocks"]))
        status = scenario["mocks"]["/api/v0/chat/status"]["data"]["biz_data"]
        self.assertIn("generated_at", status)
        self.assertIn("mute", status)
        self.assertIn("chat", status)
        self.assertEqual(status["quotas"], [])

    def test_platform_banner_has_visible_banner(self) -> None:
        scenario = _load_scenario("platform-banner")
        settings = scenario["mocks"]["/api/v0/client/settings"]["data"]["biz_data"]["settings"]
        items = settings["banner"]["value"]["items"]
        self.assertTrue(items)
        self.assertTrue(items[0]["show"])
        self.assertIn("平台公告", items[0]["content"]["zh_CN"])

    def test_platform_home_has_required_mocks(self) -> None:
        scenario = _load_scenario("platform-home")
        self.assertTrue({
            "/api/v0/users/current",
            "/api/v0/client/settings",
            "/api/v0/users/get_user_summary",
            "/api/v0/users/get_api_keys",
            "/api/v0/usage/by_api_key/amount",
            "/api/v0/usage/by_api_key/cost",
        }.issubset(scenario["mocks"]))
        settings = scenario["mocks"]["/api/v0/client/settings"]["data"]["biz_data"]["settings"]
        self.assertIsInstance(settings, dict)
        self.assertTrue(settings)  # webwatch 的 Platform 公告契约要求非空 dict
        self.assertIn("banner", settings)
        self.assertIn("localhost", scenario["description"])

    def test_now_tokens_materialize(self) -> None:
        now = 1_700_000_000
        for name in SCENARIO_NAMES:
            with self.subTest(scenario=name):
                materialized = _materialize(_load_scenario(name), now)
                self.assertNotIn("{{", json.dumps(materialized, ensure_ascii=False))
        quota = _materialize(_load_scenario("quota-banner"), now)
        self.assertEqual(
            quota["mocks"]["/api/v0/chat/status"]["data"]["biz_data"]["quotas"][0]["reset_at"],
            str(now + 3600),
        )


if __name__ == "__main__":
    unittest.main()
