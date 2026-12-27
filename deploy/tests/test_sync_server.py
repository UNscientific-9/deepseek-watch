"""deploy/sync_server.py 的离线回归测试。

覆盖 P1-16（敏感文件名不进入同步清单）与 P2-17（helper 纳入内容哈希）。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from deploy.tests.support import cleanup as _cleanup_temp
from deploy.tests.support import temp_dir as _make_temp_dir

DEPLOY_DIR = Path(__file__).resolve().parents[1]
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import sync_server as ss  # noqa: E402


@contextlib.contextmanager
def _temp_dir():
    path = _make_temp_dir("deploy-test-")
    try:
        yield path
    finally:
        _cleanup_temp(path)


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_extra_files(root: Path) -> None:
    """必需文件（tools/judge_query.py）：同步清单里缺了会直接报错，夹具也要造出来。"""
    for rel in ss.EXTRA_FILES:
        _write(root / rel, "print('q')\n")


def _write_manifest(root: Path) -> None:
    """监控清单目录是新的必需目录，任何仓库夹具都要有一份。"""
    _write(root / "pipeline" / "monitoring" / "catalog.json", "{}\n")


class EnvFloatTests(unittest.TestCase):
    def test_empty_or_bad_value_falls_back_to_default(self) -> None:
        """DEEPSEEK_SYNC_*_TIMEOUT 写成空 / 空格 / 乱码时不能 import 期崩掉。"""
        cases = [("", 120.0), ("   ", 120.0), ("abc", 120.0), ("45", 45.0)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with mock.patch.dict(
                        "os.environ", {"DEEPSEEK_SYNC_SSH_TIMEOUT": raw}, clear=False):
                    self.assertEqual(
                        ss._env_float("DEEPSEEK_SYNC_SSH_TIMEOUT", 120.0), expected)

    def test_apply_timeout_covers_service_wait_budget(self) -> None:
        """远端 apply 要等三个服务各 90 秒，超时必须明显长于 120 秒默认值。"""
        self.assertGreaterEqual(ss.APPLY_TIMEOUT_SECONDS, 900.0)


class ExcludeRulesTests(unittest.TestCase):
    def test_sensitive_names_are_excluded(self) -> None:
        cases = [
            "watchsite/.dev.vars",
            "watchsite/.dev.vars.example",
            "watchsite/.env.production",
            "watchsite/auth.json",
            "watchsite/token.json",
            "watchsite/api_key.txt",
            "watchsite/service-account.json",
            "watchsite/creds.json",
            "watchsite/credentials.json",
            "watchsite/secrets.py",
            "watchsite/private_key.py",
            "watchsite/passwords.md",
            "watchsite/server.pem",
            "watchsite/state.db",
        ]
        for rel in cases:
            with self.subTest(rel=rel):
                self.assertTrue(ss._is_excluded(rel, Path(rel).name), rel)

    def test_normal_source_files_are_kept(self) -> None:
        cases = [
            "watchsite/push.py",
            "watchsite/tests/test_push.py",
            "webwatch/config.py",
            "docwatch/README.md",
            "docwatch/render/template.html",
            "docwatch/deploy/docwatch-v2.service",
        ]
        for rel in cases:
            with self.subTest(rel=rel):
                self.assertFalse(ss._is_excluded(rel, Path(rel).name), rel)

    def test_lookalike_source_names_are_not_excluded(self) -> None:
        # P2-33：token/secret 子串不应该误伤合法源码名。
        for rel in (
            "watchsite/tokenizer.py",
            "watchsite/tokenize.py",
            "webwatch/apikey_usage.py",
            "docwatch/tokenizer_test.md",
        ):
            with self.subTest(rel=rel):
                self.assertFalse(ss._is_excluded(rel, Path(rel).name), rel)

    def test_sensitive_source_names_still_excluded(self) -> None:
        for rel in (
            "watchsite/secrets.py",
            "watchsite/private_key.py",
            "watchsite/api_key.py",
            "watchsite/passwords.md",
        ):
            with self.subTest(rel=rel):
                self.assertTrue(ss._is_excluded(rel, Path(rel).name), rel)

    def test_unknown_extensions_are_rejected_by_allowlist(self) -> None:
        for rel in (
            "watchsite/fixture.json",
            "watchsite/notes.txt",
            "watchsite/run.sh",
            "watchsite/README",
            "watchsite/archive.tar.gz",
        ):
            with self.subTest(rel=rel):
                self.assertTrue(ss._is_excluded(rel, Path(rel).name), rel)

    def test_runtime_directories_are_excluded(self) -> None:
        self.assertTrue(ss._is_excluded("docwatch/data/docs.db", "docs.db"))
        self.assertTrue(ss._is_excluded("watchsite/tests/.tmp/cache.py", "cache.py"))
        self.assertTrue(ss._is_excluded("webwatch/__pycache__/config.py", "config.py"))

    def test_pipeline_paths_follow_the_same_exclusions(self) -> None:
        # 新增 pipeline/ 来源后排除规则不变：只收白名单后缀，凭据名与运行数据照旧拒绝。
        self.assertFalse(ss._is_excluded("pipeline/monitoring/catalog.json", "catalog.json"))
        self.assertTrue(ss._is_excluded("pipeline/other/catalog.json", "catalog.json"))
        for rel in (
            "pipeline/env",
            "pipeline/.env",
            "pipeline/auth.json",
            "pipeline/api_key.txt",
            "pipeline/state.db",
            "pipeline/pipeline.sqlite3",
            "pipeline/evidence/manifest.json",
            "pipeline/data/evidence.html",
            "pipeline/secrets.py",
            "pipeline/__pycache__/run.py",
        ):
            with self.subTest(rel=rel):
                self.assertTrue(ss._is_excluded(rel, Path(rel).name), rel)
        for rel in (
            "pipeline/run.py",
            "pipeline/tests/test_run.py",
            "pipeline/README.md",
        ):
            with self.subTest(rel=rel):
                self.assertFalse(ss._is_excluded(rel, Path(rel).name), rel)


class CollectFilesTests(unittest.TestCase):
    def _make_workspace(self, root: Path) -> None:
        for name in ss.ALLOWED_ROOTS:
            (root / name).mkdir(parents=True, exist_ok=True)
        _write(root / "watchsite" / "push.py", "print('ok')\n")
        _write(root / "watchsite" / "notes.md", "# notes\n")
        _write(root / "watchsite" / ".dev.vars", "SECRET=1\n")
        _write(root / "watchsite" / "auth.json", "{}\n")
        _write(root / "watchsite" / "token.json", "{}\n")
        _write(root / "watchsite" / "api_key.txt", "sk-test\n")
        _write(root / "watchsite" / "service-account.json", "{}\n")
        _write(root / "watchsite" / "creds.json", "{}\n")
        _write(root / "webwatch" / "config.py", "VALUE = 1\n")
        _write(root / "docwatch" / "README.md", "# docwatch\n")
        _write(root / "deploy" / "deepseek-watch-push.service", "[Service]\n")
        _write(root / ss.HELPER_FILE, "#!/bin/bash\necho v1\n")
        _write_manifest(root)
        _write_extra_files(root)

    def test_collect_files_skips_sensitive_files(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._make_workspace(root)
            with mock.patch.object(ss, "ROOT", root), \
                    mock.patch.object(ss, "UNIT_FILES", ("deploy/deepseek-watch-push.service",)):
                files = ss.collect_files()

        names = {rel for _, rel in files}
        self.assertEqual(
            names,
            {
                "watchsite/push.py",
                "watchsite/notes.md",
                "webwatch/config.py",
                "docwatch/README.md",
                "deploy/deepseek-watch-push.service",
                # 判读 agent 工作区要从服务器复制 q.py，属于必需文件。
                "tools/judge_query.py",
                # 历史回放要在服务器上跑，批量驱动器与它依赖的单组回放一起同步。
                "tools/replay_agent.py",
                "tools/replay_batch.py",
                "pipeline/monitoring/catalog.json",
            },
        )

    def test_collect_files_does_not_enter_excluded_work_directories(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._make_workspace(root)
            _write(root / "pipeline" / "services" / "evaluate.py")
            _write(root / "pipeline" / "services" / ".tmp" / "old.py")
            _write(root / "pipeline" / "out" / "subdir" / "generated.py")
            for rel in ss.UNIT_FILES:
                _write(root / rel, "[Unit]\n")
            shutil.copyfile(DEPLOY_DIR / "sync_server.py", root / "deploy" / "sync_server.py")
            shutil.copyfile(DEPLOY_DIR / "sshconfig.py", root / "deploy" / "sshconfig.py")
            script = """
