from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest import mock

from webwatch import app_updates

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def _ios_item(version: str, date: str, notes: str = "- 修复部分已知问题") -> str:
    return (
        "<li><div class=\"container detail\"><div class=\"inner\">"
        f"<p><span>{notes}</span></p>"
        "<div class=\"metadata\">"
        f"<span>{version}</span> <time datetime=\"{date}\">1天前</time>"
        "</div></div></div></li>"
    )


def _ios_html(items: list[tuple[str, str, str]]) -> str:
    rows = "".join(_ios_item(version, date, notes) for version, date, notes in items)
    pairs = "".join(
        f'"primarySubtitle":"版本 {version}","secondarySubtitle":"{date.replace("-", " ")}",'
        for version, date, _notes in items
    )
    return (
        f"<script>{pairs}</script>"
        "<div class=\"header-container\"><h1>版本历史记录</h1> </div> "
        f"<div class=\"content-container\"><ul>{rows}</ul></div>"
    )


APPLE_HTML = (
    "<script>"
    '"primarySubtitle":"版本 2.10.0","secondarySubtitle":"Fri Nov 27 2026 07:25:35 GMT+0000 (Coordinated Universal Time)",'
    '"primarySubtitle":"2.10.0","secondarySubtitle":"Fri Nov 27 2026 07:25:35 GMT+0000 (Coordinated Universal Time)",'
    '"primarySubtitle":"2.9.0","secondarySubtitle":"Sat Nov 21 2026 09:33:17 GMT+0000 (Coordinated Universal Time)",'
    "</script>"
    "<div class=\"header-container\"><h1>版本历史记录</h1> </div> "
    "<div class=\"content-container\"><ul>"
    "<li><div class=\"container detail\"><div class=\"inner\">"
    "<p><span><!-- HTML_TAG_START -->- 修复部分已知问题<!-- HTML_TAG_END --></span></p>"
    "<div class=\"metadata\"><span>2.10.0</span> <time datetime=\"2026-11-27\">1天前</time></div>"
    "</div></div></li>"
    "<li><div class=\"container detail\"><div class=\"inner\">"
    "<p><span><!-- HTML_TAG_START -->- 新增 A<br>- 修复 B<!-- HTML_TAG_END --></span></p>"
    "<div class=\"metadata\"><span>2.9.0</span> <time datetime=\"2026-11-21\">11月21日</time></div>"
    "</div></div></li>"
    "</ul></div>"
)

TENCENT_HTML = (
    "<div><p class=\"x\">更新时间</p><p title=\"2026.11.25\" class=\"y\">2026.11.25</p></div>"
    "<div><p class=\"x\">版本号</p><p title=\"2.10.0\" class=\"y\">2.10.0</p></div>"
)
XIAOMI_HTML = (
    "<div><div>版本号 </div> <div style=\"float:right;\"> 2.10.0 </div></div>"
    "<div><div>更新时间 </div> <div style=\"float:right;\"> 2026-11-26 </div></div>"
)


class AppParserTests(unittest.TestCase):
    def test_parse_ios_app_reads_versions_times_and_notes(self) -> None:
        versions = app_updates.parse_ios_app(APPLE_HTML)
        self.assertEqual([item["version"] for item in versions], ["2.10.0", "2.9.0"])
        self.assertEqual(versions[0]["released_at"], "2026-11-27T07:25:35Z")
        self.assertEqual(versions[0]["label"], "App Store")
        self.assertEqual(versions[0]["notes"], ["修复部分已知问题"])
        self.assertEqual(versions[1]["notes"], ["新增 A", "修复 B"])

    def test_parse_tencent_app(self) -> None:
        item = app_updates.parse_tencent_app(TENCENT_HTML)
        self.assertEqual(item["version"], "2.10.0")
        self.assertEqual(item["released_at"], "2026-11-25")
        self.assertEqual(item["key"], "tencent")

    def test_parse_xiaomi_app(self) -> None:
        item = app_updates.parse_xiaomi_app(XIAOMI_HTML)
        self.assertEqual(item["version"], "2.10.0")
        self.assertEqual(item["released_at"], "2026-11-26")
        self.assertEqual(item["key"], "xiaomi")

    def test_apk_head_last_modified(self) -> None:
        item = app_updates._parse_apk_info(
            {"last-modified": "Wed, 25 Nov 2026 12:51:45 GMT", "etag": '"abc"'}
        )
        self.assertEqual(item["last_modified"], "2026-11-25T12:51:45Z")
        self.assertEqual(item["etag"], '"abc"')


