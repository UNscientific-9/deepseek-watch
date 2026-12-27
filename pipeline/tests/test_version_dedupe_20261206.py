"""任务二自测：跨来源同版本去重 + 更新日志回填（2026-12-06）。

覆盖口径（HANDOFF2「要做的事」第 5 节）：
- GitHub release 先到 → npm 同版本后到 → 0 条新事件；
- npm 先到（无日志）→ GitHub 带日志后到 → 0 条新事件，原事件补 release_note 并重发；
- GitHub 先到且带日志 → npm 后到 → 0 条新事件，原事件一个字节都不动；
- 不同版本各自成事件；
- 同来源重复仍走现有 D2 回填；
- 超 30 天窗口的旧版本不抑制；
- v0.2.3 / V0.2.3 / 0.2.3 归一成同一版本。
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from pipeline import compare, config, publish, run, store
from pipeline.tests.support import cleanup, temp_dir
from pipeline.tests.test_compare import FakeConn


class VersionNormalizeTests(unittest.TestCase):
    """normalize_version：只做最小归一化，绝不抛异常。"""

    def test_github_tag_and_npm_version_are_the_same(self) -> None:
        for text in ("v0.2.3", "V0.2.3", " 0.2.3 ", "0.2.3"):
            with self.subTest(text=text):
                self.assertEqual(store.normalize_version(text), "0.2.3")
        # 真实 GitHub tag 前缀是 dsh-v（旧链路 RELEASE_PREFIX / 新链路 compare 测试）。
        for text in ("dsh-v0.2.3", "DSH-V0.2.3", " Dsh-V0.2.3 "):
            with self.subTest(text=text):
                self.assertEqual(store.normalize_version(text), "0.2.3")
        self.assertEqual(store.normalize_version("dsh-v0.2.3-alpha.3"),
                         store.normalize_version("0.2.3-ALPHA.3"))
        self.assertEqual(store.normalize_version("  V1.0.0-rc.1 "), "1.0.0-rc.1")

    def test_empty_and_non_string_return_empty_string(self) -> None:
        for value in (None, "", "   ", "v", 123, 1.2, ["v1"], {"version": "1"}):
            with self.subTest(value=value):
                self.assertEqual(store.normalize_version(value), "")


class FindVersionEventTests(unittest.TestCase):
    """find_version_event：跨任务查同版本、可排除来源、尊重时间窗。"""

    def setUp(self) -> None:
        self.dir = temp_dir("version-store-")
        self.addCleanup(cleanup, self.dir)
        self.db = store.open_db(self.dir / "test.db")
        self.addCleanup(self.db.close)

    def since(self, hours: int = 24) -> str:
        return ((datetime.now(timezone.utc) - timedelta(hours=hours))
                .astimezone().isoformat(timespec="seconds"))

    def add_event(self, event_id: str, structured: object, *,
                  source: str = "harness", created_at: str | None = None) -> None:
        raw = structured if isinstance(structured, str) else json.dumps(
            structured, ensure_ascii=False)
        store.upsert_event(self.db, {
            "id": event_id, "source": source, "kind": "release", "level": 1,
            "structured_json": raw,
        })
        if created_at:
            self.db.execute(
                "UPDATE events SET created_at = ?, updated_at = ? WHERE id = ?",
                (created_at, created_at, event_id))
            self.db.commit()

    def test_matches_tag_or_version_across_tasks(self) -> None:
        npm_id = "pipeline:harness:harness.npm:aaa:20261205"
        release_id = "pipeline:harness:harness.release:bbb:20261205"
        self.add_event(npm_id, {"version": "0.2.3"},
                       created_at=(datetime.now().astimezone()
                                   - timedelta(seconds=10)).isoformat(
                                       timespec="seconds"))
        for wanted in ("v0.2.3", "V0.2.3", " 0.2.3 "):
            with self.subTest(wanted=wanted):
                row = store.find_version_event(self.db, wanted, self.since())
                self.assertIsNotNone(row)
                self.assertEqual(row["id"], npm_id)
                self.assertEqual(row["source"], "harness")
                self.assertEqual(json.loads(row["structured_json"]),
                                 {"version": "0.2.3"})
        # 带 tag 的 release 事件同样命中；两条都在窗口内时返回最近创建的那条。
        self.add_event(release_id, {"tag": "v0.2.3"},
                       created_at=datetime.now().astimezone().isoformat(
                           timespec="seconds"))
        row = store.find_version_event(self.db, "0.2.3", self.since())
        self.assertEqual(row["id"], release_id)

    def test_exclude_source_filters_by_events_source_column(self) -> None:
        self.add_event("pipeline:harness:harness.npm:aaa:20261205",
                       {"version": "2.0.0"})
        self.assertIsNotNone(store.find_version_event(
            self.db, "2.0.0", self.since(), exclude_source="docs"))
        self.assertIsNone(store.find_version_event(
            self.db, "2.0.0", self.since(), exclude_source="harness"))

    def test_task_ids_filter_does_not_return_other_tasks(self) -> None:
        app_id = "pipeline:app:app.versions:aaa:20261205"
        npm_id = "pipeline:harness:harness.npm:bbb:20261205"
        now = datetime.now().astimezone()
        self.add_event(app_id, {"version": "0.2.3"}, source="app",
                       created_at=(now - timedelta(seconds=5)).isoformat(
                           timespec="seconds"))
        self.add_event(npm_id, {"version": "0.2.3"},
                       created_at=now.isoformat(timespec="seconds"))
        row = store.find_version_event(self.db, "0.2.3", self.since(),
                                       task_ids={"harness.npm"})
        self.assertEqual(row["id"], npm_id)
        self.assertIsNone(store.find_version_event(
            self.db, "0.2.3", self.since(), task_ids={"harness.release"}))
        self.assertEqual(store.event_task_id(app_id), "app.versions")
        self.assertEqual(store.event_task_id("not-an-event"), "")

    def test_window_and_bad_input(self) -> None:
        old = (datetime.now().astimezone() - timedelta(days=31)).isoformat(
            timespec="seconds")
        self.add_event("pipeline:harness:harness.npm:aaa:20261104",
                       {"version": "0.2.3"}, created_at=old)
        # 30 天窗口内不命中；放宽到 32 天才命中。
        self.assertIsNone(store.find_version_event(
            self.db, "0.2.3", self.since(hours=24 * 30)))
        self.assertIsNotNone(store.find_version_event(
            self.db, "0.2.3", self.since(hours=24 * 32)))
        # 坏 structured / 空版本号都不能抛异常，也不能误命中。
        self.add_event("pipeline:harness:harness.npm:bad:20261205", "not json")
        self.assertIsNone(store.find_version_event(self.db, "", self.since()))
        self.assertIsNone(store.find_version_event(self.db, None, self.since()))
        self.assertIsNone(store.find_version_event(
            self.db, "9.9.9", self.since(hours=24 * 2)))


class VersionDedupeGateTests(unittest.TestCase):
    """_store_one_event 的跨来源同版本闸门（含回填与抑制的审计 note）。"""

    CYCLE = "2026-12-05T10:00:00+08:00"
    LATER = "2026-12-05T11:00:00+08:00"
    NOTES = {"blocks": [{"type": "heading", "text": "新功能"},
                        {"type": "bullet", "text": "支持更长的上下文"}]}
    RELEASE = {"id": "harness.release", "compare": "release",
               "label": "DSH 发版（GitHub release）"}
    NPM = {"id": "harness.npm", "compare": "npm",
           "label": "DSH 发版（npm 版本号 + 全量元数据）"}
    DESKTOP = {"id": "harness.desktop", "compare": "desktop",
               "label": "DSH 桌面客户端"}

    def setUp(self) -> None:
        self.tmp = temp_dir("version-gate-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)

    # ------------------------------------------------------------ 工具

    @staticmethod
    def release_signal(tag: str, note: dict | None = None) -> dict:
        signal = {"kind": "release", "tag": tag, "detail": "新版本 " + tag}
        if note is not None:
            signal["release_note"] = note
        return signal

    @staticmethod
    def npm_signal(version: str) -> dict:
        return {"kind": "release", "detail": "npm latest → " + version,
                "version": version}

    def store(self, task: dict, signals: list[dict], cycle_at: str | None = None,
              level: int = 2, key: str | None = None):
        """按 run.py 的真实路径落一轮事件，返回 (outcome, 事件 id 列表, builder)。"""
        cycle_at = cycle_at or self.CYCLE
        outcome = compare.Outcome(task_id=task["id"],
                                  source=task["id"].split(".", 1)[0],
                                  cycle_at=cycle_at)
        outcome.results.append(compare.ObjectResult(
            key=key or task["id"], status=compare.STATUS_CHANGED, signals=signals))
        outcome.total = 1
        outcome.covered = 1
        outcome.finalize()
        with mock.patch.object(run.judge, "build_package",
                               return_value={}) as builder:
            event_ids = run._store_events(
                self.conn, outcome, {"level": level}, task, cycle_at)
        return outcome, event_ids, builder

    def rows(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM events ORDER BY created_at, id").fetchall()]

    def judge_input_keys(self) -> list[str]:
        return [str(row[0]) for row in self.conn.execute(
            "SELECT key FROM state WHERE key LIKE ?",
            (run.JUDGE_INPUT_PREFIX + "%",)).fetchall()]

    def mark_delivered(self, event_id: str) -> dict:
        store.set_analysis(self.conn, event_id, {"summary_points": ["已发布"]}, 2)
        store.mark_published(self.conn, event_id)
        store.mark_pushed(self.conn, event_id)
        return store.get_event(self.conn, event_id)

    def age_event(self, event_id: str, days: int = 31) -> str:
        """把事件创建时间往前推，返回「现在」——拿它当下一轮的 cycle_at。"""
        old = (datetime.now().astimezone() - timedelta(days=days)).isoformat(
            timespec="seconds")
        self.conn.execute("UPDATE events SET created_at = ?, updated_at = ? WHERE id = ?",
                          (old, old, event_id))
        self.conn.commit()
        return datetime.now().astimezone().isoformat(timespec="seconds")

    # ------------------------------------------------------------ 七条验收

    def _assert_npm_suppressed(self, tag: str, note: dict | None = None) -> None:
        """GitHub release 先到 → npm 同版本后到 → 0 条新事件，旧事件一个字节不动。"""
        _, first_ids, builder = self.store(self.RELEASE, [self.release_signal(tag, note)])
        self.assertEqual(len(first_ids), 1)
        builder.assert_called_once()
        before = self.mark_delivered(first_ids[0])
        outcome, second_ids, builder = self.store(
            self.NPM, [self.npm_signal("0.2.3")], self.LATER)
        self.assertEqual(second_ids, [], "同版本晚到的 npm 不能新建事件")
        self.assertEqual(len(self.rows()), 1, "事件总数不变")
        builder.assert_not_called()
        self.assertEqual(len(self.judge_input_keys()), 1, "抑制的一轮不写判读材料")
        self.assertEqual(store.get_event(self.conn, first_ids[0]), before,
                         "旧事件一个字节都不能动")
        suppressed = outcome.notes[-1]
        self.assertIn("同版本 0.2.3", suppressed)
        self.assertIn("harness.release", suppressed)
        self.assertIn("harness.npm", suppressed)
        self.assertIn("不再单独出事件", suppressed)
        # 抑制必须可审计：报告正文里能看到这条 note。
        self.assertIn("同版本 0.2.3", run._format_report(
            outcome, {"level": 2, "reasons": ["同版本"]}))

    def test_github_first_then_npm_adds_no_event(self) -> None:
        """GitHub release v0.2.3 先到 → 1 条；随后 npm 0.2.3 → 0 条新事件。"""
        self._assert_npm_suppressed("v0.2.3")

    def test_npm_after_github_with_notes_keeps_event_untouched(self) -> None:
        """GitHub 先到且带日志 → npm 后到 → 0 条新事件，旧事件不被改写。"""
        self._assert_npm_suppressed("v0.2.3", self.NOTES)

    def test_version_prefix_and_case_are_the_same_version(self) -> None:
        """v0.2.3 / V0.2.3 / 0.2.3 视为同一版本。"""
        self._assert_npm_suppressed("V0.2.3")

    def test_dsh_v_tag_suppresses_npm_same_version(self) -> None:
        """真实 tag 前缀 dsh-v 也要和 npm 无前缀版本对上（生产实况）。"""
        self._assert_npm_suppressed("dsh-v0.2.3")

    def test_npm_first_then_github_backfills_notes_and_republishes(self) -> None:
        """npm 先到（无日志）→ GitHub 带日志后到 → 回填原事件并重新上站。"""
        _, first_ids, _ = self.store(self.NPM, [self.npm_signal("0.2.3")])
        event_id = first_ids[0]
        before = self.mark_delivered(event_id)
        self.assertEqual(before["published"], 1)

        outcome, second_ids, builder = self.store(
            self.RELEASE, [self.release_signal("dsh-v0.2.3", self.NOTES)],
            self.LATER)
        self.assertEqual(second_ids, [event_id], "回填后复用旧事件 id")
        self.assertEqual(len(self.rows()), 1, "不能多出一条同版本事件")
        builder.assert_not_called()
        self.assertEqual(len(self.judge_input_keys()), 1,
                         "回填不重写判读材料")

        row = store.get_event(self.conn, event_id)
        structured = json.loads(row["structured_json"])
        self.assertEqual(structured["version"], "0.2.3", "原有字段必须全部保留")
        self.assertEqual(structured["release_note"], self.NOTES)
        self.assertEqual(row["published"], 0, "回填后要重新上站")
        self.assertEqual(row["pushed"], 1, "已经播报过的不重复推送")
        self.assertEqual(row["judged_at"], before["judged_at"], "判读结论不动")
        self.assertEqual(row["analysis_json"], before["analysis_json"])
        self.assertEqual(row["level"], before["level"])
        self.assertEqual([item["id"] for item in store.list_publishable(self.conn)],
                         [event_id])
        # 重新上站时 payload 里确实带上了后补的更新日志；npm 事件在站点侧映射成
        # dsh_release，现有渲染器会直接读 payload.release_note（不需要改站点）。
        payload = publish.build_payload(
            row, json.loads(row["analysis_json"]))
        self.assertEqual(payload["kind"], "dsh_release")
        self.assertEqual(payload["payload"]["release_note"], self.NOTES)
        self.assertIn("同版本 0.2.3", outcome.notes[-1])

    def test_github_without_notes_then_with_notes_still_backfills(self) -> None:
        """真实时序：npm 先到 → GitHub 空 body 被抑制 → body 补上后回填原事件。"""
        _, first_ids, _ = self.store(self.NPM, [self.npm_signal("0.2.3")])
        event_id = first_ids[0]
        self.mark_delivered(event_id)

        # 第一轮 GitHub：新 tag 还没有更新日志，不新建事件。
        outcome, empty_ids, _ = self.store(
            self.RELEASE, [self.release_signal("dsh-v0.2.3")], self.LATER)
        self.assertEqual(empty_ids, [])
        self.assertEqual(len(self.rows()), 1)
        self.assertIn("不再单独出事件", outcome.notes[-1])

        # 第二轮 GitHub：官方补上更新日志，回填 npm 那条事件并重新上站。
        outcome, note_ids, _ = self.store(
            self.RELEASE, [self.release_signal("dsh-v0.2.3", self.NOTES)],
            "2026-12-05T12:00:00+08:00")
        self.assertEqual(note_ids, [event_id])
        self.assertEqual(len(self.rows()), 1)
        row = store.get_event(self.conn, event_id)
        self.assertEqual(json.loads(row["structured_json"])["release_note"],
                         self.NOTES)
        self.assertEqual(row["published"], 0)
        self.assertIn("回填", outcome.notes[-1])

    def test_different_versions_each_get_an_event(self) -> None:
        """0.2.3 与 0.2.4 不是同一次发布，各自成事件。"""
        self.store(self.RELEASE, [self.release_signal("v0.2.3")])
        outcome, event_ids, _ = self.store(
            self.NPM, [self.npm_signal("0.2.4")], self.LATER)
        self.assertEqual(len(event_ids), 1)
        self.assertEqual(len(self.rows()), 2)
        self.assertFalse(any("同版本" in note for note in outcome.notes))

    def test_same_task_late_notes_still_backfill_via_d2(self) -> None:
        """同来源重复：保持现有 D2 行为，由 _backfill_release_event 回填。"""
        _, first_ids, _ = self.store(
            self.RELEASE, [self.release_signal("v0.2.3")])
        event_id = first_ids[0]
        self.mark_delivered(event_id)

        outcome, second_ids, builder = self.store(
            self.RELEASE, [self.release_signal("v0.2.3", self.NOTES)], self.LATER)
        self.assertEqual(second_ids, [event_id])
        self.assertEqual(len(self.rows()), 1)
        builder.assert_not_called()
        row = store.get_event(self.conn, event_id)
        self.assertEqual(json.loads(row["structured_json"])["release_note"],
                         self.NOTES)
        self.assertEqual(row["published"], 0)
        self.assertFalse(any("同版本" in note for note in outcome.notes),
                         "同来源走 D2，不经过跨来源闸门")

    def test_event_outside_30_day_window_does_not_suppress(self) -> None:
        """超出 30 天窗口的旧版本不抑制：宁可多报一条，不能吞掉重发。"""
        _, first_ids, _ = self.store(
            self.RELEASE, [self.release_signal("v0.2.3")])
        now = self.age_event(first_ids[0])
        outcome, event_ids, _ = self.store(
            self.NPM, [self.npm_signal("0.2.3")], now)
        self.assertEqual(len(event_ids), 1)
        self.assertEqual(len(self.rows()), 2)
        self.assertFalse(any("同版本" in note for note in outcome.notes))

    # ------------------------------------------------------------ 额外边界

    def test_desktop_version_does_not_participate_in_cross_source_dedupe(self) -> None:
        """桌面端不参与跨来源闸门：下载链接 / 通道字段必须跟着独立事件保留。"""
        desktop_signal = {
            "kind": "desktop_release", "platform": "win-x64",
            "version": "1.2.0", "release_date": "2026-12-05",
            "detail": "win-x64/stable 版本 1.1 → 1.2.0",
            "download_url": "https://download.deepseek.com/dsh-desk/win-x64/DSH-1.2.0.exe",
        }
        _, first_ids, _ = self.store(self.DESKTOP, [desktop_signal])
        self.assertEqual(len(first_ids), 1)
        structured = json.loads(store.get_event(
            self.conn, first_ids[0])["structured_json"])
        self.assertEqual(structured["version"], "1.2.0")
        self.assertTrue(structured["desktop_files"], "桌面端下载区块不能被吞")

        outcome, event_ids, _ = self.store(
            self.NPM, [self.npm_signal("1.2.0")], self.LATER)
        self.assertEqual(len(event_ids), 1,
                         "桌面端不在闸门集合里，npm 同版本仍独立成事件")
        self.assertEqual(len(self.rows()), 2)
        self.assertFalse(any("同版本" in note for note in outcome.notes))

    def test_mobile_app_version_does_not_suppress_release(self) -> None:
        """手机 App 的 2.0.0 与 DSH 发版 2.0.0 不是一回事，不能互相吞。"""
        store.upsert_event(self.conn, {
            "id": "pipeline:app:app.versions:aaa:20261205",
            "source": "app", "kind": "app", "level": 1,
            "structured_json": json.dumps(
                {"platform": "ios", "version": "2.0.0"}, ensure_ascii=False),
        })
        outcome, event_ids, _ = self.store(
            self.RELEASE, [self.release_signal("v2.0.0")])
        self.assertEqual(len(event_ids), 1)
        self.assertEqual(len(self.rows()), 2)
        self.assertFalse(any("同版本" in note for note in outcome.notes))

    def test_newer_unrelated_same_version_event_does_not_hide_release(self) -> None:
        """窗口里后创建的手机 App 同版本事件不能挡在发版事件前面（查询按时间倒序）。"""
        _, first_ids, _ = self.store(self.NPM, [self.npm_signal("0.2.3")])
        event_id = first_ids[0]
        self.mark_delivered(event_id)
        app_id = "pipeline:app:app.versions:bbb:20261205"
        store.upsert_event(self.conn, {
            "id": app_id, "source": "app", "kind": "app", "level": 1,
            "structured_json": json.dumps(
                {"platform": "ios", "version": "0.2.3"}, ensure_ascii=False),
        })
        self.conn.execute(
            "UPDATE events SET created_at = ? WHERE id = ?",
            ("2026-12-05T10:30:00+08:00", app_id))
        self.conn.commit()
        outcome, second_ids, _ = self.store(
            self.RELEASE, [self.release_signal("dsh-v0.2.3", self.NOTES)], self.LATER)
        self.assertEqual(second_ids, [event_id], "手机 App 事件不能挡住发版回填")
        self.assertEqual(len(self.rows()), 2)
        structured = json.loads(store.get_event(self.conn, event_id)["structured_json"])
        self.assertEqual(structured["release_note"], self.NOTES)
        self.assertIn("回填", outcome.notes[-1])

    def test_page_task_never_uses_version_gate(self) -> None:
        """页面类任务即使信号里带 version 也不参与（只看任务口径）。"""
        task = {"id": "harness.page", "compare": "page", "label": "Harness 宣传页"}
        _, event_ids, _ = self.store(
            task, [{"kind": "release", "tag": "v0.2.3", "detail": "页面里出现了版本号"}],
            level=1, key="page")
        self.assertEqual(len(event_ids), 1)
        # page 任务不造 structured，也就不可能命中版本闸门。
        row = store.get_event(self.conn, event_ids[0])
        self.assertEqual(json.loads(row["structured_json"]), {})

    def test_window_constant_is_read_at_call_time(self) -> None:
        """30 天窗口是模块常量：测试替换后立即生效（HANDOFF 的要求）。"""
        _, first_ids, _ = self.store(
            self.RELEASE, [self.release_signal("v0.2.3")])
        now = self.age_event(first_ids[0])
        with mock.patch.object(store, "VERSION_DEDUPE_WINDOW_DAYS", 60):
            outcome, event_ids, _ = self.store(
                self.NPM, [self.npm_signal("0.2.3")], now)
        self.assertEqual(event_ids, [], "窗口放大到 60 天后应命中")
        self.assertEqual(len(self.rows()), 1)
        self.assertIn("同版本 0.2.3", outcome.notes[-1])

    def test_release_task_ids_stay_in_sync_with_config(self) -> None:
        """硬编码的发版任务集合必须和 config 里的 compare 口径一致。"""
        expected = {
            str(task["id"])
            for source in config.SOURCES.values()
            for task in source.get("tasks", ())
            if str(task.get("compare") or "") in run._RELEASE_COMPARE_KINDS
        }
        self.assertEqual(expected, set(run._RELEASE_TASK_IDS))


class NpmVersionAnchorTests(unittest.TestCase):
    """npm 信号 / structured 必须带 version，跨来源闸门才有锚点。"""

    def setUp(self) -> None:
        self.dir = temp_dir("npm-anchor-")
        self.addCleanup(cleanup, self.dir)
        self.task = config.task("harness.npm")

    CYCLE = "2026-12-05T10:00:00+08:00"

    def _baseline(self) -> compare.Baseline:
        baseline = compare.Baseline("harness.npm", self.dir)
        baseline.put("npm_tags", {"latest": "0.2.2"})
        return baseline

    def _new_outcome(self) -> compare.Outcome:
        return compare.Outcome(task_id="harness.npm", source="harness", cycle_at=self.CYCLE)

    def test_dist_tag_signal_carries_version_and_structured_anchor(self) -> None:
        outcome = self._new_outcome()
        with mock.patch.object(compare.fetch, "fetch_json",
                               return_value={"latest": "0.2.3"}), \
                mock.patch.object(compare, "_npm_full_check",
                                  return_value=([], {})):
            compare._compare_npm(self.task, self._baseline(), outcome)
        self.assertEqual(len(outcome.signals), 1)
        self.assertEqual(outcome.signals[0]["version"], "0.2.3")
        self.assertEqual(
            publish.build_structured(outcome.signals, kind="npm"),
            {"version": "0.2.3"})

    def test_full_metadata_version_anchor(self) -> None:
        """全量元数据：单版本带锚点；多版本汇总信号不能拿第一个版本冒充整条事件。"""
        for name, new_versions, expected in (
                ("test_full_metadata_single_new_version_carries_version",
                 ["0.2.3"], {"version": "0.2.3"}),
                ("test_full_metadata_multi_new_versions_have_no_single_anchor",
                 ["0.2.3", "0.2.4"], {})):
            with self.subTest(name=name):
                baseline = self._baseline()
                baseline.put("npm_versions", ["0.2.2"])
                meta = {"time": {"0.2.2": "2026-01-01T00:00:00Z"},
                        "versions": {"0.2.2": {}}}
                for version in new_versions:
                    meta["time"][version] = "2026-02-01T00:00:00Z"
                    meta["versions"][version] = {}
                with mock.patch.object(compare.fetch, "fetch_json", return_value=meta):
                    signals, _ = compare._npm_full_check(
                        self.task, baseline, self._new_outcome(), full=True)
                self.assertEqual(publish.build_structured(signals, kind="npm"), expected)
                self.assertEqual([item["version"] for item in signals if "version" in item],
                                 new_versions if expected else [])


class EndToEndRoundTests(unittest.TestCase):
    """真实 compare → _run_task 的跨轮验证：基线正常前进，回填后不再重复出事件。"""

    def setUp(self) -> None:
        self.tmp = temp_dir("version-e2e-")
        self.addCleanup(cleanup, self.tmp)
        self.conn = store.open_db(self.tmp / config.DB_FILENAME)
        self.addCleanup(self.conn.close)
        self.npm_tags = {"latest": "0.2.2"}
        self.releases: list[dict] = [
            {"tag_name": "dsh-v0.2.2", "published_at": "2026-12-01T00:00:00Z",
             "name": "dsh-v0.2.2", "body": ""},
        ]
        self.npm_task = config.task("harness.npm")
        self.release_task = config.task("harness.release")

    def fake_json(self, url: str, **_kwargs):
        if "dist-tags" in url:
            return dict(self.npm_tags)
        if "releases" in url:
            return list(self.releases)
        if "registry.npmjs.org" in url:
            return {"time": {"0.2.2": "2026-12-01T00:00:00Z",
                             "0.2.3": "2026-12-05T00:00:00Z"},
                    "versions": {"0.2.2": {}, "0.2.3": {}}}
        raise AssertionError("未预期的抓取地址：" + url)

    def fake_response(self, url: str, **_kwargs) -> FakeConn:
        """条件请求（B-01）拿到的是响应：把同一份假数据包成 JSON 响应。"""
        raw = json.dumps(self.fake_json(url)).encode("utf-8")
        return FakeConn(body=raw, url=url, headers={
            "Content-Type": "application/json", "Content-Length": str(len(raw))})

    def run_task(self, task: dict, cycle_at: str):
        with mock.patch.object(compare.fetch, "fetch_json",
                               side_effect=self.fake_json), \
                mock.patch.object(compare.fetch, "fetch_with_retry",
                                  side_effect=self.fake_response), \
                mock.patch.object(run.judge, "build_package",
                                  return_value={}):
            return run._run_task(
                self.conn, task["id"].split(".", 1)[0], task,
                data_dir=self.tmp, cycle_at=cycle_at, full=False)

    def rows(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM events ORDER BY created_at, id").fetchall()]

    def test_npm_then_github_rounds_keep_one_event(self) -> None:
        # 两轮先建基线（npm 与 GitHub 各一次）。
        self.run_task(self.npm_task, "2026-12-05T10:00:00+08:00")
        self.run_task(self.release_task, "2026-12-05T10:01:00+08:00")
        self.assertEqual(self.rows(), [])

        # npm 先报 0.2.3：1 条事件。
        self.npm_tags = {"latest": "0.2.3"}
        _, _, npm_ids, _ = self.run_task(self.npm_task, "2026-12-05T10:02:00+08:00")
        self.assertEqual(len(npm_ids), 1)
        event_id = npm_ids[0]
        self.assertEqual(len(self.rows()), 1)

        # GitHub 晚到、带更新日志：回填同一条事件，不新建。
        self.releases.append({
            "tag_name": "dsh-v0.2.3", "published_at": "2026-12-05T00:00:00Z",
            "name": "dsh-v0.2.3", "body": "## 新功能\n\n- 支持更长的上下文\n"})
        outcome, _, release_ids, _ = self.run_task(self.release_task,
                                                  "2026-12-05T10:03:00+08:00")
        self.assertEqual(release_ids, [event_id])
        self.assertEqual(len(self.rows()), 1)
        self.assertIn("回填", outcome.notes[-1])
        row = store.get_event(self.conn, event_id)
        structured = json.loads(row["structured_json"])
        self.assertEqual(structured["version"], "0.2.3")
        self.assertEqual(structured["release_note"]["blocks"][0]["text"], "新功能")
        self.assertEqual(row["published"], 0)

        # 下一轮两边都没有新变化：基线已前进，不会重复出事件 / 重复回填。
        _, _, again_npm, _ = self.run_task(self.npm_task, "2026-12-05T10:04:00+08:00")
        _, _, again_release, _ = self.run_task(self.release_task,
                                              "2026-12-05T10:05:00+08:00")
        self.assertEqual(again_npm, None)
        self.assertEqual(again_release, None)
        self.assertEqual(len(self.rows()), 1)


if __name__ == "__main__":
    unittest.main()
