"""pipeline.judge_archive 自测：工作区 → 事件包、失败保留、旧归档清理。

2026-12-10 口径：事件包是判读工作目录原样（目录 + 硬链接），不再是 tar.gz。
锁定的性质：整个工作区一份不落、old/ new/ 与证据同 inode、成功后删工作区、
失败时保留现场、旧 tar.gz 归档仍能按原口径清掉。
"""

from __future__ import annotations

import os
import sqlite3
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from pipeline import config, evidence, judge, judge_agent, judge_archive, store
from pipeline.tests.support import cleanup, temp_dir


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _restore_root(old: Path) -> None:
    evidence.ROOT = old


def _make_workspace(root):
    """造一个和真实判读工作区同形状的目录（analysis.json / old / new / 各类材料）。"""
    workdir = root / "judge-abc-123"
    _write(workdir / "analysis.json", '{"level": 2, "title": "测试结论"}')
    _write(workdir / "judge_agent.log", "judge_agent 运行日志")
    _write(workdir / "index.md", "# 变化索引")
    _write(workdir / "derived.diff", "--- derived/old/bundle_facts.json")
    _write(workdir / "metadata.json", '{"files": []}')
    _write(workdir / "full.diff", "--- old/a.js\n+++ new/a.js\n@@ -1 +1 @@\n-a\n+b")
    _write(workdir / "old" / "a.js", "const a = 1;\n")
    _write(workdir / "new" / "a.js", "const a = 2;\n")
    _write(workdir / "tools" / "q.py", "# 查询工具")
    return workdir


class ArchiveWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir("judge-archive-")
        self.addCleanup(cleanup, self.tmp)
        self._old_root = evidence.ROOT
        evidence.ROOT = self.tmp / "evidence"
        self.addCleanup(_restore_root, self._old_root)

    def _archived(self, **kwargs):
        """造一个工作区并归档；kwargs 原样传给 archive_workspace（event_id 默认 evt）。"""
        kwargs.setdefault("event_id", "evt")
        workdir = _make_workspace(self.tmp)
        return workdir, judge_archive.archive_workspace(workdir, **kwargs)

    def test_archive_contains_whole_workspace_and_removes_source(self) -> None:
        workdir, archived = self._archived(event_id="pipeline:platform:2026-12-10")

        self.assertEqual(archived,
                         evidence.bundle_path("pipeline:platform:2026-12-10"))
        self.assertTrue(archived.is_dir(), "事件包是目录（原样），不是 tar.gz")
        self.assertFalse(workdir.exists(), "归档成功后原工作区必须删除")
        for name in ("analysis.json", "judge_agent.log", "index.md", "derived.diff",
                     "metadata.json", "full.diff", "old/a.js", "new/a.js",
                     "tools/q.py", "bundle.json"):
            self.assertTrue((archived / name).is_file(), name)
        self.assertIn("测试结论",
                      (archived / "analysis.json").read_text(encoding="utf-8"))

    def test_archive_links_instead_of_copying(self) -> None:
        """old/ new/ 与工作区是同一份字节：不复制就不会多占磁盘。"""
        # 保留工作区，否则没得比 inode
        with mock.patch.object(judge_archive.shutil, "rmtree"):
            workdir, archived = self._archived()
        for name in ("old", "new"):
            with self.subTest(name=name):
                self.assertEqual((archived / name / "a.js").stat().st_ino,
                                 (workdir / name / "a.js").stat().st_ino)

    def test_missing_workspace_returns_none(self) -> None:
        self.assertIsNone(judge_archive.archive_workspace(self.tmp / "nope"))

    def test_archive_failure_keeps_workspace_and_cleans_temp(self) -> None:
        workdir = _make_workspace(self.tmp)
        with mock.patch.object(evidence, "save_bundle", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            judge_archive.archive_workspace(workdir, event_id="evt")
        self.assertTrue((workdir / "analysis.json").is_file(), "失败时原工作区必须保留")
        self.assertEqual(list((self.tmp / "evidence").rglob(".build-*")), [],
                         "失败后不能留下半成品临时目录")

    def test_symlinks_inside_workspace_are_skipped(self) -> None:
        workdir = _make_workspace(self.tmp)
        outside = self.tmp / "outside-secret.txt"
        outside.write_text("不该进事件包", encoding="utf-8")
        try:
            os.symlink(outside, workdir / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("当前平台不支持创建符号链接")
        archived = judge_archive.archive_workspace(workdir, event_id="evt")
        self.assertFalse((archived / "link.txt").exists())
        self.assertTrue((archived / "analysis.json").is_file())

    def test_symlink_filter_skips_entry_without_os_support(self) -> None:
        """Windows 建不了符号链接时也要验证过滤逻辑：link.txt 被判定为链接就不入包。"""
        workdir = _make_workspace(self.tmp)
        (workdir / "link.txt").write_text("不该进事件包", encoding="utf-8")
        real_is_symlink = Path.is_symlink

        def fake_is_symlink(self):
            if self.name == "link.txt":
                return True
            return real_is_symlink(self)

        with mock.patch.object(Path, "is_symlink", fake_is_symlink):
            archived = judge_archive.archive_workspace(workdir, event_id="evt")
        self.assertFalse((archived / "link.txt").exists())
        self.assertTrue((archived / "analysis.json").is_file())

    def test_bundle_name_stays_inside_root(self) -> None:
        _workdir, archived = self._archived(event_id="../../etc/passwd")
        self.assertEqual(archived, evidence.bundle_path("../../etc/passwd"))
        self.assertEqual(archived.parent.resolve(),
                         (self.tmp / "evidence" / "bundles").resolve())

    def test_archive_root_can_be_overridden(self) -> None:
        root = self.tmp / "custom"
        _workdir, archived = self._archived(archive_root=root)
        self.assertEqual(archived, root / evidence.bundle_name("evt"))
        self.assertTrue(archived.is_dir())


class PruneArchivesTests(unittest.TestCase):
    """旧格式 tar.gz 归档清理（新事件包由 evidence.prune_bundles 管，不在这里）。"""

    def setUp(self) -> None:
        self.tmp = temp_dir("judge-prune-")
        self.addCleanup(cleanup, self.tmp)
        self.root = self.tmp / "archive"
        self.now = datetime(2026, 12, 10, 12, 0, 0)

    def _touch(self, rel: str, days_ago: float) -> None:
        path = self.root / rel
        _write(path, "x")
        stamp = (self.now - timedelta(days=days_ago)).timestamp()
        os.utime(path, (stamp, stamp))

    def test_removes_archives_older_than_max_age(self) -> None:
        self._touch("2026-01-01/old.tar.gz", 100)
        self._touch("2026-12-01/recent.tar.gz", 10)
        removed = judge_archive.prune_archives(
            self.root, max_age_days=90, max_count=500, now=self.now)
        self.assertEqual(removed, 1)
        self.assertFalse((self.root / "2026-01-01/old.tar.gz").exists())
        self.assertTrue((self.root / "2026-12-01/recent.tar.gz").exists())
        self.assertFalse((self.root / "2026-01-01").exists(), "空的日期目录要一起清掉")

    def test_removes_oldest_above_max_count(self) -> None:
        for index in range(5):
            self._touch(f"2026-12-0{index + 1}/e{index}.tar.gz", 5 - index)
        removed = judge_archive.prune_archives(
            self.root, max_age_days=90, max_count=3, now=self.now)
        self.assertEqual(removed, 2)
        remaining = sorted(path.name for path in self.root.rglob("*.tar.gz"))
        self.assertEqual(remaining, ["e2.tar.gz", "e3.tar.gz", "e4.tar.gz"])

    def test_zero_disables_each_gate(self) -> None:
        self._touch("2026-01-01/old.tar.gz", 1000)
        self.assertEqual(judge_archive.prune_archives(
            self.root, max_age_days=0, max_count=0, now=self.now), 0)
        self.assertTrue((self.root / "2026-01-01/old.tar.gz").exists())

    def test_missing_root_is_noop(self) -> None:
        self.assertEqual(judge_archive.prune_archives(
            self.tmp / "nope", now=self.now), 0)

    def test_non_archive_files_are_ignored(self) -> None:
        self._touch("2026-12-09/keep.txt", 1)
        self._touch("2026-12-09/a.tar.gz", 1)
        removed = judge_archive.prune_archives(
            self.root, max_age_days=90, max_count=1, now=self.now)
        self.assertEqual(removed, 0)
        self.assertTrue((self.root / "2026-12-09/keep.txt").exists())


class PruneFailedWorkspacesTests(unittest.TestCase):
    def test_keeps_newest_under_count_and_size_limits(self) -> None:
        tmp = temp_dir("judge-failed-work-")
        self.addCleanup(cleanup, tmp)
        for index in range(4):
            work = tmp / ("judge-" + str(index))
            _write(work / "judge_agent.log", "x" * 100)
            stamp = 1_700_000_000 + index
            os.utime(work, (stamp, stamp))
        removed = judge_archive.prune_failed_workspaces(tmp, max_count=2, max_bytes=10_000)
        self.assertEqual(removed, 2)
        self.assertTrue((tmp / "judge-3").is_dir())
        self.assertTrue((tmp / "judge-2").is_dir())
        self.assertFalse((tmp / "judge-0").exists())
        self.assertFalse((tmp / "judge-1").exists())
        # 总量上限优先于条数：只保留最新的 1 份
        removed = judge_archive.prune_failed_workspaces(tmp, max_count=10, max_bytes=150)
        self.assertEqual(removed, 1)
        self.assertTrue((tmp / "judge-3").is_dir())
        self.assertFalse((tmp / "judge-2").exists())

    def test_newest_is_kept_even_when_over_byte_limit(self) -> None:
        """R2-3：最新失败现场即使超过体积上限也不能被删，删旧的。"""
        tmp = temp_dir("judge-failed-work-")
        self.addCleanup(cleanup, tmp)
        old = tmp / "judge-old"
        new = tmp / "judge-new"
        _write(old / "judge_agent.log", "x" * 100)
        _write(new / "judge_agent.log", "x" * 1000)
        os.utime(old, (1_700_000_000, 1_700_000_000))
        os.utime(new, (1_700_000_001, 1_700_000_001))
        removed = judge_archive.prune_failed_workspaces(tmp, max_count=10, max_bytes=500)
        self.assertEqual(removed, 1)
        self.assertTrue(new.is_dir())
        self.assertFalse(old.exists())

    def test_zero_limits_disable_that_gate(self) -> None:
        """0 值与同模块 prune_archives 一致表示关闭对应闸门，不能清空全部现场。"""
        tmp = temp_dir("judge-failed-work-")
        self.addCleanup(cleanup, tmp)
        for index in range(2):
            _write(tmp / ("judge-" + str(index)) / "judge_agent.log", "x" * 100)
        self.assertEqual(
            judge_archive.prune_failed_workspaces(tmp, max_count=0, max_bytes=0), 0)
        self.assertEqual(len(list(tmp.iterdir())), 2)

    def test_size_is_not_scanned_for_entries_beyond_count_limit(self) -> None:
        """R2-4：达到条数上限后不再对更旧目录做全量树大小统计。"""
        tmp = temp_dir("judge-failed-work-")
        self.addCleanup(cleanup, tmp)
        for index in range(4):
            work = tmp / ("judge-" + str(index))
            _write(work / "judge_agent.log", "x" * 100)
            os.utime(work, (1_700_000_000 + index, 1_700_000_000 + index))
        with mock.patch.object(judge_archive, "_tree_size",
                               wraps=judge_archive._tree_size) as sized:
            removed = judge_archive.prune_failed_workspaces(
                tmp, max_count=1, max_bytes=10_000)
        self.assertEqual(removed, 3)
        self.assertEqual(sized.call_count, 1)


class ArchiveWiringTests(unittest.TestCase):
    """归档时机：校验通过还不够，必须等 validate 通过 + 落库成功后才归档。"""

    ANSWER = {
        "level": 2, "title": "t", "summary_points": ["一条要点"],
        "conclusion": "结论", "analysis": {"sections": []}, "impacts": ["无需操作"],
        "evidence": [{"claim": "x", "quote": "q", "locator": "new/a.js:1"}],
        "no_change_check": {"answer": "有变化", "basis": ["new/a.js:1"]},
        "major_topic": {"hit": False, "kind": "none", "why": "不涉及"},
    }
    OUTCOME = {
        "event_id": "evt:1", "task_id": "platform.page", "source": "platform",
        "complete": True,
        "signals": [{"kind": "page_text", "page": "https://platform.deepseek.com/",
                     "before": "旧文案", "after": "新文案", "detail": "页面文案变化"}],
    }
    DECISION = {"level": 2, "reasons": [], "by_level": {2: 1}}
    PAIRS = [("a.js", "a.js", b"1", b"2")]

    def setUp(self) -> None:
        self.tmp = temp_dir("judge-archive-wiring-")
        self.addCleanup(cleanup, self.tmp)
        self.work_root = self.tmp / "work"
        self.archive_root = self.tmp / "archive"
        self._old_root = evidence.ROOT
        evidence.ROOT = self.tmp / "evidence"
        self.addCleanup(_restore_root, self._old_root)
        patches = [
            mock.patch.object(config, "JUDGE_WORK_ROOT", str(self.work_root)),
            # 旧 tar.gz 归档根：这里指向临时目录，别碰到真实数据目录。
            mock.patch.object(config, "JUDGE_ARCHIVE_ROOT", self.archive_root),
            # agent 版要 systemd-run；测试机器上不一定有，直接判定为可用。
            mock.patch.object(judge, "_agent_env_ok", return_value=True),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _bundles(self) -> list[Path]:
        return list(evidence.bundles_root().glob("*"))

    @contextmanager
    def _agent_rails(self, captured: dict, answer: dict | None = None):
        """假的 build/run_pi：造一个真实工作目录，不跑 judge_agent。"""

        def fake_build(workdir, **kwargs):
            workdir = Path(workdir)
            captured["workdir"] = workdir
            _write(workdir / "analysis.json", "{}")
            _write(workdir / "judge_agent.log", "log")
            return {}

        with mock.patch.object(judge_agent, "build_workspace", side_effect=fake_build), \
                mock.patch.object(judge_agent, "run_pi",
                                  return_value=answer if answer is not None else self.ANSWER):
            yield

    def _finalize(self, captured: dict, *, validate_reasons=None, reject_cleanup=False,
                  answer=None):
        self.conn = store.open_db(self.tmp / "events.sqlite3")
        self.addCleanup(self.conn.close)
        store.upsert_event(self.conn, {"id": "evt:1", "source": "platform"})
        store.state_set(self.conn, "judge_error:evt:1", "previous failure")
        if reject_cleanup:
            self.conn.execute("""CREATE TRIGGER stop_cleanup BEFORE DELETE ON state
                WHEN OLD.key = 'judge_error:evt:1' BEGIN SELECT RAISE(ABORT, 'blocked'); END""")
        with self._agent_rails(captured, answer), mock.patch.object(
                judge.validate, "validate", return_value=validate_reasons or []):
            return judge.finalize(self.conn, self.OUTCOME, self.DECISION, agent_pairs=self.PAIRS)

    def _judge(self, captured: dict, *, validate_reasons=None):
        """直接跑 _judge_with_agent：返回 (package, answer)。"""
        package = {"task_id": "platform.page", "source": "platform",
                   "rule": {"level": 1, "reasons": []}}
        with self._agent_rails(captured), \
                mock.patch.object(judge.validate, "validate",
                                  return_value=validate_reasons or []):
            answer = judge._judge_with_agent(package, self.PAIRS, conn=None,
                                             event_id="evt:1")
        return package, answer

    def test_evidence_pass_records_workdir_without_archiving(self) -> None:
        """答案到手只记下工作目录，归档要等校验和落库。"""
        captured: dict = {}
        package, answer = self._judge(captured)
        self.assertEqual(answer, self.ANSWER)
        self.assertEqual(package["agent_workdir"], str(captured["workdir"]))
        self.assertTrue(captured["workdir"].exists())
        self.assertEqual(self._bundles(), [])

    def test_validate_failure_keeps_workspace(self) -> None:
        """答案格式不合格：本轮放弃，工作区原样保留供人工排查。"""
        captured: dict = {}
        _package, answer = self._judge(captured, validate_reasons=["答案不合格"])
        self.assertIsNone(answer)
        workdir = captured["workdir"]
        self.assertTrue(workdir.exists(), "失败现场不能删")
        self.assertTrue((workdir / "analysis.json").is_file())
        self.assertEqual(self._bundles(), [])

    def test_finalize_validate_failure_keeps_workspace(self) -> None:
        captured: dict = {}
        answer = self._finalize(captured, validate_reasons=["答案不合格"])
        self.assertIsNone(answer)
        self.assertIsNone(store.get_event(self.conn, "evt:1")["judged_at"])
        self.assertTrue(captured["workdir"].exists(), "失败现场不能压缩")
        self.assertEqual(self._bundles(), [])

    def test_failed_cleanup_rolls_back_and_keeps_originals_unarchived(self) -> None:
        captured = {}
        with self.assertRaises(sqlite3.IntegrityError):
            self._finalize(captured, reject_cleanup=True)
        self.assertTrue(captured["workdir"].is_dir())
        self.assertFalse(self._bundles())
        self.assertIsNone(store.get_event(self.conn, "evt:1")["judged_at"])
        self.assertEqual(store.state_get(self.conn, "judge_error:evt:1"), "previous failure")

    def test_finalize_success_archives_after_store(self) -> None:
        captured: dict = {}
        answer = self._finalize(captured)
        self.assertEqual(answer, self.ANSWER)
        self.assertTrue(store.get_event(self.conn, "evt:1")["judged_at"])
        self.assertEqual(store.state_get(self.conn, "judge_error:evt:1"), "")
        self.assertFalse(captured["workdir"].exists())
        bundles = self._bundles()
        self.assertEqual(len(bundles), 1)
        self.assertEqual(bundles[0].name, evidence.bundle_name("evt:1"))
        self.assertTrue((bundles[0] / "analysis.json").is_file())

    def test_success_prunes_expired_legacy_archives(self) -> None:
        """归档成功后仍要顺带清历史 tar.gz：旧归档没人清会一直留着。"""
        stale = self.archive_root / "2026-01-01" / "stale.tar.gz"
        _write(stale, "x")
        stamp = (datetime.now() - timedelta(days=100)).timestamp()
        os.utime(stale, (stamp, stamp))
        captured: dict = {}
        answer = self._finalize(captured)
        self.assertEqual(answer, self.ANSWER)
        self.assertFalse(stale.exists())

    def test_finalize_blocks_secret_leak_without_echoing_value(self) -> None:
        """R2-5：密钥命中要在 finalize 层拦截、不回显密钥、不落库不归档。"""
        leaky = dict(self.ANSWER)
        secret = "sk-" + "a" * 32
        leaky["conclusion"] = "配置里出现 " + secret
        captured: dict = {}
        answer = self._finalize(captured, answer=leaky)
        self.assertIsNone(answer)
        self.assertIsNone(store.get_event(self.conn, "evt:1")["judged_at"])
        message = store.state_get(self.conn, "judge_error:evt:1")
        self.assertIn("疑似包含密钥", message)
        self.assertNotIn(secret, message)
        self.assertTrue(captured["workdir"].exists(), "失败现场要保留")
        self.assertEqual(self._bundles(), [])

    def test_finalize_records_metric_before_pruning_workspaces(self) -> None:
        """R2-3/R2-5：先记埋点再清理失败现场，避免刚结束的 judge_agent.log 统计丢失。"""
        calls: list[str] = []
        captured: dict = {}
        with mock.patch.object(judge, "_record_judge_metric",
                               side_effect=lambda *a, **k: calls.append("metric")), \
                mock.patch.object(judge_archive, "prune_failed_workspaces",
                                  side_effect=lambda *a, **k: calls.append("prune") or 0):
            answer = self._finalize(captured, validate_reasons=["答案不合格"])
        self.assertIsNone(answer)
        self.assertEqual(calls, ["metric", "prune"])

    def test_archive_failure_does_not_affect_answer(self) -> None:
        captured: dict = {}
        with mock.patch.object(judge_archive, "archive_workspace",
                               side_effect=RuntimeError("boom")):
            answer = self._finalize(captured)
        self.assertEqual(answer, self.ANSWER)
        self.assertTrue(captured["workdir"].exists(), "归档失败时原目录保留")


if __name__ == "__main__":
    unittest.main()