import json
import sys
from pathlib import Path

from deploy import sync_server as ss

scanned = []

def audit(event, args):
    if event == "os.scandir" and args and isinstance(args[0], str):
        path = Path(args[0]).resolve()
        if path.is_relative_to(ss.ROOT):
            scanned.append(path.relative_to(ss.ROOT).as_posix())

sys.addaudithook(audit)
files = ss.collect_files()
print(json.dumps({"names": [rel for _, rel in files], "scanned": scanned}))
"""
            completed = subprocess.run(
                [sys.executable, "-B", "-c", script],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        observed = json.loads(completed.stdout)
        names = observed["names"]
        scanned = observed["scanned"]

        self.assertIn("pipeline/services/evaluate.py", names)
        self.assertNotIn("pipeline/services/.tmp/old.py", names)
        self.assertNotIn("pipeline/out/subdir/generated.py", names)
        self.assertIn("pipeline/services", scanned)
        self.assertNotIn("pipeline/services/.tmp", scanned)
        self.assertNotIn("pipeline/out", scanned)
        self.assertEqual(names, sorted(names))

    def test_digest_includes_helper(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._make_workspace(root)
            with mock.patch.object(ss, "ROOT", root), \
                    mock.patch.object(ss, "UNIT_FILES", ("deploy/deepseek-watch-push.service",)):
                files = ss.collect_files()
                digest_before = ss.content_hash(ss.digest_files(files))
                _write(root / ss.HELPER_FILE, "#!/bin/bash\necho v2\n")
                digest_after = ss.content_hash(ss.digest_files(files))

        self.assertNotEqual(digest_before, digest_after)
        self.assertNotIn(ss.HELPER_FILE, {rel for _, rel in files})

    def test_missing_helper_raises(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._make_workspace(root)
            (root / ss.HELPER_FILE).unlink()
            with mock.patch.object(ss, "ROOT", root), \
                    mock.patch.object(ss, "UNIT_FILES", ("deploy/deepseek-watch-push.service",)):
                files = ss.collect_files()
                with self.assertRaises(RuntimeError):
                    ss.digest_files(files)


class SensitiveCollectionTests(unittest.TestCase):
    def test_lookalike_is_collected_and_sensitive_is_warned(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            for name in ss.ALLOWED_ROOTS:
                (root / name).mkdir(parents=True, exist_ok=True)
            _write(root / "watchsite" / "tokenizer.py", "print('keep')\n")
            _write(root / "watchsite" / "secrets.py", "SECRET = 'x'\n")
            _write(root / "webwatch" / "apikey_usage.py", "VALUE = 1\n")
            _write(root / "deploy" / "deepseek-watch-push.service", "[Service]\n")
            _write(root / ss.HELPER_FILE, "#!/bin/bash\necho v1\n")
            _write_manifest(root)
            _write_extra_files(root)
            stderr = io.StringIO()
            with mock.patch.object(ss, "ROOT", root), \
                    mock.patch.object(ss, "UNIT_FILES", ("deploy/deepseek-watch-push.service",)), \
                    contextlib.redirect_stderr(stderr):
                files = ss.collect_files()

        names = {rel for _, rel in files}
        self.assertIn("watchsite/tokenizer.py", names)
        self.assertIn("webwatch/apikey_usage.py", names)
        self.assertNotIn("watchsite/secrets.py", names)
        self.assertEqual(ss.LAST_SENSITIVE_SKIPPED, ["watchsite/secrets.py"])
        self.assertIn("敏感文件名", stderr.getvalue())


class RetiringChainTests(unittest.TestCase):
    """旧链路退役预留：删掉 docwatch / webwatch / watchsite 后同步不能直接崩。"""

    @staticmethod
    def _workspace(root: Path) -> None:
        for name in ss.ALLOWED_ROOTS:
            (root / name).mkdir(parents=True, exist_ok=True)
        _write(root / "pipeline" / "__init__.py", "")
        _write_manifest(root)
        _write(root / "docwatch" / "run.py", "print('run')\n")
        for rel in ss.UNIT_FILES:
            _write(root / rel, "[Unit]\n")
        _write(root / ss.HELPER_FILE, "#!/bin/bash\necho v1\n")
        _write_extra_files(root)

    def test_missing_legacy_root_is_skipped_with_warning(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._workspace(root)
            shutil.rmtree(root / "docwatch")
            stderr = io.StringIO()
            with mock.patch.object(ss, "ROOT", root), contextlib.redirect_stderr(stderr):
                files = ss.collect_files()
        names = {rel for _, rel in files}
        self.assertFalse([rel for rel in names if rel.startswith("docwatch/")])
        self.assertIn("pipeline/__init__.py", names)
        self.assertIn("旧链路目录已不存在", stderr.getvalue())

    def test_missing_legacy_unit_is_skipped(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._workspace(root)
            (root / "docwatch" / "deploy" / "docwatch-v2.timer").unlink()
            with mock.patch.object(ss, "ROOT", root), contextlib.redirect_stderr(io.StringIO()):
                files = ss.collect_files()
        names = {rel for _, rel in files}
        self.assertNotIn("docwatch/deploy/docwatch-v2.timer", names)
        self.assertIn("docwatch/deploy/docwatch-v2.service", names)

    def test_missing_pipeline_root_still_raises(self) -> None:
        """白名单没放宽：新流水线目录缺失仍必须报错。"""
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._workspace(root)
            shutil.rmtree(root / "pipeline")
            with mock.patch.object(ss, "ROOT", root):
                with self.assertRaises(RuntimeError):
                    ss.collect_files()


class PipelineWhitelistTests(unittest.TestCase):
    """pipeline/ 加入同步白名单后的收集清单与单元（施工口径第九节第 5 条）。"""

    PIPELINE_UNITS = (
        "deploy/deepseek-pipeline-full.service",
        "deploy/deepseek-pipeline-full.timer",
        "deploy/deepseek-replay-retention.service",
        "deploy/deepseek-replay-retention.timer",
    )

    @staticmethod
    def _make_workspace(root: Path) -> None:
        for name in ss.ALLOWED_ROOTS:
            (root / name).mkdir(parents=True, exist_ok=True)
        _write(root / "pipeline" / "__init__.py", "")
        _write(root / "pipeline" / "run.py", "print('run')\n")
        _write(root / "pipeline" / "tests" / "test_run.py", "print('test')\n")
        _write(root / "pipeline" / "data" / "evidence.html", "<html></html>\n")
        _write(root / "pipeline" / "pipeline.sqlite3", "")
        _write(root / "pipeline" / "auth.json", "{}\n")
        _write(root / "pipeline" / "api_key.txt", "sk-test\n")
        _write_manifest(root)
        _write(root / "watchsite" / "push.py", "print('ok')\n")
        for rel in ss.UNIT_FILES:
            _write(root / rel, "[Unit]\n")
        _write(root / ss.HELPER_FILE, "#!/bin/bash\necho v1\n")
        _write_extra_files(root)

    def test_pipeline_is_an_allowed_root(self) -> None:
        self.assertIn("pipeline", ss.ALLOWED_ROOTS)

    def test_pipeline_sources_and_units_are_collected(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._make_workspace(root)
            with mock.patch.object(ss, "ROOT", root):
                files = ss.collect_files()
        names = {rel for _, rel in files}
        for rel in ("pipeline/__init__.py", "pipeline/run.py", "pipeline/tests/test_run.py"):
            self.assertIn(rel, names)
        for rel in self.PIPELINE_UNITS:
            self.assertIn(rel, names)
        # 排除规则没放宽：data 目录、数据库、凭据都不进同步清单。
        self.assertNotIn("pipeline/data/evidence.html", names)
        self.assertNotIn("pipeline/pipeline.sqlite3", names)
        self.assertNotIn("pipeline/auth.json", names)
        self.assertNotIn("pipeline/api_key.txt", names)

    def test_missing_pipeline_unit_raises(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._make_workspace(root)
            (root / "deploy" / "deepseek-pipeline-full.timer").unlink()
            with mock.patch.object(ss, "ROOT", root):
                with self.assertRaises(RuntimeError):
                    ss.collect_files()

    def test_missing_monitoring_manifest_raises(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            self._make_workspace(root)
            shutil.rmtree(root / "pipeline" / "monitoring")
            with mock.patch.object(ss, "ROOT", root):
                with self.assertRaises(RuntimeError):
                    ss.collect_files()

    def test_real_repo_collects_pipeline_and_new_units(self) -> None:
        names = {rel for _, rel in ss.collect_files()}
        for rel in ("pipeline/run.py", "pipeline/config.py", "pipeline/tests/test_run.py"):
            self.assertIn(rel, names)
        for rel in self.PIPELINE_UNITS:
            self.assertTrue((ss.ROOT / rel).is_file(), rel)
            self.assertIn(rel, names)
        # 只允许监控清单目录的 .json；数据库 / 其他 JSON / 密钥仍然不收集。
        self.assertEqual(
            [rel for rel in names if rel.endswith(".json")],
            ["pipeline/monitoring/catalog.json"],
        )
        self.assertFalse(
            [rel for rel in names if rel.endswith((".sqlite3", ".db", ".pem"))]
        )

    def test_pipeline_runtime_and_support_classification(self) -> None:
        # pipeline 代码属 runtime（改动要停/启线上 timer）；tests 与普通 md 属 support。
        self.assertTrue(ss.is_runtime_file("pipeline/run.py"))
        self.assertTrue(ss.is_runtime_file("deploy/deepseek-pipeline-full.timer"))
        self.assertFalse(ss.is_runtime_file("pipeline/tests/test_run.py"))
        self.assertFalse(ss.is_runtime_file("pipeline/README.md"))


class ManifestSplitTests(unittest.TestCase):
    def test_runtime_and_support_classification(self) -> None:
        self.assertTrue(ss.is_runtime_file("watchsite/push.py"))
        self.assertTrue(ss.is_runtime_file("docwatch/deploy/docwatch-v2.service"))
        self.assertTrue(ss.is_runtime_file("docwatch/render/template.html"))
        # docwatch/AGENT.md 是运行时提示词，不属于普通文档。
        self.assertTrue(ss.is_runtime_file("docwatch/AGENT.md"))
        self.assertFalse(ss.is_runtime_file("docwatch/README.md"))
        self.assertFalse(ss.is_runtime_file("watchsite/tests/test_push.py"))

    def test_runtime_digest_ignores_docs_changes(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            _write(root / "watchsite" / "push.py", "print('v1')\n")
            _write(root / "watchsite" / "notes.md", "# v1\n")
            runtime = [(root / "watchsite" / "push.py", "watchsite/push.py")]
            support = [(root / "watchsite" / "notes.md", "watchsite/notes.md")]
            runtime_before = ss.content_hash(runtime)
            support_before = ss.content_hash(support)
            _write(root / "watchsite" / "notes.md", "# v2\n")
            self.assertEqual(ss.content_hash(runtime), runtime_before)
            self.assertNotEqual(ss.content_hash(support), support_before)


class RemoteMarkerTests(unittest.TestCase):
    def test_remote_marker_status(self) -> None:
        for code, stdout, stderr, expected in (
            (0, "abc123\n", "", ("ok", "abc123")),
            (1, "", "cat: /var/lib/deepseek-sync/last-hash: No such file or directory\n", ("missing", "")),
            (255, "", "ssh: connect to host watch-server port 22: Connection refused",
             ("error", "ssh: connect to host watch-server port 22: Connection refused")),
            (124, "", "命令超时", ("error", "命令超时")),
        ):
            with self.subTest(code=code):
                result = subprocess.CompletedProcess(["ssh"], code, stdout, stderr)
                with mock.patch.object(ss, "ssh_run", return_value=result):
                    self.assertEqual(ss.read_remote_marker(), expected)

    def test_parse_marker_formats(self) -> None:
        runtime = "a" * 64
        support = "b" * 64
        self.assertEqual(ss.parse_marker(f"{runtime} {support}"), (runtime, support))
        self.assertEqual(ss.parse_marker(runtime), (runtime, None))
        self.assertIsNone(ss.parse_marker(""))
        self.assertIsNone(ss.parse_marker("xyz"))


class DryRunSafetyTests(unittest.TestCase):
    def test_dry_run_does_not_call_ssh(self) -> None:
        with _temp_dir() as tmp:
            root = Path(tmp)
            CollectFilesTests()._make_workspace(root)
            with mock.patch.object(ss, "ROOT", root), \
                    mock.patch.object(ss, "UNIT_FILES", ("deploy/deepseek-watch-push.service",)), \
                    mock.patch.object(ss, "ssh_run", side_effect=AssertionError("ssh 不应被调用")), \
                    mock.patch.object(ss, "read_remote_marker", side_effect=AssertionError("ssh 不应被调用")):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = ss.main(["--dry-run"])

        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("files=9", text)
        self.assertIn("digest includes deploy/sync-server-apply.sh", text)


class CommandEncodingTests(unittest.TestCase):
    def test_run_command_decodes_remote_output_as_utf8(self) -> None:
        with mock.patch.object(ss.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            ss.run_command(["echo", "中文"])
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertEqual(kwargs["errors"], "replace")

    def test_run_command_errors(self) -> None:
        for exc, code, message in (
            (subprocess.TimeoutExpired(["ssh"], 120), 124, "超时"),
            (FileNotFoundError("ssh"), 127, "无法执行"),
        ):
            with self.subTest(code=code), mock.patch.object(ss.subprocess, "run", side_effect=exc), \
                    contextlib.redirect_stderr(io.StringIO()):
                result = ss.run_command(["ssh"], timeout=120)
                self.assertEqual(result.returncode, code)
                self.assertIn(message, result.stderr)
                self.assertEqual(result.stdout, "")


class ArchiveSecurityTests(unittest.TestCase):
    @staticmethod
    def _result(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["ssh"], returncode, stdout, stderr)

    def test_remote_mktemp_accepts_random_archive_path(self) -> None:
        with mock.patch.object(
            ss, "ssh_run", return_value=self._result(0, "/tmp/deepseek-sync.abc123.tar.gz\n")
        ):
            path = ss._remote_mktemp(
                "/tmp/deepseek-sync.XXXXXX.tar.gz", "/tmp/deepseek-sync.", ".tar.gz"
            )
        self.assertEqual(path, "/tmp/deepseek-sync.abc123.tar.gz")

    def test_remote_mktemp_rejects_predictable_or_unsafe_path(self) -> None:
        for stdout in (
            "/tmp/deepseek-sync.tar.gz\n",
            "/tmp/evil.tar.gz\n",
            "/tmp/deepseek-sync.abc.tar.gz\n/tmp/other.tar.gz\n",
            "",
        ):
            with self.subTest(stdout=stdout):
                with mock.patch.object(ss, "ssh_run", return_value=self._result(0, stdout)):
                    with self.assertRaises(RuntimeError):
                        ss._remote_mktemp(
                            "/tmp/deepseek-sync.XXXXXX.tar.gz",
                            "/tmp/deepseek-sync.",
                            ".tar.gz",
                        )

    def test_assert_root_regular_rejects_symlink_fifo_and_nonroot(self) -> None:
        for stdout in ("symbolic link root", "fifo root", "regular file judge_agent", ""):
            with self.subTest(stdout=stdout):
                with mock.patch.object(ss, "ssh_run", return_value=self._result(0, stdout)):
                    with self.assertRaises(RuntimeError):
                        ss._assert_root_regular("/tmp/deepseek-sync.abc.tar.gz", " after scp")

    def test_assert_root_regular_accepts_root_regular_file(self) -> None:
        for stdout in ("regular empty file root", "regular file root"):
            with self.subTest(stdout=stdout):
                with mock.patch.object(ss, "ssh_run", return_value=self._result(0, stdout)):
                    ss._assert_root_regular("/tmp/deepseek-sync.abc.tar.gz")


class CheckModeTests(unittest.TestCase):
    def setUp(self) -> None:
        ss.LAST_SENSITIVE_SKIPPED.clear()
        self.files = [(Path("watchsite/push.py"), "watchsite/push.py")]
        self.digest = ss.combined_digest("a" * 64, "a" * 64)

    def _run_check(self, marker: tuple[str, str]) -> tuple[int, str]:
        with mock.patch.object(ss, "collect_files", return_value=self.files), \
                mock.patch.object(ss, "digest_files", side_effect=lambda files: files), \
                mock.patch.object(ss, "content_hash", return_value="a" * 64), \
                mock.patch.object(ss, "read_remote_marker", return_value=marker):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = ss.main(["--check"])
        return code, stdout.getvalue() + stderr.getvalue()

    def test_marker_status_and_exit_code(self) -> None:
        for marker, expected, fragments in (
            (("error", "ssh: connect to host watch-server: Connection refused"), 3, ("ssh-error",)),
            (("missing", ""), 1, ("not-synced", "server=missing")),
            (("ok", f"{self.digest} {'a' * 64}"), 0, ("synced",)),
            (("ok", f"{'b' * 64} {'a' * 64}"), 1, ("not-synced",)),
            (("ok", "not-a-hash"), 1, ("server=invalid",)),
        ):
            with self.subTest(marker=marker):
                code, text = self._run_check(marker)
                self.assertEqual(code, expected)
                for fragment in fragments:
                    self.assertIn(fragment, text)

    def test_sensitive_skip_makes_check_nonzero(self) -> None:
        ss.LAST_SENSITIVE_SKIPPED[:] = ["watchsite/secrets.py"]
        code, text = self._run_check(("ok", self.digest))
        self.assertEqual(code, 4)
        self.assertIn("敏感文件名", text)


class DeploymentTests(unittest.TestCase):
    def setUp(self) -> None:
        ss.LAST_SENSITIVE_SKIPPED.clear()

    def _fake_ssh_results(self) -> list[subprocess.CompletedProcess[str]]:
        return [
            subprocess.CompletedProcess(["ssh"], 0, "/tmp/deepseek-sync.abc123.tar.gz\n", ""),
            subprocess.CompletedProcess(["ssh"], 0, "regular empty file root", ""),
            subprocess.CompletedProcess(["ssh"], 0, "regular file root", ""),
            subprocess.CompletedProcess(["ssh"], 0, "deployed fake\n", ""),
            subprocess.CompletedProcess(["ssh"], 0, "", ""),
        ]

    def test_archive_scope_and_hash_by_runtime_change(self) -> None:
        runtime, support = "a" * 64, "b" * 64
        digest = ss.combined_digest(runtime, support)
        source, notes = "watchsite/push.py", "watchsite/notes.md"
        # runtime 未改只同步文档；代码变更必须走完整部署。两条路径都校验归档。
        for mode, previous, names, expected in (
            ("support", runtime, [source, notes], [notes]),
            ("runtime", "0" * 64, [source], [source]),
        ):
            with self.subTest(mode=mode), _temp_dir() as root:
                files = [(root / name, name) for name in names]
                archived = []

                def fake_build(items: list[tuple[Path, str]], target: Path) -> None:
                    archived.extend(rel for _, rel in items)
                    target.write_bytes(b"archive-bytes")

                marker = ("ok", f"{'0' * 64} {previous}")
                done = subprocess.CompletedProcess(["scp"], 0, "", "")
                with mock.patch.object(ss, "ROOT", root), \
                        mock.patch.object(ss, "collect_files", return_value=files), \
                        mock.patch.object(ss, "digest_files", side_effect=lambda items: items), \
                        mock.patch.object(ss, "content_hash", side_effect=[runtime, support]), \
                        mock.patch.object(ss, "read_remote_marker", return_value=marker), \
                        mock.patch.object(ss, "install_remote_helper"), \
                        mock.patch.object(ss, "build_archive", side_effect=fake_build), \
                        mock.patch.object(ss, "run_command", return_value=done) as scp, \
                        mock.patch.object(ss, "ssh_run", side_effect=self._fake_ssh_results()) as ssh, \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(ss.main([]), 0)
                self.assertEqual(archived, expected)
                remote = "/tmp/deepseek-sync.abc123.tar.gz"
                self.assertIn(remote, scp.call_args.args[0][-1])
                self.assertEqual(ssh.call_args_list[3].args[0], [
                    ss.REMOTE_HELPER, remote, hashlib.sha256(b"archive-bytes").hexdigest(),
                    digest, runtime, mode,
                ])
                self.assertEqual(
                    ssh.call_args_list[3].kwargs["timeout"], ss.APPLY_TIMEOUT_SECONDS)


class SensitiveRepositoryAuditTests(unittest.TestCase):
    def test_real_repository_has_no_silently_dropped_sources(self) -> None:
        """真实仓库中，白名单扩展名且非敏感名的文件必须全部出现在同步列表里。"""
        files = ss.collect_files()
        self.assertTrue(files)
        collected = {rel for _, rel in files}
        missing: list[str] = []
        for root_name in ss.ALLOWED_ROOTS:
            for path in sorted((ss.ROOT / root_name).rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                rel = path.relative_to(ss.ROOT).as_posix()
                parts = rel.split("/")
                if any(part in ss.EXCLUDED_DIR_NAMES for part in parts):
                    continue
                if path.suffix.lower() not in ss.ALLOWED_SOURCE_SUFFIXES:
                    continue
                if ss._is_sensitive_source_name(path.name):
                    continue  # 这些会显式告警，不属于静默漏文件
                if rel not in collected:
                    missing.append(rel)
        self.assertEqual(missing, [])
        self.assertIn("pipeline/run.py", collected)


if __name__ == "__main__":
    unittest.main()
