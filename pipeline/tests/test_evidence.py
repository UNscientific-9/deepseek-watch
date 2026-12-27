"""按来源的版本化证据快照回归测试（D39 / 第一 P0 口径）。

锁定这些性质：
  - 轻量轮只写 pending/<轮次>/，不产生版本；
  - 全量候选：不完整 → 删除；与 latest 完全相同 → 删除；有任何不同 → 转正；
  - 一个版本 = 一次完整快照（文件集合 + 每个文件 sha256），绝不覆盖历史版本；
  - 淘汰只在来源内部：最近 N 版 + 来源额度，latest 永远保留；
  - 路径安全：越界 / 非法片段一律拒绝，非版本目录一律不碰。
"""

from __future__ import annotations

import json
import os
import shutil
import time
import unittest
from pathlib import Path
from unittest import mock

from pipeline import config, evidence, store
from pipeline.tests.support import cleanup, temp_dir

A_TXT = "docs.pages/pages/a.txt"


def _restore_root(old: Path) -> None:
    evidence.ROOT = old


class _EvidenceRootCase(unittest.TestCase):
    """把 evidence.ROOT 指到一次性临时目录；子类只差临时目录前缀与库连接。"""

    _tmp_prefix = "evidence-"

    def setUp(self) -> None:
        self._tmp = temp_dir(self._tmp_prefix)
        self.addCleanup(cleanup, self._tmp)
        self.root = self._tmp / "evidence"
        self._old_root = evidence.ROOT
        evidence.ROOT = self.root
        self.addCleanup(_restore_root, self._old_root)

    def _stage(self, cycle: str, payload: bytes = b"a", rel: str = A_TXT) -> dict:
        return evidence.stage_candidate("docs", cycle, [(rel, payload)])

    def _pending(self, cycle: str, payload: bytes = b"a", rel: str = A_TXT) -> dict:
        return evidence.stage_pending("docs", cycle, [(rel, payload)])

    def _finalize(self, cycle: str, complete: bool = True) -> dict:
        return evidence.finalize_source("docs", cycle, complete=complete)

    def _promote(self, cycle: str, payload: bytes = b"a") -> str:
        self._stage(cycle, payload)
        return str(self._finalize(cycle).get("version") or "")

    def _blobs(self) -> list[Path]:
        return [p for p in (self.root / "blobs").rglob("*") if p.is_file()]


