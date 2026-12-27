"""backup_weekly 的离线测试：不联网、不碰真实备份目录。"""

from __future__ import annotations

import io
import sqlite3
import subprocess
import sys
import tarfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tools import backup_weekly as backup
from tools.tests.support import cleanup, temp_dir


def sqlite_db_bytes() -> bytes:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO events (title) VALUES ('kept')")
        conn.commit()
        return conn.serialize()
    finally:
        conn.close()


class NamingTests(unittest.TestCase):
    def test_stamp_is_sortable(self) -> None:
        self.assertEqual(backup.stamp(datetime(2026, 12, 4, 14, 5)), "20261204-1405")

    def test_read_database_name_from_wrangler(self) -> None:
        root = temp_dir("backup-wrangler-")
        self.addCleanup(cleanup, root)
        toml = root / "wrangler.toml"
        toml.write_text(
            'name = "deepseek-watch"\n'
            '[[d1_databases]]\n'
            'binding = "DB"\n'
            'database_name = "deepseek-watch-db"\n'
            'database_id = "x"\n',
            encoding="utf-8")
        self.assertEqual(backup.read_database_name(toml), "deepseek-watch-db")

    def test_missing_database_name_raises(self) -> None:
        root = temp_dir("backup-wrangler-")
        self.addCleanup(cleanup, root)
        toml = root / "wrangler.toml"
        toml.write_text('name = "x"\n', encoding="utf-8")
        with self.assertRaises(SystemExit):
            backup.read_database_name(toml)


class PruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("backup-prune-")
        self.addCleanup(cleanup, self.root)

    def _make(self, names: list[str]) -> None:
        for name in names:
            (self.root / name).write_text("x", encoding="utf-8")

    def test_prune_keeps_latest_by_name(self) -> None:
        names = ["server-2026120%d-0000.tar.gz" % i for i in range(1, 6)]
        self._make(names)
        doomed = backup.prune(self.root, 2)
        self.assertEqual([p.name for p in doomed], names[:3])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), names[3:])

    def test_prune_does_nothing_when_within_limit(self) -> None:
        self._make(["a.sql", "b.sql"])
        self.assertEqual(backup.prune(self.root, 5), [])
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_prune_dry_run_keeps_everything(self) -> None:
        names = ["d1-2026120%d-0000.sql" % i for i in range(1, 5)]
        self._make(names)
        doomed = backup.prune(self.root, 1, dry_run=True)
        self.assertEqual(len(doomed), 3)
        self.assertEqual(len(list(self.root.iterdir())), 4)

    def test_prune_rejects_non_positive_keep(self) -> None:
        with self.assertRaises(ValueError):
            backup.prune(self.root, 0)

    def test_prune_only_touches_matching_prefix(self) -> None:
        self._make(["server-20261201-0000.tar.gz", "server-20261202-0000.tar.gz",
                    "notes.txt"])
        doomed = backup.prune(self.root, 1, prefix="server-")
        self.assertEqual([p.name for p in doomed], ["server-20261201-0000.tar.gz"])
        self.assertTrue((self.root / "notes.txt").exists())
        self.assertTrue((self.root / "server-20261202-0000.tar.gz").exists())


