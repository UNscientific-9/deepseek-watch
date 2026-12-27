"""耗时埋点自测：判读 / 上站的耗时、轮次、工具次数要真的落库，并且能汇总成人能读的数字。

埋点只服务观测（2026-12-13 补）：判读一条 90~315 秒、上站 1~2 秒，之前全靠翻日志。
这里保护四件事：写进去不丢、按类型取得到、过期会清、判读分路（模型 / 直接事件）分得开。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from pipeline import config, judge, judge_agent, metrics, publish, run, store

TMP_ROOT = Path(__file__).resolve().parents[2] / ".tmp" / "pipeline-tests"


class FakePost:
    def __init__(self, status: int = 200, text: str = '{"ok": true, "accepted": 1}') -> None:
        self.status = status
        self.text = text
        self.calls: list[tuple[str, bytes]] = []

    def __call__(self, url: str, headers: dict, body: bytes):
        self.calls.append((url, body))
        return self.status, self.text


def make_event(**overrides) -> dict:
    event = {"id": "docs:job-42", "source": "docs", "kind": "page_text", "level": 2,
             "title": "标题", "summary": "摘要",
             "created_at": "2024-01-02T03:04:05+08:00"}
    event.update(overrides)
    return event


def make_analysis(**overrides) -> dict:
    answer = {
        "level": 3,
        "summary_points": ["输入价格从每百万 1 元上调到 2 元"],
        "analysis": {"sections": [
            {"title": "价格", "text": "输入价格从 1 元上调到 2 元。"}]},
        "impact": "调用成本上升",
        "advice": "按新价格重新评估预算",
        "evidence": [{"claim": "输入价格上调", "quote": "输入价格 2 元",
                      "locator": "signal:0 page:https://x 第 12 行"}],
        "no_change_check": {"answer": "本轮有变化",
                            "basis": ["signal:0 page:https://x 第 12 行"]},
        "major_topic": {"hit": True, "kind": "价格", "why": "涉及计费价格"},
    }
    answer.update(overrides)
    return answer


class MetricsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = TMP_ROOT / uuid.uuid4().hex
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = store.open_db(self.dir / config.DB_FILENAME)

    def tearDown(self) -> None:
        try:
            self.db.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def rows(self, kind: str | None = None) -> list[dict]:
        return store.metrics_since(self.db, "2000-01-01T00:00:00+08:00", kind)

    def test_log_statistics_across_large_lines_and_partial_tail(self):
        path = self.dir / "sample.jsonl"
        self.assertEqual(judge_agent.log_stats(path)["turns"], 0)
        with path.open("w", encoding="utf-8") as stream:
            for turn in range(1, 8):
                for item in [
                    {"type": "turn_start"},
                    {"type": "tool_execution_start", "toolName": "read"},
                    {"type": "tool_execution_end", "isError": turn == 1, "content": "字" * 50000},
                    {"type": "message_end", "message": {
                        "role": "assistant", "durationMs": turn * 10,
                        "usage": {"input": 10, "output": 2, "cacheRead": 3, "cacheWrite": 4,
                                  "cost": {"total": 0.01}}}},
                ]:
                    print(json.dumps(item, ensure_ascii=False), file=stream)
            stream.write('{"type":')
        self.assertEqual(judge_agent.log_stats(path), {
            "bash_scripts": 0, "write_scripts": 0, "script_total": 0,
            "script_purposes": {"answer": 0, "diff": 0, "json": 0, "search": 0, "other": 0},
            "search_kinds": {"line": 0, "fragment": 0, "regex": 0, "locate": 0, "other": 0},
            "turns": 7, "tool_calls": 7, "tool_errors": 1, "by_tool": {"read": 7},
            "input": 70, "output": 14, "cache_read": 21, "cache_write": 28, "cost": 0.07,
            "slowest": [{"kind": "model", "ms": i * 10, "turn": i} for i in range(7, 2, -1)],
        })

    def test_record_and_query_round_trip(self) -> None:
        store.record_metric(self.db, "judge", "e1", 1234,
                            {"mode": "model", "turns": 12})
        rows = self.rows("judge")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ms"], 1234)
        self.assertEqual(json.loads(rows[0]["detail_json"])["turns"], 12)
        self.assertEqual(self.rows("publish"), [], "按类型取要真的过滤")

    def test_prune_drops_rows_older_than_window(self) -> None:
        store.record_metric(self.db, "judge", "old", 10)
        old_at = (datetime.now(timezone.utc) - timedelta(days=40)).astimezone()
        self.db.execute("UPDATE metrics SET at = ? WHERE ref = 'old'",
                        (old_at.isoformat(timespec="seconds"),))
        self.db.commit()
        store.record_metric(self.db, "judge", "new", 10)
        self.assertEqual(store.prune_metrics(self.db, 30), 1)
        self.assertEqual([row["ref"] for row in self.rows()], ["new"])

    def test_summarize_splits_model_and_direct(self) -> None:
        for mode, ms in (("model", 120000), ("model", 180000), ("direct", 400)):
            store.record_metric(self.db, "judge", "e1", ms,
                                {"mode": mode, "turns": 10, "tool_calls": 20})
        store.record_metric(self.db, "publish", "e1", 1800, {"ok": True, "status": 200})
        text = metrics.summarize(self.db, days=7)
        self.assertIn("判读", text)
        self.assertIn("上站", text)
        self.assertIn("模型 2 条", text)
        self.assertIn("直接事件 1 条", text)
        self.assertIn("轮次 中位 10", text)

    def test_summarize_without_rows_says_so(self) -> None:
        self.assertIn("没有记录", metrics.summarize(self.db))

    def test_judge_metric_reads_pi_log(self) -> None:
        workdir = self.dir / "judge-x"
        workdir.mkdir()
        (workdir / judge_agent.LOG_NAME).write_text("\n".join([
            json.dumps({"type": "turn_start"}),
            json.dumps({"type": "tool_execution_start", "toolName": "bash"}),
            json.dumps({"type": "message_end", "message": {
                "role": "assistant",
                "usage": {"input": 100, "output": 20, "cacheRead": 900,
                          "cost": {"total": 0.01}}}}),
        ]), encoding="utf-8")
        judge._record_judge_metric(self.db, "e1", "model", time.monotonic() - 2.0,
                                   workdir=str(workdir), ok=True)
        row = self.rows("judge")[0]
        detail = json.loads(row["detail_json"])
        self.assertEqual(detail["mode"], "model")
        self.assertEqual((detail["turns"], detail["tool_calls"]), (1, 1))
        self.assertEqual(detail["cache_read"], 900)
        self.assertGreaterEqual(row["ms"], 2000)

    def test_judge_metric_survives_missing_log(self) -> None:
        judge._record_judge_metric(self.db, "e1", "fingerprint", time.monotonic(),
                                   workdir=str(self.dir / "nope"), ok=False)
        detail = json.loads(self.rows("judge")[0]["detail_json"])
        self.assertEqual(detail["mode"], "fingerprint")
        self.assertFalse(detail["ok"])
        self.assertEqual(detail["turns"], 0)

    def test_script_and_review_stats_count_only_instrumented_attempts(self) -> None:
        store.record_metric(self.db, "judge", "legacy", 50, {"turns": 2})
        work = self.dir / "script-usage"
        work.mkdir()
        commands = ["python3 tools/q.py window secret_marker", "python3 -c 'print(1)'",
                    "python3 - <<'PY'\nimport difflib\nPY"]
        (work / judge_agent.LOG_NAME).write_text("\n".join(
            json.dumps({"type": "tool_execution_start", "toolName": "bash",
                        "args": {"command": command}}) for command in commands), encoding="utf-8")
        (work / "draft.json").write_text("{}", encoding="utf-8")
        judge._record_judge_metric(self.db, "current", "model", time.monotonic(),
                                   workdir=str(work), ok=False)
        report = metrics.summarize(self.db)
        self.assertIn("临时脚本估计 2 次，涉及 1/1 次判读", report)
        self.assertIn("差异 1", report)
        self.assertIn("未完成 1", report)
        self.assertNotIn("secret_marker", report)

    def test_search_kinds_round_trip_separates_legacy_and_never_stores_text(self) -> None:
        store.record_metric(self.db, "judge", "old", 50,
                            {"script_total": 3, "script_purposes": {"search": 3}})
        work = self.dir / "search"
        work.mkdir()
        commands = ["python3 -c 'print(s.find(\"private_marker\"))'",
                    "python3 -c 'print(s.splitlines()[2:5])'",
                    "python3 tools/q.py window private_marker --proof"]
        (work / judge_agent.LOG_NAME).write_text("\n".join(
            json.dumps({"type": "tool_execution_start", "toolName": "bash",
                        "args": {"command": command}}) for command in commands), encoding="utf-8")
        judge._record_judge_metric(self.db, "new", "model", time.monotonic(),
                                   workdir=str(work), ok=True)
        report = metrics.summarize(self.db)
        self.assertIn("定位 5", report)
        self.assertIn("有细分记录的定位脚本 2 次", report)
        self.assertIn("按行 1", report)
        self.assertIn("字面定位 1", report)
        self.assertNotIn("private_marker", report + str(self.rows("judge")))

    def test_judge_metric_survives_log_stats_failure(self) -> None:
        """日志统计炸了也要留下耗时记录，且不能把判读带崩。"""
        with mock.patch.object(judge_agent, "log_stats",
                               side_effect=RuntimeError("boom")):
            judge._record_judge_metric(self.db, "e1", "model", time.monotonic(),
                                       workdir=str(self.dir), ok=True)
        detail = json.loads(self.rows("judge")[0]["detail_json"])
        self.assertEqual(detail["mode"], "model")
        self.assertTrue(detail["ok"])
        self.assertNotIn("turns", detail)

    def test_publish_records_metric(self) -> None:
        with mock.patch.dict(os.environ, {
                "INGEST_TOKEN": "test-token", "INGEST_URL": "",
                "INGEST_ALLOWED_HOST": ""}, clear=False), \
                mock.patch.object(publish, "RETRY_DELAYS", (0, 0)):
            store.upsert_event(self.db, make_event())
            store.set_analysis(self.db, "docs:job-42", make_analysis(), 3)
            ok = publish.publish_event(self.db, "docs:job-42", post=FakePost())
        self.assertTrue(ok)
        rows = self.rows("publish")
        self.assertEqual(len(rows), 1)
        detail = json.loads(rows[0]["detail_json"])
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["status"], 200)
        self.assertGreater(detail["bytes"], 0)

    def test_metrics_cli_is_read_only(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = run.main(["--metrics", "7", "--data-dir", str(self.dir)])
        self.assertEqual(code, run.EXIT_OK)
        self.assertIn("没有记录", out.getvalue())

    def test_diagnostics_missing_db_do_not_initialize_state(self) -> None:
        target = self.dir / "not-restored"
        for options in (["--metrics", "7"], ["--delivery"], ["--evidence", "event-id"]):
            with self.subTest(options=options), contextlib.redirect_stderr(io.StringIO()) as err:
                code = run.main(["--data-dir", str(target), *options])
                self.assertEqual(code, 2)
                self.assertIn("没有巡检数据库", err.getvalue())
                self.assertFalse(target.exists())


class DiagnosticsReadOnlyCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = TMP_ROOT / ("diagnostics-" + uuid.uuid4().hex)
        self.root.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _data_dir(self, name: str = "data") -> Path:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _db_path(self, data_dir: Path) -> Path:
        return config.data_paths(data_dir).db

    def _cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _assert_failed_unchanged(
            self, data_dir: Path, db_path: Path, expected_error: str,
            secret: str = "") -> None:
        before = db_path.read_bytes()
        entries = sorted(path.name for path in data_dir.iterdir())
        for options in (["--metrics", "7"], ["--delivery"], ["--evidence", "事件"]):
            with self.subTest(options=options):
                code, out, err = self._cli(
                    ["--data-dir", str(data_dir), *options])
                self.assertEqual(code, 2)
                self.assertIn(expected_error, err)
                self.assertEqual(db_path.read_bytes(), before)
                self.assertEqual(
                    sorted(path.name for path in data_dir.iterdir()), entries)
                self.assertNotIn("Traceback", err)
                if secret:
                    self.assertNotIn(secret, out + err)

    def test_bad_database_files_are_rejected_without_changes(self) -> None:
        empty_dir = self._data_dir("empty")
        empty_db = self._db_path(empty_dir)
        empty_db.write_bytes(b"")
        self._assert_failed_unchanged(empty_dir, empty_db, "空文件")

        corrupt_dir = self._data_dir("corrupt")
        corrupt_db = self._db_path(corrupt_dir)
        corrupt_db.write_bytes(b"not sqlite \xe4\xb8\xad\xe6\x96\x87 SECRET-CORRUPT")
        self._assert_failed_unchanged(
            corrupt_dir, corrupt_db, "损坏", "SECRET-CORRUPT")

        unrelated_dir = self._data_dir("unrelated")
        unrelated_db = self._db_path(unrelated_dir)
        raw = sqlite3.connect(str(unrelated_db))
        try:
            raw.execute("CREATE TABLE unrelated (secret TEXT)")
            raw.execute("INSERT INTO unrelated VALUES (?)", ("SECRET-UNRELATED",))
            raw.commit()
        finally:
            raw.close()
        self._assert_failed_unchanged(
            unrelated_dir, unrelated_db, "不兼容", "SECRET-UNRELATED")

        incompatible_dir = self._data_dir("incompatible")
        incompatible_db = self._db_path(incompatible_dir)
        raw = sqlite3.connect(str(incompatible_db))
        try:
            raw.executescript(
                """
                CREATE TABLE events (
                    id TEXT PRIMARY KEY, source TEXT, kind TEXT,
                    level INTEGER, title TEXT
                );
                CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE metrics (at TEXT, kind TEXT, ref TEXT, ms INTEGER);
                INSERT INTO state VALUES ('secret', 'SECRET-INCOMPATIBLE');
                """
            )
            raw.commit()
        finally:
            raw.close()
        self._assert_failed_unchanged(
            incompatible_dir, incompatible_db, "不兼容", "SECRET-INCOMPATIBLE")

    def test_empty_evidence_id_is_rejected_before_formal_run(self) -> None:
        data_dir = self._data_dir()
        db_path = self._db_path(data_dir)
        conn = store.open_db(db_path)
        conn.close()
        before = db_path.read_bytes()
        entries = sorted(path.name for path in data_dir.iterdir())
        for value in ("", "   "):
            with self.subTest(value=value):
                code, out, err = self._cli(
                    ["--data-dir", str(data_dir), "--evidence", value])
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("事件编号不能为空", err)
                self.assertEqual(db_path.read_bytes(), before)
                self.assertEqual(
                    sorted(path.name for path in data_dir.iterdir()), entries)

        missing = self.root / "missing-empty-evidence"
        code, out, err = self._cli(
            ["--data-dir", str(missing), "--evidence", ""])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("事件编号不能为空", err)
        self.assertFalse(missing.exists())

    def test_diagnostics_read_wal_and_are_really_read_only(self) -> None:
        data_dir = self._data_dir("巡检 数据 #%&+()[]';,=@")
        db_path = self._db_path(data_dir)
        event_id = "事件 #1%&+()[]';,=@"
        title = "中文标题 #%&+"
        writer = store.open_db(db_path)
        self.addCleanup(writer.close)
        store.upsert_event(writer, {
            "id": event_id, "source": "docs", "kind": "page_text", "level": 2,
            "title": title, "summary": "摘要", "evidence_json": "{}",
        })
        store.set_analysis(writer, event_id, make_analysis(), 2)
        store.mark_published(writer, event_id)
        store.state_set(
            writer, run.DELIVERY_ERROR_PREFIX + "publish:" + event_id,
            "发布失败 #%&")
        store.record_metric(
            writer, "judge", event_id, 1500, {"mode": "model", "turns": 3})
        wal_path = Path(str(db_path) + "-wal")
        self.assertTrue(wal_path.exists())
        main_before = db_path.read_bytes()

        code, out, err = self._cli(
            ["--data-dir", str(data_dir), "--metrics", "7"])
        self.assertEqual(code, run.EXIT_OK)
        self.assertIn("耗时观测", out)
        self.assertIn("判读", out)
        self.assertEqual(err, "")

        code, out, err = self._cli(
            ["--data-dir", str(data_dir), "--delivery", event_id])
        self.assertEqual(code, run.EXIT_OK)
        self.assertIn(event_id, out)
        self.assertIn(title, out)
        self.assertIn("已上站", out)
        self.assertIn("发布失败 #%&", out)
        self.assertEqual(err, "")

        code, out, err = self._cli(
            ["--data-dir", str(data_dir), "--delivery"])
        self.assertEqual(code, run.EXIT_OK)
        self.assertIn(event_id, out)
        self.assertEqual(err, "")

        code, out, err = self._cli(
            ["--data-dir", str(data_dir), "--evidence", event_id])
        self.assertEqual(code, run.EXIT_OK)
        self.assertIn(event_id, out)
        self.assertIn(title, out)
        self.assertIn("原件指针", out)
        self.assertEqual(err, "")

        self.assertEqual(db_path.read_bytes(), main_before)
        self.assertTrue(wal_path.exists())

        reader = store.open_db_readonly(db_path)
        try:
            self.assertEqual(reader.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(
                str(reader.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                "wal")
            with self.assertRaises(sqlite3.OperationalError):
                reader.execute(
                    "INSERT INTO state (key, value) VALUES ('probe', 'x')")
            with self.assertRaises(sqlite3.OperationalError):
                reader.execute("CREATE TABLE should_not_exist (value TEXT)")
        finally:
            reader.close()
        self.assertEqual(store.state_get(writer, "probe", ""), "")
        self.assertEqual(db_path.read_bytes(), main_before)
        self.assertTrue(wal_path.exists())

    def test_diagnostics_keep_delete_journal_mode_and_files_unchanged(self) -> None:
        data_dir = self._data_dir()
        db_path = self._db_path(data_dir)
        conn = store.open_db(db_path)
        try:
            store.upsert_event(conn, {
                "id": "e1", "source": "docs", "kind": "page_text",
                "level": 2, "title": "标题", "summary": "摘要",
                "evidence_json": "{}",
            })
            store.record_metric(conn, "publish", "e1", 100, {"ok": True})
        finally:
            conn.close()
        raw = sqlite3.connect(str(db_path))
        try:
            self.assertEqual(
                str(raw.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower(),
                "delete")
        finally:
            raw.close()
        before = db_path.read_bytes()
        entries = sorted(path.name for path in data_dir.iterdir())

        for options in (["--metrics", "7"], ["--delivery"], ["--evidence", "e1"]):
            with self.subTest(options=options):
                code, out, err = self._cli(
                    ["--data-dir", str(data_dir), *options])
                self.assertEqual(code, run.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(db_path.read_bytes(), before)
                self.assertEqual(
                    sorted(path.name for path in data_dir.iterdir()), entries)

        reader = store.open_db_readonly(db_path)
        try:
            self.assertEqual(
                str(reader.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                "delete")
        finally:
            reader.close()


if __name__ == "__main__":
    unittest.main()