class EvidenceSnapshotTests(_EvidenceRootCase):
    # ------------------------------------------------------------ 写入

    def test_stage_pending_writes_increment_only(self) -> None:
        result = self._pending("2026-12-03T23:00:05+08:00", b"hello",
                               "docs.pages/pages/abc.txt")
        target = (self.root / "docs" / "pending" / "2026-12-03T23-00-05"
                  / "files" / "docs.pages" / "pages" / "abc.txt")
        self.assertEqual(result["written"], 1)
        self.assertEqual(target.read_bytes(), b"hello")
        self.assertEqual(evidence.versions("docs"), [])

    def test_stage_candidate_does_not_create_version(self) -> None:
        self._stage("2026-12-03T23:00:05+08:00", b"hello", "docs.pages/pages/abc.txt")
        self.assertTrue((self.root / "docs" / "candidate-2026-12-03T23-00-05").is_dir())
        self.assertEqual(evidence.versions("docs"), [])
        self.assertEqual(evidence.latest_version("docs"), "")

    def test_same_round_two_tasks_share_pending_directory(self) -> None:
        evidence.stage_pending("harness", "2026-12-03T23:00:05+08:00",
                               [("harness.page/pages/a.txt", b"a")])
        evidence.stage_pending("harness", "2026-12-03T23:00:05+08:00",
                               [("harness.release/data.json", b"{}")])
        round_dir = self.root / "harness" / "pending" / "2026-12-03T23-00-05" / "files"
        self.assertTrue((round_dir / "harness.page" / "pages" / "a.txt").is_file())
        self.assertTrue((round_dir / "harness.release" / "data.json").is_file())

    # ------------------------------------------------------------ 候选判定

    def test_finalize_incomplete_deletes_candidate(self) -> None:
        self._stage("2026-12-03T23:00:05+08:00")
        result = self._finalize("2026-12-03T23:00:05+08:00", complete=False)
        self.assertEqual(result["status"], "incomplete")
        self.assertFalse((self.root / "docs" / "candidate-2026-12-03T23-00-05").exists())
        self.assertEqual(evidence.versions("docs"), [])

    def test_finalize_missing_candidate_is_reported_missing(self) -> None:
        self.assertEqual(self._finalize("2026-12-03T23:00:05+08:00")["status"], "missing")

    def test_finalize_promotes_first_complete_candidate(self) -> None:
        evidence.stage_candidate(
            "docs", "2026-12-03T23:00:05+08:00",
            [("docs.pages/pages/a.txt", b"hello"),
             ("docs.pages/pages/a.json", b"{\"url\": \"x\"}")])
        result = self._finalize("2026-12-03T23:00:05+08:00")
        self.assertEqual(result["status"], "promoted")
        self.assertEqual(result["version"], "2026-12-03T23-00-05")
        self.assertEqual(result["file_count"], 2)
        self.assertEqual(evidence.versions("docs"), ["2026-12-03T23-00-05"])
        self.assertEqual(evidence.latest_version("docs"), "2026-12-03T23-00-05")
        self.assertEqual(evidence.read_file("docs", A_TXT), b"hello")
        manifest = evidence.read_manifest("docs")
        self.assertEqual(manifest["source"], "docs")
        self.assertEqual(manifest["version"], "2026-12-03T23-00-05")
        self.assertTrue(manifest["complete"])
        files = manifest["files"]
        self.assertEqual(set(files), {"docs.pages/pages/a.txt", "docs.pages/pages/a.json"})
        self.assertEqual(files[A_TXT]["size"], 5)
        self.assertEqual(len(files[A_TXT]["sha256"]), 64)
        latest = json.loads((self.root / "docs" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["version"], "2026-12-03T23-00-05")
        self.assertEqual(latest["file_count"], 2)

    def test_finalize_identical_candidate_is_deleted(self) -> None:
        files = [(A_TXT, b"same")]
        self._stage("2026-12-03T23:00:05+08:00", b"same")
        self._finalize("2026-12-03T23:00:05+08:00")
        evidence.stage_candidate("docs", "2026-12-04T23:00:05+08:00", files)
        result = self._finalize("2026-12-04T23:00:05+08:00")
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(result["version"], "2026-12-03T23-00-05")
        self.assertEqual(evidence.versions("docs"), ["2026-12-03T23-00-05"])
        self.assertFalse((self.root / "docs" / "candidate-2026-12-04T23-00-05").exists())

    def test_identical_content_is_stored_once_across_versions(self) -> None:
        same = b"same-content" * 100
        self._stage("2026-12-03T23:00:05+08:00", same)
        self._finalize("2026-12-03T23:00:05+08:00")
        evidence.stage_candidate("docs", "2026-12-04T23:00:05+08:00",
                                 [(A_TXT, same), ("docs.pages/pages/b.txt", b"new")])
        self._finalize("2026-12-04T23:00:05+08:00")
        self.assertEqual(len(self._blobs()), 2, "相同内容只存一份 blob")
        self.assertEqual(evidence.read_file("docs", A_TXT, "2026-12-03T23-00-05"), same)
        self.assertEqual(evidence.read_file("docs", A_TXT, "2026-12-04T23-00-05"), same)

    def test_hardlink_failure_falls_back_to_copy(self) -> None:
        with mock.patch.object(evidence.os, "link", side_effect=OSError("no hardlink")):
            self._pending("2026-12-03T23:00:05+08:00", b"hello")
        path = (self.root / "docs" / "pending" / "2026-12-03T23-00-05"
                / "files" / "docs.pages" / "pages" / "a.txt")
        self.assertEqual(path.read_bytes(), b"hello")

    def test_denied_stage_rename_falls_back_to_file_publish(self) -> None:
        with mock.patch.object(evidence.os, "rename",
                               side_effect=PermissionError("temporarily busy")):
            self._pending("2026-12-03T23:00:05+08:00", b"hello")
        path = (self.root / "docs" / "pending" / "2026-12-03T23-00-05"
                / "files" / "docs.pages" / "pages" / "a.txt")
        self.assertEqual(path.read_bytes(), b"hello")

    def test_prune_all_removes_unreferenced_blobs(self) -> None:
        for day, payload in ((1, b"one"), (2, b"two")):
            self._promote(f"2026-12-0{day}T23:00:05+08:00", payload)
        self.assertEqual(len(self._blobs()), 2)
        results = evidence.prune_all(keep_versions=1)
        self.assertEqual(results["blobs"]["removed"], 1)
        self.assertEqual(len(self._blobs()), 1)
        self.assertEqual(evidence.read_file("docs", A_TXT), b"two")

    def test_finalize_changed_content_promotes_and_keeps_old_version(self) -> None:
        self._promote("2026-12-03T23:00:05+08:00", b"v1")
        self._stage("2026-12-04T23:00:05+08:00", b"v2")
        result = self._finalize("2026-12-04T23:00:05+08:00")
        self.assertEqual(result["status"], "promoted")
        self.assertEqual(evidence.versions("docs"),
                         ["2026-12-03T23-00-05", "2026-12-04T23-00-05"])
        self.assertEqual(evidence.read_file("docs", A_TXT), b"v2")
        self.assertEqual(evidence.read_file("docs", A_TXT, "2026-12-03T23-00-05"), b"v1")

    def test_finalize_added_or_removed_file_promotes(self) -> None:
        evidence.stage_candidate("docs", "2026-12-03T23:00:05+08:00",
                                 [(A_TXT, b"a"), ("docs.pages/pages/b.txt", b"b")])
        self._finalize("2026-12-03T23:00:05+08:00")
        evidence.stage_candidate("docs", "2026-12-04T23:00:05+08:00",
                                 [(A_TXT, b"a"), ("docs.pages/pages/c.txt", b"c")])
        result = self._finalize("2026-12-04T23:00:05+08:00")
        self.assertEqual(result["status"], "promoted")
        manifest = evidence.read_manifest("docs")
        self.assertEqual(set(manifest["files"]),
                         {A_TXT, "docs.pages/pages/c.txt"})

    def test_promote_clears_covered_pending_rounds(self) -> None:
        # 22:00 那份 pending 的文件内容在新版本里能找到 → 已被覆盖，可以删。
        self._pending("2026-12-03T22:00:00+08:00")
        self._pending("2026-12-04T00:00:00+08:00", b"new", "docs.pages/pages/new.txt")
        self._stage("2026-12-03T23:00:05+08:00")
        result = self._finalize("2026-12-03T23:00:05+08:00")
        self.assertEqual(result["pending_cleared"], 1)
        pending = self.root / "docs" / "pending"
        self.assertEqual([item.name for item in sorted(pending.iterdir())],
                         ["2026-12-04T00-00-00"])

    def test_pending_missing_from_new_version_is_kept(self) -> None:
        """轻量轮抓到的文件在两次轮次之间被站点删了：这份原件新版本里没有。

        以前只按目录名比较就删（注释写「已经被这次全量覆盖」，但没验证），
        等于把唯一一份证据丢掉，事件里却还写着「当时这个文件是这样」。
        """
        self._pending("2026-12-03T22:00:00+08:00", b"gone",
                      "docs.pages/pages/gone.txt")
        self._stage("2026-12-03T23:00:05+08:00")
        result = self._finalize("2026-12-03T23:00:05+08:00")
        self.assertEqual(result["pending_cleared"], 0)
        kept = (self.root / "docs" / "pending" / "2026-12-03T22-00-00"
                / "files" / "docs.pages" / "pages" / "gone.txt")
        self.assertEqual(kept.read_bytes(), b"gone")

    # ------------------------------------------------------------ 淘汰

    def test_prune_keeps_recent_versions_and_latest(self) -> None:
        for day in range(1, 6):
            self._promote(f"2026-12-0{day}T23:00:05+08:00", b"v" + bytes([day]))
        result = evidence.prune_source("docs", keep_versions=2, quota=0)
        self.assertEqual(result["kept"], 2)
        self.assertEqual(result["removed_versions"], 3)
        self.assertEqual(evidence.versions("docs"),
                         ["2026-12-04T23-00-05", "2026-12-05T23-00-05"])
        self.assertEqual(evidence.latest_version("docs"), "2026-12-05T23-00-05")

    def test_prune_quota_removes_oldest_but_keeps_latest(self) -> None:
        for day in range(1, 4):
            self._promote(f"2026-12-0{day}T23:00:05+08:00",
                          b"x" * 99 + bytes([48 + day]))
        result = evidence.prune_source("docs", keep_versions=30, quota=150)
        self.assertEqual(result["kept"], 1)
        self.assertEqual(evidence.versions("docs"), ["2026-12-03T23-00-05"])
        self.assertEqual(evidence.latest_version("docs"), "2026-12-03T23-00-05")

    def test_prune_never_deletes_the_only_version(self) -> None:
        self._promote("2026-12-01T23:00:05+08:00", b"x" * 1000)
        result = evidence.prune_source("docs", keep_versions=30, quota=1)
        self.assertEqual(result["kept"], 1)
        self.assertEqual(evidence.versions("docs"), ["2026-12-01T23-00-05"])

    def test_prune_removes_stale_candidate(self) -> None:
        self._stage("2026-12-01T23:00:05+08:00")
        candidate_path = evidence.candidate_dir("docs", "2026-12-01T23:00:05+08:00")
        old = 1_600_000_000.0
        os.utime(candidate_path, (old, old))
        result = evidence.prune_source("docs")
        self.assertEqual(result["removed_candidates"], ["candidate-2026-12-01T23-00-05"])
        self.assertFalse(candidate_path.exists())

    def test_prune_ignores_non_version_directories(self) -> None:
        legacy = self.root / "docs" / "docs.pages"
        legacy.mkdir(parents=True)
        (legacy / "old.bin").write_bytes(b"legacy")
        evidence.prune_source("docs", keep_versions=1, quota=1)
        self.assertTrue((legacy / "old.bin").is_file())

    def test_prune_all_covers_every_source_directory(self) -> None:
        self._promote("2026-12-01T23:00:05+08:00", b"a")
        evidence.stage_candidate("chat", "2026-12-01T23:00:05+08:00",
                                 [("chat.page/page.html", b"html")])
        evidence.finalize_source("chat", "2026-12-01T23:00:05+08:00", complete=True)
        results = evidence.prune_all(keep_versions=1)
        self.assertIn("docs", results)
        self.assertIn("chat", results)
        self.assertEqual(results["chat"]["kept"], 1)

    # ------------------------------------------------------------ 路径与安全

    def test_path_sanitizes_illegal_characters(self) -> None:
        self._pending("2026-12-03T23:00:05+08:00", b"x", "docs.pages/assets/js/a:b.js")
        files = list((self.root / "docs" / "pending").rglob("a_b.js-*"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), b"x")

    def test_path_rejects_traversal_and_absolute(self) -> None:
        for bad in ("../escape.txt", "/abs.txt", "C:/x.txt", "a/../../b.txt"):
            with self.assertRaises(ValueError):
                evidence.stage_pending("docs", "2026-12-03T23:00:05+08:00",
                                       [(bad, b"x")])

    def test_read_file_rejects_traversal(self) -> None:
        self._promote("2026-12-01T23:00:05+08:00", b"data")
        with self.assertRaises(ValueError):
            evidence.read_file("docs", "../latest.json")
        with self.assertRaises(FileNotFoundError):
            evidence.read_file("docs", "docs.pages/pages/missing.txt")

    def test_invalid_source_name_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            evidence.stage_pending("../docs", "2026-12-03T23:00:05+08:00",
                                   [("a.txt", b"x")])

    def test_source_quotas_cover_all_sources(self) -> None:
        self.assertEqual(set(config.EVIDENCE_SOURCE_QUOTAS),
                         set(config.SOURCE_ORDER))
        self.assertEqual(sum(config.EVIDENCE_SOURCE_QUOTAS.values()),
                         2 * 1024 * 1024 * 1024)


class BackupSnapshotTests(_EvidenceRootCase):
    """证据备份快照（2026-12-09 拍板：存服务器本机、保留 30 天）。

    锁定的性质：硬链接不复制数据、一天一份、过期自动删、原件被删后快照还能读。
    """

    _tmp_prefix = "evidence-backup-"
    CYCLE = "2026-12-09T23:00:05+08:00"

    def test_snapshot_uses_hardlinks_and_writes_manifest(self) -> None:
        self._promote(self.CYCLE, b"hello")
        result = evidence.snapshot()
        self.assertEqual(result["status"], "created")
        # 版本目录（files/ + manifest.json + latest.json）与 blobs 都要进快照：
        # 只备 files/ 而不备 blobs，淘汰后硬链接就断了，备份等于没备。
        self.assertGreaterEqual(result["files"], 3)
        backup = evidence.backup_root() / result["day"]
        manifest = json.loads((backup / "BACKUP.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["files"], result["files"])
        self.assertEqual(manifest["hardlinked"], result["files"])
        rel = Path("docs") / "2026-12-09T23-00-05" / "files" / "docs.pages" / "pages" / "a.txt"
        source_file = self.root / rel
        backup_file = backup / rel
        self.assertEqual(backup_file.read_bytes(), b"hello")
        # 硬链接：同一份数据，不额外占空间。
        self.assertEqual(source_file.stat().st_ino, backup_file.stat().st_ino)

    def test_second_snapshot_same_day_is_skipped(self) -> None:
        self._promote(self.CYCLE, b"hello")
        first = evidence.snapshot()
        second = evidence.snapshot()
        self.assertEqual(second["status"], "exists")
        self.assertEqual(second["day"], first["day"])

    def test_expired_snapshots_are_removed(self) -> None:
        self._promote(self.CYCLE, b"hello")
        base = evidence.backup_root()
        for day in ("2020-01-01", "2020-01-02"):
            (base / day).mkdir(parents=True)
        result = evidence.snapshot(keep_days=30)
        self.assertEqual(result["removed_days"], 2)
        self.assertFalse((base / "2020-01-01").exists())
        self.assertTrue((base / result["day"]).is_dir())

    def test_original_deleted_after_prune_is_still_readable(self) -> None:
        self._promote(self.CYCLE, b"hello")
        snapshot = evidence.snapshot()
        rel = Path("docs") / "2026-12-09T23-00-05" / "files" / "docs.pages" / "pages" / "a.txt"
        # 模拟「版本被淘汰 + 原件被误删」：硬链接让数据还在。
        shutil.rmtree(self.root / "docs", ignore_errors=True)
        self.assertFalse((self.root / rel).exists())
        self.assertEqual((evidence.backup_root() / snapshot["day"] / rel).read_bytes(),
                         b"hello")


class BundleTests(_EvidenceRootCase):
    """事件包（2026-12-10 口径）：判读工作目录原样 + 硬链接 + 双上限清理 + 指针解析。

    锁定的性质：
      - 包里是工作区原样（old/ new/ full.diff 答案 日志），不是抽取后的信号清单；
      - old/ new/ 和证据是同一份数据（同 inode），磁盘不涨；
      - 连不上（跨设备 / 文件系统不支持）时退回拷贝并留日志，不能静默变成占磁盘；
      - 证据淘汰删掉版本和 blob 之后，包里的原文还在（硬链接保住字节）。
    """

    _tmp_prefix = "bundle-"

    def _workdir(self, name: str = "judge-abc") -> Path:
        """造一个和真实判读工作区同形状的目录。"""
        workdir = self._tmp / name
        (workdir / "old").mkdir(parents=True)
        (workdir / "new").mkdir(parents=True)
        (workdir / "old" / "a.js").write_text("const a = 1;\n", encoding="utf-8")
        (workdir / "new" / "a.js").write_text("const a = 2;\n", encoding="utf-8")
        (workdir / "full.diff").write_text("--- old/a.js\n+++ new/a.js\n",
                                           encoding="utf-8")
        (workdir / "analysis.json").write_text('{"level": 2}', encoding="utf-8")
        (workdir / "judge_agent.log").write_text("模型思考过程", encoding="utf-8")
        return workdir

    def _save(self, name: str, size: int = 10) -> Path:
        """存一个包并删掉工作区（生产里存完就删，包独占这些字节）。"""
        workdir = self._tmp / ("work-" + name)
        workdir.mkdir(parents=True, exist_ok=True)
        (workdir / "full.diff").write_text("x" * size, encoding="utf-8")
        evidence.save_bundle(name, workdir)
        shutil.rmtree(workdir)
        return evidence.bundle_path(name)

    def test_save_bundle_keeps_workspace_as_is(self) -> None:
        workdir = self._workdir()
        info = evidence.save_bundle("docs:20261210", workdir)
        bundle = evidence.bundle_path("docs:20261210")
        self.assertTrue(bundle.is_dir(), "事件包是目录（原样），不是压缩包")
        self.assertEqual(info["path"], evidence.bundle_rel("docs:20261210"))
        for name in ("full.diff", "analysis.json", "judge_agent.log", "old/a.js", "new/a.js"):
            self.assertTrue((bundle / name).is_file(), name)
        self.assertEqual((bundle / "analysis.json").read_text(encoding="utf-8"),
                         '{"level": 2}')
        # 原样：与工作区同一份字节（同 inode），磁盘不涨
        self.assertEqual((bundle / "old" / "a.js").stat().st_ino,
                         (workdir / "old" / "a.js").stat().st_ino)
        self.assertEqual(info["hardlinked"], 5)
        self.assertEqual(info["copied"], 0)
        # 包里不能再出现「抽取后的信号清单」
        meta = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
        self.assertNotIn("signals", meta)

    def test_old_new_link_to_evidence_blob_when_bytes_match(self) -> None:
        """原文与证据 blob 同字节时直接连回 blob：那份数据淘汰也删不掉。"""
        staged = self._pending("2026-12-10T10:00:00+08:00", b"hello")
        source = (self.root / "docs" / "pending" / staged["round"] / "files"
                  / "docs.pages" / "pages" / "a.txt")
        workdir = self._tmp / "judge-blob"
        (workdir / "old").mkdir(parents=True)
        (workdir / "old" / "a.txt").write_bytes(b"hello")
        evidence.save_bundle("evt-blob", workdir)
        target = evidence.bundle_path("evt-blob") / "old" / "a.txt"
        self.assertEqual(target.stat().st_ino, source.stat().st_ino,
                         "内容与证据一致时必须连回证据那份（零增量）")

    def test_cross_device_falls_back_to_copy_with_log(self) -> None:
        workdir = self._workdir()
        with mock.patch.object(evidence.os, "link",
                               side_effect=OSError(18, "cross-device link")):
            with self.assertLogs("pipeline.evidence", level="WARNING") as logs:
                info = evidence.save_bundle("evt-x", workdir)
        self.assertEqual(info["hardlinked"], 0)
        self.assertEqual(info["copied"], 5)
        self.assertEqual((evidence.bundle_path("evt-x") / "new" / "a.js")
                         .read_text(encoding="utf-8"), "const a = 2;\n")
        self.assertTrue(any("退回复制" in line for line in logs.output),
                        "退回拷贝必须留日志，否则包悄悄开始占磁盘")

    def test_bundle_info_reports_missing_and_existing(self) -> None:
        missing = evidence.bundle_info("nope")
        self.assertFalse(missing["exists"])
        self.assertEqual(missing["files"], 0)
        self._save("evt-info", 100)
        info = evidence.bundle_info("evt-info")
        self.assertTrue(info["exists"])
        self.assertEqual(info["files"], 2)  # full.diff + bundle.json
        # 链接数读建包时记下的统计：工作区删掉后 nlink 已回落到 1，现场数不出来
        self.assertEqual(info["hardlinked"], 1)
        self.assertEqual(info["copied"], 0)

    def test_bundle_survives_evidence_prune(self) -> None:
        """证据淘汰（删版本目录 + 清无引用 blob）之后，事件包里的原文还在。"""
        staged = self._pending("2026-12-10T10:00:00+08:00", b"hello")
        workdir = self._tmp / "judge-survive"
        (workdir / "old").mkdir(parents=True)
        (workdir / "old" / "a.txt").write_bytes(b"hello")
        evidence.save_bundle("evt-survive", workdir)
        target = evidence.bundle_path("evt-survive") / "old" / "a.txt"
        shutil.rmtree(workdir)
        # 证据侧整棵来源目录删掉（等于版本被淘汰），再清没人引用的 blob
        shutil.rmtree(self.root / "docs", ignore_errors=True)
        evidence.prune_blobs()
        self.assertFalse((self.root / "blobs").exists()
                         and any((self.root / "blobs").rglob("*")),
                         "blob 仓库应该已经被清空")
        self.assertEqual(target.read_bytes(), b"hello",
                         "硬链接保住了字节：淘汰删不掉事件包里的原文")
        self.assertTrue(staged["round"])

    def test_prune_bundles_by_total_bytes_removes_oldest_first(self) -> None:
        for index in range(4):
            path = self._save("evt-" + str(index), 1000)
            # 用 mtime 固定「谁更旧」：0 最旧、3 最新
            os.utime(path, (1000 + index, 1000 + index))
        sizes = [evidence.bundle_info("evt-" + str(i))["bytes"] for i in range(4)]
        result = evidence.prune_bundles(max_bytes=sum(sizes) - sizes[0],
                                        max_age_days=0)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(evidence.bundle_path("evt-0").exists())
        self.assertTrue(evidence.bundle_path("evt-3").exists())

    def test_prune_bundles_by_age(self) -> None:
        self._save("old")
        self._save("new")
        old_path = evidence.bundle_path("old")
        os.utime(old_path, (0, 0))  # 1970：远超保留天数
        result = evidence.prune_bundles(max_bytes=10 ** 9, max_age_days=180)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(old_path.exists())
        self.assertTrue(evidence.bundle_path("new").exists())

    def test_resolve_ref_finds_version_pending_and_blob(self) -> None:
        rel = "docs.pages/pages/a.txt"
        staged = self._pending("2026-12-09T10:00:00+08:00", b"hello", rel)
        ref = {"source": "docs", "round": staged["round"], "stage": "pending",
               "files": [{"path": rel,
                          "sha256": evidence._sha256_file(
                              self.root / "docs" / "pending" / staged["round"]
                              / "files" / rel)}]}
        found = evidence.resolve_ref(ref)
        self.assertTrue(found[0]["found"])
        # 原件删掉后仍能回落到内容寻址的 blob
        (self.root / "docs" / "pending" / staged["round"] / "files" / rel).unlink()
        self.assertTrue(evidence.resolve_ref(ref)[0]["found"])
        # 内容也从 blob 里没了：如实返回找不到
        for path in (self.root / "blobs").rglob("*"):
            if path.is_file():
                path.unlink()
        self.assertEqual(evidence.resolve_ref(ref)[0]["found"], "")

    def test_resolve_ref_tolerates_dirty_input(self) -> None:
        self.assertEqual(evidence.resolve_ref(None), [])
        self.assertEqual(evidence.resolve_ref({"files": ["x"]}), [])
        self.assertEqual(evidence.resolve_ref({"files": [{"path": "../a"}]})[0]["found"], "")


class PendingReferenceTests(_EvidenceRootCase):
    """P0（2026-12-11 审查）：转正清 pending 不能删掉未判读事件还在读的轮次。

    以前只比「内容是否已被新版本覆盖」就整目录删掉：轻量轮写 pending/<轮次>，
    当晚全量轮把同样内容转正，pending 目录被清，事件的 evidence_refs 指向空，
    判读每轮记「材料不可用」，5 次后死信——变化永远不上站且没有告警。
    """

    _tmp_prefix = "evidence-ref-"

    def setUp(self) -> None:
        super().setUp()
        self.conn = store.open_db(self._tmp / "t.sqlite3")
        self.addCleanup(self.conn.close)

    def _event(self, event_id: str, refs: dict) -> dict:
        return {"id": event_id, "source": "docs", "kind": "page", "level": 2,
                "title": "标题", "summary": "摘要", "changes_json": "[]",
                "structured_json": "{}", "signal_count": 1,
                "evidence_json": json.dumps(refs, ensure_ascii=False)}

    def test_referenced_rounds_reads_round_and_rounds(self) -> None:
        store.upsert_event(self.conn, self._event(
            "e1", {"round": "2026-12-03T22-00-00"}))
        store.upsert_event(self.conn, self._event(
            "e2", {"round": "2026-12-03T21-00-00",
                   "rounds": ["2026-12-03T20-00-00"]}))
        self.assertEqual(evidence.referenced_rounds(self.conn),
                         {"2026-12-03T22-00-00", "2026-12-03T21-00-00",
                          "2026-12-03T20-00-00"})

    def test_judged_event_round_is_not_protected(self) -> None:
        """已经判读完的事件不再需要材料，对应的 pending 可以正常清。"""
        store.upsert_event(self.conn, self._event(
            "e1", {"round": "2026-12-03T22-00-00"}))
        store.set_analysis(self.conn, "e1", {"tldr": "已判读"}, 2)
        self.assertEqual(evidence.referenced_rounds(self.conn), set())

    def test_promote_keeps_pending_still_referenced(self) -> None:
        self._pending("2026-12-03T22:00:00+08:00")
        store.upsert_event(self.conn, self._event(
            "e1", {"source": "docs", "round": "2026-12-03T22-00-00",
                   "base_version": "2026-12-03T21-00-00", "stage": "pending"}))
        self._stage("2026-12-03T23:00:05+08:00")
        results = evidence.finalize_sources(
            "2026-12-03T23:00:05+08:00", {"docs": True}, conn=self.conn)
        self.assertEqual(results["docs"]["status"], "promoted")
        self.assertEqual(results["docs"]["pending_cleared"], 0)
        kept = (self.root / "docs" / "pending" / "2026-12-03T22-00-00"
                / "files" / "docs.pages" / "pages" / "a.txt")
        self.assertEqual(kept.read_bytes(), b"a")

    def test_promote_still_clears_unreferenced_pending(self) -> None:
        """对照组：没人读的 pending 照旧清掉，别把清理修成永久不删。"""
        self._pending("2026-12-03T22:00:00+08:00")
        self._stage("2026-12-03T23:00:05+08:00")
        results = evidence.finalize_sources(
            "2026-12-03T23:00:05+08:00", {"docs": True}, conn=self.conn)
        self.assertEqual(results["docs"]["pending_cleared"], 1)
        self.assertFalse((self.root / "docs" / "pending"
                          / "2026-12-03T22-00-00").exists())

    def test_candidate_referenced_by_unjudged_event_is_not_pruned(self) -> None:
        """候选目录 24 小时清理同样要看引用：不完整轮的事件正指着它取材料。"""
        self._stage("2026-12-03T23:00:05+08:00")
        stale = self.root / "docs" / "candidate-2026-12-03T23-00-05"
        aged = time.time() - 2 * 24 * 3600
        os.utime(stale, (aged, aged))
        store.upsert_event(self.conn, self._event(
            "e1", {"source": "docs", "round": "2026-12-03T23-00-05",
                   "stage": "candidate"}))
        results = evidence.prune_all(
            keep_versions=30,
            keep_rounds=evidence.referenced_rounds(self.conn))
        self.assertEqual(results["docs"]["removed_candidates"], [])
        self.assertTrue(stale.is_dir())
        # 判读完成之后同一份候选照常清掉：保护只跟着未判读事件走。
        store.set_analysis(self.conn, "e1", {"tldr": "已判读"}, 2)
        results = evidence.prune_all(
            keep_versions=30,
            keep_rounds=evidence.referenced_rounds(self.conn))
        self.assertEqual(results["docs"]["removed_candidates"],
                         ["candidate-2026-12-03T23-00-05"])
        self.assertFalse(stale.exists())

    def test_prune_keeps_base_version_still_referenced(self) -> None:
        """版本淘汰同样要看引用：base_version 是判读的「旧文件」那一侧。"""
        for day in (1, 2, 3):
            self._promote(f"2026-12-0{day}T23:00:05+08:00", ("v%d" % day).encode())
        store.upsert_event(self.conn, self._event(
            "e1", {"source": "docs", "round": "2026-12-03T23-00-05",
                   "base_version": "2026-12-01T23-00-05", "stage": "pending"}))
        rounds, versions = evidence.referenced_names(self.conn)
        self.assertIn("2026-12-01T23-00-05", versions)
        evidence.prune_all(keep_versions=1, keep_rounds=rounds,
                           protected_versions=versions)
        self.assertTrue((self.root / "docs" / "2026-12-01T23-00-05").is_dir(),
                        "还有事件要读的旧版本不能被淘汰")
        self.assertFalse((self.root / "docs" / "2026-12-02T23-00-05").exists())
        # 判读完成后保护解除，同一个版本照常被淘汰。
        store.set_analysis(self.conn, "e1", {"tldr": "已判读"}, 2)
        rounds, versions = evidence.referenced_names(self.conn)
        self.assertEqual(versions, set())
        evidence.prune_all(keep_versions=1, keep_rounds=rounds,
                           protected_versions=versions)
        self.assertFalse((self.root / "docs" / "2026-12-01T23-00-05").exists())

    def test_dead_letter_is_not_protected(self) -> None:
        """判读死信不会再读材料，不能让它把证据永远钉住。"""
        store.upsert_event(self.conn, self._event(
            "e1", {"round": "2026-12-03T22-00-00",
                   "base_version": "2026-12-03T21-00-00"}))
        store.state_set(self.conn, config.JUDGE_ATTEMPTS_PREFIX + "e1",
                        str(config.JUDGE_MAX_ATTEMPTS))
        self.assertEqual(evidence.referenced_names(self.conn), (set(), set()))


if __name__ == "__main__":
    unittest.main()