class AppFlowTests(unittest.TestCase):
    def _patches(self, ios=None, tencent=None, xiaomi=None, apk=None):
        return [
            mock.patch.object(app_updates, "_fetch_ios_app", return_value=ios or []),
            mock.patch.object(app_updates, "_fetch_tencent_app", return_value=tencent or {}),
            mock.patch.object(app_updates, "_fetch_xiaomi_app", return_value=xiaomi or {}),
            mock.patch.object(app_updates, "_fetch_apk_info", return_value=apk or {}),
        ]

    def test_backfill_ios_history_and_one_android_event(self) -> None:
        ios = [
            {"version": "2.10.0", "released_at": "2026-11-27T07:25:35Z", "notes": ["修复 A"], "url": "ios"},
            {"version": "2.9.0", "released_at": "2026-11-21T09:33:17Z", "notes": ["修复 B"], "url": "ios"},
            {"version": "2.8.0", "released_at": "2026-11-12T06:26:31Z", "notes": [], "url": "ios"},
        ]
        patches = self._patches(
            ios=ios,
            tencent={"key": "tencent", "label": "应用宝", "version": "2.10.0", "released_at": "2026-11-25", "url": "tencent"},
            xiaomi={"key": "xiaomi", "label": "小米应用商店", "version": "2.10.0", "released_at": "2026-11-26", "url": "xiaomi"},
            apk={"etag": "e", "last_modified": "2026-11-25T12:51:45Z", "url": "apk"},
        )
        state: dict = {}
        with patches[0], patches[1], patches[2], patches[3]:
            events, ok, error = app_updates.check_app_updates(state, NOW)
        self.assertTrue(ok)
        self.assertEqual(error, "")
        self.assertEqual(len(events), 4)
        self.assertTrue(all(event["level"] == 1 for event in events))
        self.assertEqual([event["id"] for event in events[:3]], [
            "app:ios:2.10.0", "app:ios:2.9.0", "app:ios:2.8.0"
        ])
        android = events[-1]
        self.assertEqual(android["id"], "app:android:2.10.0")
        # 同一天有官方 APK 精确时间时优先用它；小米 11-26 比 11-25 晚，不采纳。
        self.assertEqual(android["changed_at"], "2026-11-25T12:51:45Z")

    def test_new_ios_version_emits_only_new_ios_event(self) -> None:
        state = {
            "app": {
                "initialized": True,
                "ios_versions": ["2.9.0"],
                "android_versions": ["2.10.0"],
                "reported_ios": ["2.9.0"],
                "reported_android": ["2.10.0"],
                "apk": {"etag": "old", "last_modified": "2026-11-25T12:51:45Z"},
            }
        }
        ios = [
            {"version": "2.10.0", "released_at": "2026-11-27T07:25:35Z", "notes": ["修复 A"], "url": "ios"},
            {"version": "2.9.0", "released_at": "2026-11-21T09:33:17Z", "notes": ["修复 B"], "url": "ios"},
        ]
        patches = self._patches(
            ios=ios,
            tencent={"key": "tencent", "label": "应用宝", "version": "2.10.0", "released_at": "2026-11-25", "url": "tencent"},
            xiaomi={"key": "xiaomi", "label": "小米应用商店", "version": "2.10.0", "released_at": "2026-11-26", "url": "xiaomi"},
            apk={"etag": "old", "last_modified": "2026-11-25T12:51:45Z"},
        )
        with patches[0], patches[1], patches[2], patches[3]:
            events, ok, _error = app_updates.check_app_updates(state, NOW)
        self.assertTrue(ok)
        self.assertEqual([event["id"] for event in events], ["app:ios:2.10.0"])
        self.assertEqual(events[0]["level"], 1)

    def test_android_new_version_uses_earliest_store_date(self) -> None:
        state = {
            "app": {
                "initialized": True,
                "ios_versions": ["2.10.0"],
                "android_versions": ["2.9.0"],
                "reported_ios": ["2.10.0"],
                "reported_android": ["2.9.0"],
                "apk": {"etag": "old", "last_modified": "2026-11-25T12:51:45Z"},
            }
        }
        patches = self._patches(
            ios=[{"version": "2.10.0", "released_at": "2026-11-27T07:25:35Z", "notes": [], "url": "ios"}],
            tencent={"key": "tencent", "label": "应用宝", "version": "2.10.0", "released_at": "2026-11-25", "url": "tencent"},
            xiaomi={"key": "xiaomi", "label": "小米应用商店", "version": "2.10.0", "released_at": "2026-11-26", "url": "xiaomi"},
            apk={"etag": "old", "last_modified": "2026-11-25T12:51:45Z"},
        )
        with patches[0], patches[1], patches[2], patches[3]:
            events, ok, _error = app_updates.check_app_updates(state, NOW)
        self.assertTrue(ok)
        self.assertEqual([event["id"] for event in events], ["app:android:2.10.0"])
        self.assertEqual(events[0]["changed_at"], "2026-11-25T00:00:00+08:00")