class ProbeServerDirsTests(unittest.TestCase):
    def test_ssh_launch_error_becomes_runtime_error(self) -> None:
        """本机 ssh 起不来：转成 RuntimeError，由 main 记失败并跳过轮转。"""
        with mock.patch.object(backup, "_run", side_effect=FileNotFoundError("ssh")):
            with self.assertRaises(RuntimeError) as caught:
                backup._ssh("true")
        self.assertIn("ssh 启动失败", str(caught.exception))

    def test_script_always_exits_zero_when_last_dir_is_missing(self) -> None:
        """末项目录不存在时 for 循环不能把整次探测判成 ssh 失败。"""
        result = mock.Mock(returncode=0,
                           stdout=b"/var/lib/deepseek-pipeline\n",
                           stderr=b"")
        with mock.patch.object(backup, "_ssh", return_value=result) as ssh:
            dirs = backup.probe_server_dirs(
                ("/var/lib/deepseek-pipeline",
                 "/var/lib/deepseek-pipeline-shadow"))
        self.assertEqual(dirs, ["/var/lib/deepseek-pipeline"])
        script = ssh.call_args[0][0]
        self.assertTrue(script.rstrip().endswith("; true"), script)

    def test_probe_passes_short_timeout(self) -> None:
        result = mock.Mock(returncode=0,
                           stdout=b"/var/lib/deepseek-pipeline\n",
                           stderr=b"")
        with mock.patch.object(backup, "_ssh", return_value=result) as ssh:
            backup.probe_server_dirs(("/var/lib/deepseek-pipeline",))
        self.assertEqual(
            ssh.call_args.kwargs["timeout"], backup.SSH_PROBE_TIMEOUT_SECONDS)


class SshTimeoutTests(unittest.TestCase):
    def test_ssh_uses_server_alive_and_total_timeout(self) -> None:
        completed = subprocess.CompletedProcess(["ssh"], 0, b"", b"")
        with mock.patch.object(backup.subprocess, "run", return_value=completed) as run:
            self.assertIs(backup._ssh("true"), completed)
        cmd = run.call_args[0][0]
        self.assertIn("ServerAliveInterval=30", cmd)
        self.assertIn("ServerAliveCountMax=6", cmd)
        self.assertEqual(
            run.call_args.kwargs["timeout"], backup.SSH_TIMEOUT_SECONDS)

    def test_ssh_timeout_becomes_runtime_error(self) -> None:
        with mock.patch.object(
                backup.subprocess, "run",
                side_effect=subprocess.TimeoutExpired(
                    ["ssh"], backup.SSH_TIMEOUT_SECONDS)):
            with self.assertRaises(RuntimeError) as caught:
                backup._ssh("true")
        self.assertIn("超时", str(caught.exception))


class SqliteSnapshotScriptTests(unittest.TestCase):
    def test_missing_source_is_not_created_or_backed_up(self) -> None:
        root = temp_dir("backup-missing-")
        self.addCleanup(cleanup, root)
        source, target = root / "missing.sqlite3", root / "backup.sqlite3"
        result = subprocess.run(
            [sys.executable, "-c", backup._SQLITE_SNAPSHOT_PY, str(source), str(target)],
            capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(source.exists())
        self.assertFalse(target.exists())

    def test_script_executes_and_copies_live_wal_database(self) -> None:
        root = temp_dir("backup-snapshot-")
        self.addCleanup(cleanup, root)
        source = root / "live.sqlite3"
        target = root / "snapshot.sqlite3"
        conn = sqlite3.connect(source)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO events (title) VALUES ('in-wal')")
        conn.commit()
        result = subprocess.run(
            [sys.executable, "-c", backup._SQLITE_SNAPSHOT_PY,
             str(source), str(target)],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot = sqlite3.connect(target)
        try:
            self.assertEqual(
                snapshot.execute("PRAGMA quick_check").fetchall(), [("ok",)])
            self.assertEqual(
                snapshot.execute("SELECT title FROM events").fetchall(),
                [("in-wal",)])
        finally:
            snapshot.close()

    def test_script_fails_on_invalid_source_database(self) -> None:
        root = temp_dir("backup-snapshot-bad-")
        self.addCleanup(cleanup, root)
        source = root / "broken.sqlite3"
        target = root / "snapshot.sqlite3"
        source.write_bytes(b"not a sqlite database")
        result = subprocess.run(
            [sys.executable, "-c", backup._SQLITE_SNAPSHOT_PY,
             str(source), str(target)],
            capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)


class VerifyArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir("backup-verify-")
        self.addCleanup(cleanup, self.root)

    def _write_tar(self, target: Path, names: list[str],
                   *, sqlite_data: bytes | None = None) -> None:
        database = sqlite_db_bytes() if sqlite_data is None else sqlite_data
        with tarfile.open(target, "w:gz") as archive:
            for name in names:
                data = database if name.endswith("/deepseek-pipeline/pipeline.sqlite3") else b"{}"
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))

    def test_accepts_webwatch_state(self) -> None:
        target = self.root / "good.tar.gz"
        self._write_tar(target, [
            "/var/lib/private/deepseek-webwatch/state.json",
            "/var/lib/deepseek-pipeline/pipeline.sqlite3",
        ])
        self.assertTrue(backup.verify_archive(target))

    def test_rejects_archive_with_webwatch_dir_but_no_state(self) -> None:
        """目录内容进包了、state.json 却不在：这才是真异常（符号链接没跟随）。"""
        target = self.root / "missing.tar.gz"
        self._write_tar(target, [
            "/var/lib/private/deepseek-webwatch/other.json",
            "/var/lib/deepseek-pipeline/pipeline.sqlite3",
        ])
        self.assertFalse(backup.verify_archive(target))

    def test_rejects_archive_without_pipeline_sqlite(self) -> None:
        """没有主数据 SQLite 的包不算备份成功：它才是重建 D1 的唯一来源。"""
        target = self.root / "no-pipeline.tar.gz"
        self._write_tar(target, ["/var/lib/private/deepseek-webwatch/state.json"])
        self.assertFalse(backup.verify_archive(target))

    def test_accepts_archive_after_webwatch_retired(self) -> None:
        """旧链路退役后包里没有 webwatch：不能因此把每周备份判成失败。"""
        target = self.root / "retired.tar.gz"
        self._write_tar(target, [
            "/var/lib/deepseek-watch-push/push-state.json",
            "/var/lib/deepseek-pipeline/pipeline.sqlite3",
        ])
        self.assertTrue(backup.verify_archive(target))

    def test_rejects_truncated_archive(self) -> None:
        target = self.root / "truncated.tar.gz"
        self._write_tar(target, ["/var/lib/private/deepseek-webwatch/state.json"])
        data = target.read_bytes()
        target.write_bytes(data[: len(data) // 2])
        self.assertFalse(backup.verify_archive(target))

    def test_rejects_truncated_gzip_footer_after_valid_database(self) -> None:
        target = self.root / "footer.tar.gz"
        self._write_tar(target, ["var/lib/deepseek-pipeline/pipeline.sqlite3"])
        target.write_bytes(target.read_bytes()[:-8])
        self.assertFalse(backup.verify_archive(target))

    def test_rejects_empty_snapshot_and_duplicate_database(self) -> None:
        target = self.root / "invalid.tar.gz"
        name = "var/lib/deepseek-pipeline/pipeline.sqlite3"
        self._write_tar(target, [name], sqlite_data=b"")
        self.assertFalse(backup.verify_archive(target))
        self._write_tar(target, ["/" + name, name])
        self.assertFalse(backup.verify_archive(target))

    def test_webwatch_state_backup_suffix_does_not_count(self) -> None:
        target = self.root / "old-state.tar.gz"
        self._write_tar(target, ["var/lib/private/deepseek-webwatch/state.json.bak",
                                 "var/lib/deepseek-pipeline/pipeline.sqlite3"])
        self.assertFalse(backup.verify_archive(target))

    def test_rejects_non_sqlite_pipeline_snapshot(self) -> None:
        """同名成员只是占位字节：不能当作 SQLite 主数据备份通过。"""
        target = self.root / "fake-sqlite.tar.gz"
        self._write_tar(target, ["/var/lib/deepseek-pipeline/pipeline.sqlite3"],
                        sqlite_data=b"{}")
        self.assertFalse(backup.verify_archive(target))

    def test_rejects_corrupt_sqlite_snapshot(self) -> None:
        """快照页损坏 / 被截断时 quick_check 必须拦住。"""
        target = self.root / "corrupt-sqlite.tar.gz"
        data = sqlite_db_bytes()
        self._write_tar(target, ["/var/lib/deepseek-pipeline/pipeline.sqlite3"],
                        sqlite_data=data[: len(data) // 2])
        self.assertFalse(backup.verify_archive(target))


class ExportTests(unittest.TestCase):
    def test_missing_token_skips_d1(self) -> None:
        root = temp_dir("backup-token-")
        self.addCleanup(cleanup, root)
        with mock.patch.object(backup, "SECRETS_FILE", root / "nope.txt"):
            self.assertFalse(backup.export_d1(root / "out.sql", dry_run=False))
        self.assertFalse((root / "out.sql").exists())

    def test_dry_run_does_not_write_file(self) -> None:
        root = temp_dir("backup-dry-")
        self.addCleanup(cleanup, root)
        token = root / "token.txt"
        token.write_text("fake-token", encoding="utf-8")
        with mock.patch.object(backup, "SECRETS_FILE", token), \
             mock.patch.object(backup, "read_database_name", return_value="db"):
            self.assertTrue(backup.export_d1(root / "out.sql", dry_run=True))
        self.assertFalse((root / "out.sql").exists())


class ExportAtomicityTests(unittest.TestCase):
    """D1 导出必须先写 .part 再改名：失败 / 超时不能碰旧备份。"""

    def setUp(self) -> None:
        self.root = temp_dir("backup-export-")
        self.addCleanup(cleanup, self.root)
        self.token = self.root / "token.txt"
        self.token.write_text("fake-token", encoding="utf-8")
        self.target = self.root / "out.sql"

    def _patch(self):
        return (
            mock.patch.object(backup, "SECRETS_FILE", self.token),
            mock.patch.object(backup, "read_database_name", return_value="db"),
            mock.patch.object(backup, "wrangler_prefix", return_value=["node"]),
        )

    def test_failure_keeps_existing_backup(self) -> None:
        self.target.write_text("old-backup", encoding="utf-8")
        p1, p2, p3 = self._patch()
        with p1, p2, p3, mock.patch.object(
                backup.subprocess, "run", return_value=mock.Mock(
                    returncode=1, stderr=b"boom")):
            self.assertFalse(backup.export_d1(self.target, dry_run=False))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "old-backup")
        self.assertFalse((self.root / "out.sql.part").exists())

    def test_timeout_keeps_existing_backup(self) -> None:
        import subprocess as real_subprocess
        self.target.write_text("old-backup", encoding="utf-8")
        p1, p2, p3 = self._patch()
        with p1, p2, p3, mock.patch.object(
                backup.subprocess, "run",
                side_effect=real_subprocess.TimeoutExpired("wrangler", 600)):
            self.assertFalse(backup.export_d1(self.target, dry_run=False))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "old-backup")

    def test_stale_part_never_renamed_as_fresh_export(self) -> None:
        """上次中断留下的 .part 不能被当成这次导出的结果。"""
        self.target.write_text("old-backup", encoding="utf-8")
        stale = self.root / "out.sql.part"
        stale.write_text("stale-half-export", encoding="utf-8")
        p1, p2, p3 = self._patch()
        with p1, p2, p3, mock.patch.object(
                backup.subprocess, "run",
                return_value=mock.Mock(returncode=0, stderr=b"")):
            self.assertFalse(backup.export_d1(self.target, dry_run=False))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "old-backup")
        self.assertFalse(stale.exists())

    def test_success_writes_part_then_renames(self) -> None:
        p1, p2, p3 = self._patch()

        def fake_run(cmd, **kwargs):
            out = Path(cmd[cmd.index("--output") + 1])
            out.write_text("fresh-export", encoding="utf-8")
            return mock.Mock(returncode=0, stderr=b"")

        with p1, p2, p3, mock.patch.object(backup.subprocess, "run",
                                           side_effect=fake_run):
            self.assertTrue(backup.export_d1(self.target, dry_run=False))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "fresh-export")
        self.assertFalse((self.root / "out.sql.part").exists())


class ServerArchiveTests(unittest.TestCase):
    def test_dry_run_plans_without_writing(self) -> None:
        root = temp_dir("backup-server-")
        self.addCleanup(cleanup, root)
        target = root / "server" / "server-20261204-1400.tar.gz"
        with mock.patch.object(backup, "probe_server_dirs",
                               return_value=["/var/lib/deepseek-webwatch"]):
            self.assertTrue(backup.archive_server(target, dry_run=True))
        self.assertFalse(target.exists())

    def test_no_dirs_on_server_is_skipped(self) -> None:
        root = temp_dir("backup-server-")
        self.addCleanup(cleanup, root)
        with mock.patch.object(backup, "probe_server_dirs", return_value=[]):
            self.assertFalse(
                backup.archive_server(root / "x.tar.gz", dry_run=False))

    def test_missing_required_pipeline_dir_fails(self) -> None:
        """主数据目录不可见时不能「备份成功」：否则轮转会把上一份完整备份删掉。"""
        root = temp_dir("backup-server-")
        self.addCleanup(cleanup, root)
        with mock.patch.object(backup, "probe_server_dirs",
                               return_value=["/var/lib/private/deepseek-webwatch"]):
            self.assertFalse(
                backup.archive_server(root / "x.tar.gz", dry_run=False))

    def test_writes_part_then_renames_after_verification(self) -> None:
        root = temp_dir("backup-server-")
        self.addCleanup(cleanup, root)
        target = root / "server-20261204-1400.tar.gz"
        database = sqlite_db_bytes()

        def fake_ssh(script: str, *, stdout=None):
            with tarfile.open(fileobj=stdout, mode="w:gz") as archive:
                for name in ("/var/lib/deepseek-pipeline/pipeline.sqlite3",
                             "/var/lib/private/deepseek-webwatch/state.json"):
                    data = database if name.endswith("/pipeline.sqlite3") else b"{}"
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            return mock.Mock(returncode=0, stderr=b"")

        with mock.patch.object(backup, "probe_server_dirs",
                               return_value=["/var/lib/deepseek-pipeline",
                                             "/var/lib/private/deepseek-webwatch"]), \
             mock.patch.object(backup, "_ssh", side_effect=fake_ssh):
            self.assertTrue(backup.archive_server(target, dry_run=False))
        self.assertTrue(target.exists())
        self.assertFalse((root / "server-20261204-1400.tar.gz.part").exists())

    def _valid_archive_ssh(self, database: bytes, returncode: int = 0, stderr: bytes = b""):
        def fake_ssh(script: str, *, stdout=None):
            with tarfile.open(fileobj=stdout, mode="w:gz") as archive:
                for name, data in (
                    ("/var/lib/deepseek-pipeline/pipeline.sqlite3", database),
                    ("/var/lib/private/deepseek-webwatch/state.json", b"{}"),
                ):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            return mock.Mock(returncode=returncode, stderr=stderr)
        return fake_ssh

    def test_rejects_tar_fatal_exit_code(self) -> None:
        """tar 退出码 2 是致命错误：即使部分内容落盘也不能当成功。"""
        root = temp_dir("backup-server-")
        self.addCleanup(cleanup, root)
        target = root / "server-20261204-1400.tar.gz"
        fake = self._valid_archive_ssh(sqlite_db_bytes(), returncode=2, stderr=b"fatal")
        with mock.patch.object(backup, "probe_server_dirs",
                               return_value=["/var/lib/deepseek-pipeline"]), \
             mock.patch.object(backup, "_ssh", side_effect=fake):
            self.assertFalse(backup.archive_server(target, dry_run=False))
        self.assertFalse(target.exists())
        self.assertFalse(target.with_name(target.name + ".part").exists())

    def test_rejects_snapshot_failure_exit_code(self) -> None:
        """服务器快照失败固定返回 42：不能把空包或旧库包当成功。"""
        root = temp_dir("backup-server-")
        self.addCleanup(cleanup, root)
        target = root / "server-20261204-1400.tar.gz"
        with mock.patch.object(backup, "probe_server_dirs",
                               return_value=["/var/lib/deepseek-pipeline"]), \
             mock.patch.object(backup, "_ssh",
                               return_value=mock.Mock(returncode=42, stderr=b"snapshot failed")):
            self.assertFalse(backup.archive_server(target, dry_run=False))
        self.assertFalse(target.exists())

    def test_accepts_tar_warning_exit_code_one(self) -> None:
        """证据目录在写导致 tar 返回 1（警告）：完整归档通过校验后仍算成功。"""
        root = temp_dir("backup-server-")
        self.addCleanup(cleanup, root)
        target = root / "server-20261204-1400.tar.gz"
        fake = self._valid_archive_ssh(sqlite_db_bytes(), returncode=1,
                                       stderr=b"file changed as we read it")
        with mock.patch.object(backup, "probe_server_dirs",
                               return_value=["/var/lib/deepseek-pipeline"]), \
             mock.patch.object(backup, "_ssh", side_effect=fake):
            self.assertTrue(backup.archive_server(target, dry_run=False))
        self.assertTrue(target.exists())

    def test_archive_script_snapshots_sqlite_and_excludes_live_db(self) -> None:
        script = backup._archive_script(["/var/lib/deepseek-pipeline"])
        self.assertIn("sqlite3.connect", script)
        self.assertIn(".backup(", script)
        self.assertIn("PRAGMA quick_check", script)
        self.assertIn("mktemp -d", script)
        self.assertIn("--exclude=/var/lib/deepseek-pipeline/pipeline.sqlite3 ", script)
        self.assertIn(' -C "$stage" var/lib/deepseek-pipeline/pipeline.sqlite3', script)
        self.assertNotIn("wal_checkpoint", script)

    def test_archive_script_does_not_ignore_failed_reads(self) -> None:
        """缺失 / 不可读文件必须让 tar 返回 2，不能静默漏证据后还当成功。"""
        script = backup._archive_script(["/var/lib/deepseek-pipeline"])
        self.assertNotIn("--ignore-failed-read", script)
        self.assertIn("--warning=no-file-changed", script)

    def test_ssh_timeout_during_archive_keeps_old_backup(self) -> None:
        root = temp_dir("backup-server-timeout-")
        self.addCleanup(cleanup, root)
        target = root / "server-20261204-1400.tar.gz"
        target.write_bytes(b"old-backup")
        with mock.patch.object(backup, "probe_server_dirs",
                               return_value=["/var/lib/deepseek-pipeline"]), \
             mock.patch.object(backup, "_ssh",
                               side_effect=RuntimeError("ssh 操作超时")):
            with self.assertRaises(RuntimeError):
                backup.archive_server(target, dry_run=False)
        self.assertEqual(target.read_bytes(), b"old-backup")
        self.assertFalse(target.with_name(target.name + ".part").exists())


class MainPruneGuardTests(unittest.TestCase):
    def test_failure_does_not_prune_old_backups(self) -> None:
        """任何一项备份失败都不轮转：否则主数据没备成还会删掉上一份完整备份。"""
        root = temp_dir("backup-main-")
        self.addCleanup(cleanup, root)
        with mock.patch.object(backup, "export_d1", return_value=False), \
             mock.patch.object(backup, "archive_server", return_value=False), \
             mock.patch.object(backup, "prune") as prune:
            code = backup.main(["--output-dir", str(root)])
        self.assertEqual(code, 1)
        prune.assert_not_called()

    def test_timeout_during_server_backup_does_not_prune_old_backups(self) -> None:
        root = temp_dir("backup-main-timeout-")
        self.addCleanup(cleanup, root)
        old = root / "server" / "server-20261201-0000.tar.gz"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old")
        with mock.patch.object(backup, "export_d1", return_value=True), \
             mock.patch.object(backup, "archive_server",
                               side_effect=RuntimeError("ssh 操作超时")), \
             mock.patch.object(backup, "prune") as prune:
            code = backup.main(["--output-dir", str(root)])
        self.assertEqual(code, 1)
        prune.assert_not_called()
        self.assertEqual(old.read_bytes(), b"old")


if __name__ == "__main__":
    unittest.main()
