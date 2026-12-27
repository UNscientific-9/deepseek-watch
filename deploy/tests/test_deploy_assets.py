"""部署单元 / helper 的静态检查（不执行 systemctl、不连接服务器）。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parents[1]
PIPELINE_SERVICE = DEPLOY_DIR / "deepseek-pipeline-full.service"
PIPELINE_TIMER = DEPLOY_DIR / "deepseek-pipeline-full.timer"
LIGHT_SERVICE = DEPLOY_DIR / "deepseek-pipeline.service"
LIGHT_TIMER = DEPLOY_DIR / "deepseek-pipeline.timer"
# 2026-12-10 判读从流水线拆出来，独立成一套 service + timer。
JUDGE_SERVICE = DEPLOY_DIR / "deepseek-judge.service"
JUDGE_TIMER = DEPLOY_DIR / "deepseek-judge.timer"
REPLAY_RETENTION_SERVICE = DEPLOY_DIR / "deepseek-replay-retention.service"
REPLAY_RETENTION_TIMER = DEPLOY_DIR / "deepseek-replay-retention.timer"


APPLY_SCRIPT = DEPLOY_DIR / "sync-server-apply.sh"
SYNC_SERVER = DEPLOY_DIR / "sync_server.py"


def bash_array(text: str, name: str) -> list[str]:
    """取 bash 数组字面量的元素（只认「name=( ... )」整行起头的写法）。"""
    match = re.search(r"^" + re.escape(name) + r"=\((.*?)^\)", text, re.S | re.M)
    if match is None:
        raise AssertionError(f"找不到 bash 数组：{name}")
    return [line.strip() for line in match.group(1).splitlines()
            if line.strip() and not line.strip().startswith("#")]


def parse_unit(path: Path) -> dict[str, list[tuple[str, str]]]:
    """极简 systemd 单元静态解析：只认 [Section] 与 Key=Value。

    本机没有 systemd，无法用 systemd-analyze verify；这里至少保证每个非注释行
    都是合法的 Key=Value、段落名合法，避免手改单元时写出 systemd 解析不了的文件。
    """
    sections: dict[str, list[tuple[str, str]]] = {}
    current = ""
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
            continue
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", key):
            raise AssertionError(f"{path.name}:{number} 不是合法的 Key=Value：{raw!r}")
        if not current:
            raise AssertionError(f"{path.name}:{number} 出现在任何 [Section] 之前")
        sections[current].append((key, value))
    return sections


class PushServiceUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (DEPLOY_DIR / "deepseek-watch-push.service").read_text(encoding="utf-8")

    def test_runs_as_dedicated_non_root_user(self) -> None:
        self.assertIn("User=deepseek-watch", self.text)
        self.assertIn("Group=deepseek-watch", self.text)
        self.assertNotIn("DynamicUser=yes", self.text)

    def test_no_dac_read_search_capability(self) -> None:
        self.assertNotIn("CAP_DAC_READ_SEARCH", self.text)
        self.assertIn("CapabilityBoundingSet=", self.text)
        self.assertIn("AmbientCapabilities=", self.text)

    def test_writable_state_directory_is_declared(self) -> None:
        self.assertIn("StateDirectory=deepseek-watch-push", self.text)
        self.assertIn("StateDirectoryMode=0750", self.text)

    def test_reads_webwatch_data_through_read_only_bind(self) -> None:
        self.assertIn(
            "BindReadOnlyPaths=/var/lib/private/deepseek-webwatch:/var/lib/deepseek-webwatch-ro",
            self.text,
        )
        self.assertIn("WEBWATCH_STATE=/var/lib/deepseek-webwatch-ro/state.json", self.text)
        self.assertIn("WEBWATCH_EVENTS_DIR=/var/lib/deepseek-webwatch-ro/events", self.text)


class WebwatchServiceUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (DEPLOY_DIR / "deepseek-webwatch.service").read_text(encoding="utf-8")

    def test_state_directory_is_group_readable_for_push_acl(self) -> None:
        self.assertIn("StateDirectory=deepseek-webwatch", self.text)
        self.assertIn("StateDirectoryMode=0750", self.text)
        self.assertIn("DynamicUser=yes", self.text)

    def test_triggers_push_after_success(self) -> None:
        self.assertIn("OnSuccess=deepseek-watch-push.service", self.text)


class ApplyScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (DEPLOY_DIR / "sync-server-apply.sh").read_text(encoding="utf-8")

    def test_failure_path_restores_timers_and_code(self) -> None:
        self.assertIn("trap on_exit EXIT", self.text)
        self.assertIn("rollback_code", self.text)
        self.assertIn("restore_timers", self.text)
        self.assertIn("TIMERS_STOPPED=1", self.text)
        self.assertIn("/opt/deepseek-sync-backups", self.text)

    def test_prepares_push_permissions_before_stopping_timers(self) -> None:
        # 必须匹配独立的调用行（\n  prepare_permissions\n），不能命中函数定义
        # 或注释；否则把调用挪到 stop 之后断言仍然通过。
        prepare_at = self.text.index("\n  prepare_permissions\n")
        stop_at = self.text.index('systemctl stop "${MANAGED_TIMERS[@]}"')
        self.assertLess(prepare_at, stop_at)
        setfacl_at = self.text.index("setfacl_tolerant")
        self.assertLess(setfacl_at, stop_at)
        self.assertIn("setfacl", self.text)
        self.assertIn("deepseek-watch", self.text)

    def test_preflights_tools_and_disk_before_stopping_timers(self) -> None:
        stop_at = self.text.index('systemctl stop "${MANAGED_TIMERS[@]}"')
        self.assertLess(self.text.index("\nrequire_commands\n"), stop_at)
        self.assertLess(self.text.index("\ncheck_disk_space\n"), stop_at)
        for tool in ("rsync", "tar", "python3", "systemctl", "sha256sum"):
            self.assertIn(tool, self.text)

    def test_verifies_archive_sha256_and_type(self) -> None:
        self.assertIn("sha256sum -c -", self.text)
        self.assertIn("archive sha256 mismatch", self.text)
        self.assertIn("exit 3", self.text)
        self.assertIn("stat -c '%F %U'", self.text)
        self.assertIn('regular*)', self.text)
        self.assertIn('"$FILE_OWNER" = "root"', self.text)

    def test_accepts_archive_sha_hash_runtime_hash_and_mode(self) -> None:
        self.assertIn("<archive> <sha256> <hash> <runtime-hash>", self.text)
        self.assertIn('MODE="${5:-runtime}"', self.text)
        self.assertIn("invalid mode", self.text)

    def test_support_mode_does_not_stop_or_start_timers(self) -> None:
        # 所有停/启 timer 的段都应该包在 runtime 分支里。
        self.assertGreaterEqual(self.text.count('if [ "$MODE" = "runtime" ]'), 3)
        self.assertIn("printf '%s %s\\n' \"$CONTENT_HASH\" \"$RUNTIME_HASH\"", self.text)

    def test_unmask_failure_is_not_swallowed(self) -> None:
        self.assertNotIn("systemctl unmask deepseek-watch-push.service >/dev/null 2>&1 || true", self.text)
        self.assertIn("WARN: systemctl unmask deepseek-watch-push.service", self.text)

    def test_retired_recheck_units_are_stopped_and_removed(self) -> None:
        # 复核子系统已删除：不再随包安装，部署成功后要从服务器停用并删除旧单元。
        retired_block = self._slice("RETIRED_UNITS=(", "UNIT_NAMES=(")
        self.assertIn("deepseek-recheck.service", retired_block)
        self.assertIn("deepseek-recheck.timer", retired_block)
        self.assertNotIn(
            'install -m 0644 "$STAGE/deploy/deepseek-recheck.service"', self.text
        )
        self.assertNotIn(
            'install -m 0644 "$STAGE/deploy/deepseek-recheck.timer"', self.text
        )
        self.assertIn('systemctl disable --now "$name"', self.text)
        self.assertIn('rm -f "/etc/systemd/system/$name"', self.text)
        # 备份 / 回滚仍兼容旧单元：UNIT_NAMES 与 NEW_UNITS 都保留它们。
        units_block = self._slice("UNIT_NAMES=(", "NEW_UNITS=(")
        self.assertIn("deepseek-recheck.service", units_block)
        self.assertIn("deepseek-recheck.timer", units_block)
        newer_block = self._slice("NEW_UNITS=(", "capture_timer_states()")
        self.assertIn("deepseek-recheck.service", newer_block)
        self.assertIn("deepseek-recheck.timer", newer_block)

    def test_setfacl_tolerates_vanished_files(self) -> None:
        self.assertIn("setfacl_tolerant", self.text)
        self.assertIn('if [ ! -e "$path" ]', self.text)
        self.assertNotIn('-exec setfacl', self.text)

    def test_masks_push_service_while_deploying(self) -> None:
        self.assertIn("systemctl mask --now deepseek-watch-push.service", self.text)
        self.assertIn("systemctl unmask deepseek-watch-push.service", self.text)

    def test_grants_webwatch_acl_without_touching_private_parent(self) -> None:
        self.assertIn("grant_webwatch_acl", self.text)
        self.assertIn("realpath /var/lib/deepseek-webwatch", self.text)
        self.assertIn("m::r", self.text)
        self.assertIn("grant_webwatch_acl_user", self.text)
        self.assertNotIn('u:${WATCH_USER}:x', self.text)
        # 复核 agent 的 judge_agent 用户已随复核子系统删除，不再给它授 ACL。
        self.assertNotIn("RECHECK_USER", self.text)

    def test_rollback_deletes_new_files_with_rsync(self) -> None:
        self.assertIn("rsync -a --delete --chown=root:root", self.text)
        self.assertIn("deepseek-rollback", self.text)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "需要 Linux / bash")
    def test_webwatch_state_link_install_and_retry(self) -> None:
        func = self._slice("ensure_webwatch_state_link() {", "# 推送服务的专用用户")
        for previous, expected in (
            (None, "private/deepseek-webwatch"),
            ("../private/deepseek-webwatch", "private/deepseek-webwatch"),
            ("private/deepseek-webwatch", "private/deepseek-webwatch"),
            ("custom-missing", "custom-missing"),
        ):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as root:
                state = Path(root) / "lib" / "deepseek-webwatch"
                state.parent.mkdir()
                target = state.parent / "private/deepseek-webwatch"
                if previous is not None:
                    if previous == expected == "private/deepseek-webwatch":
                        target.mkdir(parents=True)
                        (target / "state.json").write_text("original", encoding="utf-8")
                    state.symlink_to(previous)
                subprocess.run(
                    ["bash", "-eu", "-c", func + 'ensure_webwatch_state_link "$1"',
                     "test", str(state)], check=True,
                )
                self.assertEqual(os.readlink(state), expected)
                if expected == "private/deepseek-webwatch":
                    self.assertTrue(state.is_dir())
                    self.assertEqual(state.resolve(), target.resolve())
                    if previous in (None, "../private/deepseek-webwatch"):
                        self.assertEqual(target.parent.stat().st_mode & 0o7777, 0o700)
                        self.assertEqual(target.stat().st_mode & 0o7777, 0o700)
                if previous == "private/deepseek-webwatch":
                    self.assertEqual((target / "state.json").read_text(encoding="utf-8"), "original")

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "需要 Linux / bash")
    def test_link_repair_preserves_existing_target_mode_and_data(self) -> None:
        func = self._slice("ensure_webwatch_state_link() {", "# 推送服务的专用用户")
        with tempfile.TemporaryDirectory() as root:
            state = Path(root) / "lib/deepseek-webwatch"
            target = state.parent / "private/deepseek-webwatch"
            target.mkdir(parents=True)
            target.chmod(0o750)
            marker = target / "state.json"
            marker.write_text("original", encoding="utf-8")
            state.symlink_to("../private/deepseek-webwatch")
            subprocess.run(["bash", "-eu", "-c", func + 'ensure_webwatch_state_link "$1"',
                            "test", str(state)], check=True)
            self.assertEqual(state.resolve(), target.resolve())
            self.assertEqual(target.stat().st_mode & 0o7777, 0o750)
            self.assertEqual(marker.read_text(encoding="utf-8"), "original")

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "需要 Linux / bash")
    def test_webwatch_state_directory_is_preserved(self) -> None:
        func = self._slice("ensure_webwatch_state_link() {", "# 推送服务的专用用户")
        with tempfile.TemporaryDirectory() as root:
            state = Path(root) / "deepseek-webwatch"
            state.mkdir()
            payload = state / "state.json"
            payload.write_text("original", encoding="utf-8")
            result = subprocess.run(
                ["bash", "-eu", "-c", func + 'ensure_webwatch_state_link "$1"',
                 "test", str(state)], capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("真实目录", result.stderr)
            self.assertFalse(state.is_symlink())
            self.assertEqual(payload.read_text(encoding="utf-8"), "original")

    @unittest.skipUnless(shutil.which("bash"), "需要 bash")
    def test_each_rollback_copy_failure_survives_conditional_call(self) -> None:
        func = self._slice("restore_pipeline_code() {", "rollback_code() {")
        # 用与部署相同的 ! 条件测试；用本地替身模拟 rsync，不会写 /opt。
        program = func + """
fail="$1"
rsync() { [[ "${!#}" != */"$fail"/ ]]; }
if ! restore_pipeline_code .; then exit 17; fi
"""
        with tempfile.TemporaryDirectory() as root:
            for name in ("pipeline", "tools"):
                (Path(root) / "deepseek-pipeline" / name).mkdir(parents=True)
            for name, expected in (("pipeline", 17), ("tools", 17), ("none", 0)):
                with self.subTest(failed=name):
                    result = subprocess.run(["bash", "-eu", "-c", program, "test", name], cwd=root)
                    self.assertEqual(result.returncode, expected)

    @unittest.skipUnless(shutil.which("bash"), "需要 bash")
    def test_exit_reisolates_partly_resumed_timers_before_rollback(self) -> None:
        handler = self._slice("stop_present_units() {", "trap on_exit EXIT")
        program = handler + """
TIMERS_STOPPED=1
TIMERS_RESTORE_ATTEMPTED=1
SUCCESS=0
BACKUP=fixture
STAGE=fixture
ARCHIVE=fixture
MANAGED_TIMERS=(deepseek-watch-push.timer light.timer judge.timer)
push_running=0
stop_present_units() {
    echo "stop $*"
    [[ "$1" != "$stop_failure" ]] || return 1
    # 旧采集服务停完可能通过 OnSuccess 再次启动推送。
    case " $* " in
        *" light.service "*) push_running=1 ;;
        *" deepseek-watch-push.service "*) push_running=0 ;;
    esac
}
rollback_code() { echo rollback; [[ "$push_running" == 0 && "$rollback_failure" == 0 ]]; }
restore_timers() { echo restore; }
rm() { :; }
stop_failure="$1"
rollback_failure="$2"
trap on_exit EXIT
exit 23
"""
        timers = "stop deepseek-watch-push.timer light.timer judge.timer"
        services = "stop light.service judge.service"
        push = "stop deepseek-watch-push.service"
        for fail_stop, fail_copy, expected in (
            ("never", "0", [timers, services, push, "rollback", "restore"]),
            ("never", "1", [timers, services, push, "rollback"]),
            ("deepseek-watch-push.timer", "0", [timers]),
            ("light.service", "0", [timers, services]),
            ("deepseek-watch-push.service", "0", [timers, services, push]),
        ):
            with self.subTest(fail_stop=fail_stop, fail_copy=fail_copy):
                result = subprocess.run(["bash", "-eu", "-c", program, "test", fail_stop, fail_copy],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 23)
                self.assertEqual(result.stdout.splitlines(), expected)

    def _slice(self, start: str, end: str) -> str:
        begin = self.text.index(start)
        return self.text[begin:self.text.index(end, begin + len(start))]

    def test_pipeline_code_directory_and_compileall_are_added(self) -> None:
        self.assertIn('"pipeline:/opt/deepseek-pipeline/pipeline"', self.text)
        self.assertIn("compile_dirs", self.text)
        self.assertIn("deepseek-pipeline-full.service", self.text)
        self.assertIn("deepseek-pipeline-full.timer", self.text)

    def test_compileall_covers_installed_tools_scripts(self) -> None:
        block = self._slice('if [ "$MODE" = "runtime" ]; then\n  compile_dirs=()',
                            'python3 -m compileall -q "${compile_dirs[@]}"')
        self.assertIn(
            "for name in watchsite webwatch docwatch pipeline tools; do", block)
        install = self._slice('  if [ -f "$STAGE/tools/judge_query.py" ]; then',
                              "  # 复核单元已退役")
        for name in ("judge_query.py", "replay_agent.py", "replay_batch.py"):
            self.assertIn(name, install)
        self.assertIn('"$STAGE/tools/$name"', install)

    def test_pipeline_units_are_installed_and_timer_state_is_preserved(self) -> None:
        # pipeline 的 timer 只安装；同步时必须按部署前状态恢复，不能固定 enable
        # 旧三个 timer（切换后会把旧链重新拉起），也不能固定启动 pipeline timer
        # （切换前会提前开始运行）。
        legacy_block = self._slice("LEGACY_TIMERS=(", "PIPELINE_TIMERS=(")
        for name in (
            "deepseek-watch-push.timer",
            "deepseek-webwatch.timer",
            "docwatch-v2.timer",
        ):
            self.assertIn(name, legacy_block)
        pipeline_block = self._slice("PIPELINE_TIMERS=(", "MANAGED_TIMERS=(")
        for name in (
            "deepseek-pipeline.timer",
            "deepseek-pipeline-full.timer",
        ):
            self.assertIn(name, pipeline_block)
        self.assertIn('MANAGED_TIMERS=("${LEGACY_TIMERS[@]}" "${PIPELINE_TIMERS[@]}")', self.text)
        self.assertIn("capture_timer_states", self.text)
        self.assertIn("TIMER_STATE_CAPTURED", self.text)
        self.assertIn('systemctl stop "${MANAGED_TIMERS[@]}"', self.text)
        self.assertIn('systemctl enable "$timer"', self.text)
        self.assertIn('systemctl start "$timer"', self.text)
        self.assertNotIn('systemctl enable --now "${TIMERS[@]}"', self.text)
        self.assertNotIn('systemctl enable --now "${LEGACY_TIMERS[@]}"', self.text)
        # 快照必须在停止之前完成，否则失败路径无法恢复原状态。
        self.assertLess(
            self.text.index("\n  capture_timer_states\n"),
            self.text.index('systemctl stop "${MANAGED_TIMERS[@]}"'),
        )
        units_block = self._slice("UNIT_NAMES=(", "NEW_UNITS=(")
        for name in (
            "deepseek-pipeline.service",
            "deepseek-pipeline.timer",
            "deepseek-pipeline-full.service",
            "deepseek-pipeline-full.timer",
        ):
            self.assertIn(name, units_block)
        # 安装段是统一的 src:name 列表，全部用存在性判断：旧归档里没有新单元、
        # 或旧链路 unit 已删时跳过，不能因为 install 找不到文件在 set -e 下中断并触发回滚。
        install_block = self._slice(
            '    "deploy:deepseek-watch-push.service"',
            "systemctl daemon-reload",
        )
        for pair in (
            "deploy:deepseek-watch-push.service",
            "deploy:deepseek-watch-push.timer",
            "deploy:deepseek-webwatch.service",
            "deploy:deepseek-webwatch.timer",
            "docwatch/deploy:docwatch-v2.service",
            "docwatch/deploy:docwatch-v2.timer",
            "deploy:deepseek-pipeline.service",
            "deploy:deepseek-pipeline.timer",
            "deploy:deepseek-pipeline-full.service",
            "deploy:deepseek-pipeline-full.timer",
            "deploy:deepseek-pipeline-daily.service",
            "deploy:deepseek-pipeline-daily.timer",
            "deploy:deepseek-judge.service",
            "deploy:deepseek-judge.timer",
        ):
            self.assertIn(f'"{pair}"', install_block)
        self.assertIn('if [ -f "$STAGE/$unit_src/$unit_name" ]; then', install_block)

    def test_old_archive_without_pipeline_stays_compatible(self) -> None:
        # 1) compileall 逐个判断目录存在：旧归档没有 pipeline/ 或 tools/ 也不会失败。
        self.assertIn("for name in watchsite webwatch docwatch pipeline tools; do", self.text)
        self.assertIn('if [ -d "$STAGE/$name" ]; then', self.text)
        self.assertIn('python3 -m compileall -q "${compile_dirs[@]}"', self.text)
        # 2) 目标目录建立在存在性检查之后：旧归档不会凭空创建 /opt/deepseek-pipeline。
        loop_at = self.text.index("for pair in \\")
        stage_check_at = self.text.index('[ -d "$STAGE/$src" ] || continue', loop_at)
        target_install_at = self.text.index('install -d -m 0755 "$dst"', stage_check_at)
        self.assertLess(stage_check_at, target_install_at)
        # 3) 备份 tar 逐个判断代码目录：pipeline 或旧链路目录不存在时不写进 tar
        #    （缺路径会让备份失败并触发回滚）。
        self.assertIn("for path in deepseek-watch/watchsite", self.text)
        self.assertIn('if [ -d "/opt/$path" ]; then', self.text)
        self.assertIn('backup_code_paths+=("$path")', self.text)
        # 4) 回滚：旧备份里没有 pipeline/ 时按 no-op 处理，不 --delete 新代码。
        self.assertIn('|| ! restore_pipeline_code "$rb"', self.text)
        self.assertIn('if [ ! -d "$rb/deepseek-pipeline/pipeline" ]; then', self.text)


class PipelineServiceUnitTests(unittest.TestCase):
    def test_sections_and_unique_keys(self) -> None:
        for path in (LIGHT_SERVICE, PIPELINE_SERVICE, JUDGE_SERVICE, REPLAY_RETENTION_SERVICE):
            with self.subTest(unit=path.name):
                sections = parse_unit(path)
                self.assertEqual(set(sections), {"Unit", "Service"})
                # Environment 是列表指令；重复标量会被 systemd 悄悄覆盖。
                keys = [key for key, _ in sections["Service"] if key != "Environment"]
                self.assertEqual(len(keys), len(set(keys)))

    def test_collection_entrypoint_and_budget(self) -> None:
        # 采集和判读用不同的锁。两种采集轮都必须显式跳过判读，避免重复消费。
        for path, flags, budget, seconds in (
            (LIGHT_SERVICE, "--no-judge", "PIPELINE_ROUND_BUDGET", 240),
            (PIPELINE_SERVICE, "--full --no-judge", "PIPELINE_FULL_BUDGET", 1800),
        ):
            with self.subTest(unit=path.name):
                entries = parse_unit(path)["Service"]
                service = dict(entries)
                self.assertEqual(service["Type"], "oneshot")
                self.assertEqual(service["WorkingDirectory"], "/opt/deepseek-pipeline")
                self.assertEqual(service["EnvironmentFile"], "-/opt/deepseek-pipeline/env")
                self.assertIn(("Environment", "PYTHONPATH=/opt/deepseek-pipeline"), entries)
                self.assertEqual(service["ExecStart"], f"/usr/bin/python3 -m pipeline.run {flags}")
                self.assertIn(("Environment", f"{budget}={seconds}"), entries)
                self.assertGreater(int(service["TimeoutStartSec"]), seconds)
                if path == LIGHT_SERVICE:
                    self.assertNotIn("--full", path.read_text(encoding="utf-8"))
                    self.assertEqual(service["TimeoutStartSec"], "900")

    def test_collection_sandbox(self) -> None:
        for path in (LIGHT_SERVICE, PIPELINE_SERVICE):
            with self.subTest(unit=path.name):
                entries = parse_unit(path)["Service"]
                service = dict(entries)
                self.assertIn(("Environment", "PIPELINE_DATA_DIR=/var/lib/deepseek-pipeline"), entries)
                self.assertEqual(service["StateDirectory"], "deepseek-pipeline")
                self.assertEqual(service["StateDirectoryMode"], "0750")
                self.assertEqual(service["ProtectSystem"], "strict")
                self.assertEqual(service["ReadWritePaths"], "/var/lib/deepseek-pipeline")
                self.assertEqual(service["ProtectHome"], "read-only")
                self.assertEqual(service["NoNewPrivileges"], "yes")
                # 只保留读取旧系统证据的能力。
                self.assertEqual(service["CapabilityBoundingSet"], "CAP_DAC_READ_SEARCH")
                self.assertEqual(service["AmbientCapabilities"], "")
                text = path.read_text(encoding="utf-8")
                for name in ("CAP_SYS_ADMIN", "CAP_NET_ADMIN", "CAP_SYS_PTRACE", "CAP_SETUID", "CAP_SETGID"):
                    self.assertNotIn(name, text)

    def test_no_listening_port_or_resident_behaviour(self) -> None:
        for path in (LIGHT_SERVICE, PIPELINE_SERVICE):
            with self.subTest(unit=path.name):
                text = path.read_text(encoding="utf-8")
                for name in ("ListenStream", "ListenDatagram", "ListenSequentialPacket", "Sockets", "Accept"):
                    self.assertNotIn(name, text)
                sections = parse_unit(path)
                service, unit = dict(sections["Service"]), dict(sections["Unit"])
                self.assertEqual(service["RestrictAddressFamilies"], "AF_UNIX AF_INET AF_INET6")
                if path == LIGHT_SERVICE:
                    self.assertNotIn("Restart", text)
                elif service.get("Restart", "no") != "no":
                    # 只有全量轮允许失败重试一次。
                    self.assertEqual(service["Restart"], "on-failure")
                    self.assertEqual(unit.get("StartLimitBurst"), "2")
                    self.assertTrue(unit.get("StartLimitIntervalSec"))

    def test_does_not_hardcode_credentials(self) -> None:
        for path in (LIGHT_SERVICE, PIPELINE_SERVICE):
            with self.subTest(unit=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("DEEPSEEK_API_KEY=", text)
                self.assertNotIn("INGEST_TOKEN=", text)
                self.assertIsNone(re.search(r"sk-[A-Za-z0-9]{8,}", text))


class PipelineTimerUnitTests(unittest.TestCase):
    def test_schedules_and_targets(self) -> None:
        # 轻量轮与旧链错峰；全量轮按北京时间。判读有队列，清理也无需补跑。
        for path, target, calendar, persistent, accuracy in (
            (LIGHT_TIMER, LIGHT_SERVICE, "*:4/5", "true", "1s"),
            (PIPELINE_TIMER, PIPELINE_SERVICE, "*-*-* 23:00:00", "true", "1s"),
            (JUDGE_TIMER, JUDGE_SERVICE, "*:*:00", "false", None),
            (REPLAY_RETENTION_TIMER, REPLAY_RETENTION_SERVICE, "*-*-* *:00:00", "false", "1m"),
        ):
            with self.subTest(unit=path.name):
                sections = parse_unit(path)
                self.assertEqual(set(sections), {"Unit", "Timer", "Install"})
                timer = dict(sections["Timer"])
                self.assertEqual(len(timer), len(sections["Timer"]), "有重复的 Timer 指令")
                self.assertEqual(timer["OnCalendar"], calendar)
                self.assertEqual(timer["Persistent"], persistent)
                self.assertEqual(timer["Unit"], target.name)
                self.assertTrue(target.is_file())
                self.assertEqual(dict(sections["Install"])["WantedBy"], "timers.target")
                if accuracy is not None:
                    self.assertEqual(timer["AccuracySec"], accuracy)
                    self.assertEqual(timer["RandomizedDelaySec"], "0")
                if path in (LIGHT_TIMER, PIPELINE_TIMER):
                    self.assertNotIn("OnBootSec", path.read_text(encoding="utf-8"))
                if path == PIPELINE_TIMER:
                    self.assertIn("Asia/Shanghai", path.read_text(encoding="utf-8"))


class JudgeServiceUnitTests(unittest.TestCase):
    """判读独立服务（2026-12-10 从流水线拆出来）：只消费队列，不采集不比对。"""

    def setUp(self) -> None:
        self.text = JUDGE_SERVICE.read_text(encoding="utf-8")
        self.sections = parse_unit(JUDGE_SERVICE)

    def test_entrypoint_is_judge_only(self) -> None:
        service = dict(self.sections["Service"])
        self.assertEqual(service["Type"], "oneshot")
        self.assertEqual(service["WorkingDirectory"], "/opt/deepseek-pipeline")
        # 只消费判读队列：采集 / 比对 / 发布都不该在这个单元里跑。
        self.assertEqual(service["ExecStart"],
                         "/usr/bin/python3 -m pipeline.run --only-judge")
        self.assertNotIn("--full", self.text)

    def test_timeout_covers_a_backlog(self) -> None:
        """队列可能一次积压多条：超时必须远大于单条最慢耗时（实测 210 秒）。"""
        service = dict(self.sections["Service"])
        self.assertGreaterEqual(int(service["TimeoutStartSec"]), 3600)

    def test_can_write_the_agent_workspace(self) -> None:
        """agent 版判读要在工作目录落 old/ new/ full.diff，必须单独放行。"""
        service = dict(self.sections["Service"])
        # systemd 允许路径前加 '-' 表示目录不存在也继续启动（新机首次部署）。
        writable = [item.lstrip("-") for item in service["ReadWritePaths"].split()]
        self.assertIn("/var/lib/deepseek-pipeline", writable)
        self.assertIn("/srv/deepseek-watch/work/judge", writable)
        self.assertEqual(service["ProtectSystem"], "strict")

    def test_does_not_hardcode_credentials(self) -> None:
        self.assertNotIn("JUDGE_GATEWAY_TOKEN=", self.text)
        self.assertNotIn("INGEST_TOKEN=", self.text)


class JudgeWiringTests(unittest.TestCase):
    """判读拆成独立 unit 之后，两半必须一起装：漏装一半线上就静默不上站。

    2026-12-10 的原始问题是 sync_server.py 把 unit 加进了同步清单，但
    sync-server-apply.sh 的安装清单 / 备份清单 / timer 清单都没加 —— 同步跑完
    服务器上根本没有判读服务，而轻量轮已经带 --no-judge，事件全堆在队列里。
    """

    def setUp(self) -> None:
        self.script = APPLY_SCRIPT.read_text(encoding="utf-8")
        self.sync = SYNC_SERVER.read_text(encoding="utf-8")

    def test_judge_timer_is_managed_like_the_other_pipeline_timers(self) -> None:
        self.assertIn("deepseek-judge.timer", bash_array(self.script, "PIPELINE_TIMERS"))

    def test_both_units_are_backed_up_and_removed_on_rollback(self) -> None:
        for name in ("deepseek-judge.service", "deepseek-judge.timer"):
            self.assertIn(name, bash_array(self.script, "UNIT_NAMES"))
            self.assertIn(name, bash_array(self.script, "NEW_UNITS"))

    def test_install_loop_covers_the_judge_units(self) -> None:
        """安装列表是手写的一串 src:name：漏了就不会 install 到 /etc/systemd/system。"""
        start = self.script.index('    "deploy:deepseek-watch-push.service"')
        end = self.script.index("systemctl daemon-reload", start)
        loop = self.script[start:end]
        for name in ("deploy:deepseek-judge.service", "deploy:deepseek-judge.timer"):
            self.assertIn(f'"{name}"', loop)

    def test_running_judge_is_stopped_before_replacing_code(self) -> None:
        """判读是长跑 oneshot：换代码前必须显式停掉，否则新旧模块混跑。"""
        match = re.search(
            r"systemctl stop deepseek-pipeline\.service(.{0,400}?)>/dev/null",
            self.script, re.S)
        self.assertIsNotNone(match, "找不到停流水线服务的语句")
        self.assertIn("deepseek-judge.service", match.group(1))

    def test_judge_timer_bootstrap_respects_operator_choice(self) -> None:
        """首次部署才自动启用判读 timer；运维主动 disable / mask 的不能被覆盖。"""
        self.assertIn('judge_state=""', self.script)
        self.assertIn('[ "$judge_state" = "not-found" ]', self.script)

    def test_wait_round_finish_has_independent_budget_per_service(self) -> None:
        """三个服务各算各的等待时间：共用预算会让全量轮零等待被 SIGTERM。"""
        block = self._wait_function()
        self.assertIn("waited=0\n    while", block)
        self.assertIn("total=$((total + waited))", block)

    def _wait_function(self) -> str:
        start = self.script.index("wait_round_finish() {")
        end = self.script.index("\n}", start)
        return self.script[start:end]

    def test_wait_treats_oneshot_activating_as_running(self) -> None:
        """三个服务都是 Type=oneshot：运行中的 ActiveState 是 activating 不是 active。

        2026-12-11 的 R17 修复就是这么失效的：第 519 行只认 active，循环第一次
        检查就 break、waited 恒为 0，紧接着的 systemctl stop 照样把正在跑的轮次
        SIGTERM 掉，空记录照留。
        """
        block = self._wait_function()
        code = "\n".join(line.split("#", 1)[0] for line in block.splitlines())
        self.assertIn("activating", code, "oneshot 运行中的状态是 activating，必须等")
        for svc in ("deepseek-pipeline.service", "deepseek-pipeline-full.service",
                    "deepseek-judge.service"):
            self.assertIn(svc, code, "停服前要等的服务清单漏了 " + svc)

    def test_running_round_is_waited_before_stop(self) -> None:
        """停服前先等这一轮跑完：杀在半截会留下「已开始、无结果」的空记录。

        2026-12-11 09:39 就是这么留下一条 complete=0、没有明细的轮次记录的。
        """
        self.assertIn("wait_round_finish() {", self.script, "缺少等待函数定义")
        call_at = self.script.index("  wait_round_finish\n")
        stop_at = self.script.index("systemctl stop deepseek-pipeline.service")
        self.assertLess(call_at, stop_at, "必须先等轮次结束再停服务")
        self.assertLess(self.script.index("wait_round_finish() {"), call_at,
                        "函数要先定义再调用")
        self.assertIn("DEPLOY_WAIT_ROUND", self.script, "等待时长要能配置")

    def test_q_py_source_is_synced_as_a_required_file(self) -> None:
        """judge_agent 要从 /opt/deepseek-pipeline/tools/ 复制 q.py。"""
        match = re.search(r"^EXTRA_FILES = \((.*?)^\)", self.sync, re.S | re.M)
        self.assertIsNotNone(match, "找不到 sync_server.EXTRA_FILES")
        self.assertIn("tools/judge_query.py", match.group(1))
        self.assertIn("tools/judge_query.py", self.script)


class ReplayRetentionServiceUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = REPLAY_RETENTION_SERVICE.read_text(encoding="utf-8")
        self.sections = parse_unit(REPLAY_RETENTION_SERVICE)

    def test_oneshot_entrypoint_uses_default_root_without_path_argument(self) -> None:
        service = dict(self.sections["Service"])
        self.assertEqual(service["Type"], "oneshot")
        self.assertEqual(service["WorkingDirectory"], "/opt/deepseek-pipeline")
        self.assertEqual(
            service["ExecStart"],
            "/usr/bin/python3 -m pipeline.replay_retention --apply",
        )
        self.assertNotIn("--root", service["ExecStart"])
        self.assertNotIn("judge-replays", service["ExecStart"])
        self.assertNotIn("RemainAfterExit", self.text)
        env_lines = [value for key, value in self.sections["Service"] if key == "Environment"]
        self.assertIn("PYTHONPATH=/opt/deepseek-pipeline", env_lines)
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", env_lines)

    def test_loads_shared_env_for_threshold_and_custom_root(self) -> None:
        service = dict(self.sections["Service"])
        judge_service = dict(parse_unit(JUDGE_SERVICE)["Service"])
        self.assertEqual(service["EnvironmentFile"], judge_service["EnvironmentFile"])
        self.assertEqual(service["EnvironmentFile"], "-/opt/deepseek-pipeline/env")
        env_lines = [value for key, value in self.sections["Service"] if key == "Environment"]
        for name in ("PIPELINE_REPLAY_FAILURE_LIMIT_MIB", "PIPELINE_JUDGE_WORK_ROOT"):
            self.assertFalse(any(line.startswith(name + "=") for line in env_lines))

    def test_write_scope_is_limited_to_replay_root_and_can_clean_pi_owned_workspaces(self) -> None:
        service = dict(self.sections["Service"])
        self.assertEqual(service["ProtectSystem"], "strict")
        self.assertEqual(service["ProtectHome"], "read-only")
        self.assertEqual(service["ReadWritePaths"], "-/srv/deepseek-watch/work")
        self.assertEqual(service["UMask"], "0077")
        self.assertEqual(service["PrivateTmp"], "true")
        self.assertEqual(service["PrivateDevices"], "true")
        self.assertEqual(service["NoNewPrivileges"], "yes")
        # 索引由 root 创建、工作区归 judge_agent 所有；保留刚好能清理 judge_agent-owned 0700 目录的能力。
        self.assertEqual(
            service["CapabilityBoundingSet"],
            "CAP_DAC_OVERRIDE CAP_FOWNER",
        )
        self.assertEqual(service["AmbientCapabilities"], "")
        self.assertNotIn("User=", self.text)
        self.assertNotIn("/var/lib/deepseek-pipeline", self.text)


class ReplayRetentionWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.script = APPLY_SCRIPT.read_text(encoding="utf-8")
        self.sync = SYNC_SERVER.read_text(encoding="utf-8")

    def test_units_are_packaged_and_installed_as_optional_units(self) -> None:
        sync_match = re.search(r"^UNIT_FILES = \((.*?)^\)", self.sync, re.S | re.M)
        self.assertIsNotNone(sync_match, "找不到 sync_server.UNIT_FILES")
        units = (
            "deepseek-replay-retention.service",
            "deepseek-replay-retention.timer",
        )
        for name in units:
            self.assertIn(f"deploy/{name}", sync_match.group(1))
            self.assertIn(name, bash_array(self.script, "UNIT_NAMES"))
            self.assertIn(name, bash_array(self.script, "NEW_UNITS"))
        self.assertIn(
            "deepseek-replay-retention.timer",
            bash_array(self.script, "PIPELINE_TIMERS"),
        )
        start = self.script.index('    "deploy:deepseek-watch-push.service"')
        end = self.script.index("systemctl daemon-reload", start)
        loop = self.script[start:end]
        for name in units:
            self.assertIn(f'"deploy:{name}"', loop)
        self.assertNotIn("enable --now deepseek-replay-retention.timer", self.script)


class SystemdDirectiveWhitelistTests(unittest.TestCase):
    """新单元只使用仓库现有（线上已验证）单元出现过的指令名，防止手写拼错。"""

    def _known_directives(self) -> set[str]:
        known: set[str] = set()
        candidates = list(DEPLOY_DIR.glob("*.service")) + list(DEPLOY_DIR.glob("*.timer"))
        docwatch_deploy = DEPLOY_DIR.parent / "docwatch" / "deploy"
        candidates += list(docwatch_deploy.glob("*.service"))
        candidates += list(docwatch_deploy.glob("*.timer"))
        for path in candidates:
            if path.name.startswith(("deepseek-pipeline", "deepseek-replay-retention")):
                continue  # 不能拿被检查的文件自证
            for section in parse_unit(path).values():
                known.update(key for key, _value in section)
        return known

    # F-02：全量轮「失败重试 1 次」用的四个指令，其他单元里没有先例，显式放行。
    # F-01：内存软上限 MemoryHigh 也是新指令（其他单元只用过 MemoryMax）。
    # 其余指令仍要求能在其他单元的既有用法里找到（不能拿被检查文件自证）。
    ALLOWED_EXTRA = {
        "Restart", "RestartSec", "StartLimitIntervalSec", "StartLimitBurst",
        "MemoryHigh",
    }

    def test_new_units_only_use_verified_directives(self) -> None:
        known = self._known_directives() | self.ALLOWED_EXTRA
        self.assertTrue(known)
        for path in (
            PIPELINE_SERVICE,
            PIPELINE_TIMER,
            LIGHT_SERVICE,
            LIGHT_TIMER,
            REPLAY_RETENTION_SERVICE,
            REPLAY_RETENTION_TIMER,
        ):
            used = {key for section in parse_unit(path).values() for key, _value in section}
            self.assertEqual(used - known, set(), path.name)


class ShellStructureTests(unittest.TestCase):
    """不依赖 bash 的结构检查。

    bash -n 在 Windows 沙箱里通常被跳过；这里用关键字配平兜住「手改 shell 漏写
    fi / done / esac」这类会让部署脚本在服务器上直接语法错误的问题。
    """

    BLOCK_WORDS = ("if", "fi", "for", "while", "until", "do", "done", "case", "esac")

    def test_sync_apply_script_block_keywords_are_balanced(self) -> None:
        text = (DEPLOY_DIR / "sync-server-apply.sh").read_text(encoding="utf-8")
        counts = {word: 0 for word in self.BLOCK_WORDS}
        for raw in text.splitlines():
            code = raw.split("#", 1)[0]
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", code):
                if token in counts:
                    counts[token] += 1
        self.assertEqual(counts["if"], counts["fi"], counts)
        loops = counts["for"] + counts["while"] + counts["until"]
        self.assertEqual(loops, counts["done"], counts)
        self.assertEqual(loops, counts["do"], counts)
        self.assertEqual(counts["case"], counts["esac"], counts)


class ApplyScriptSyntaxTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "bash 不在 PATH（Windows 沙箱常见）")
    def test_bash_syntax(self) -> None:
        script = DEPLOY_DIR / "sync-server-apply.sh"
        result = subprocess.run(
            ["bash", "-n", str(script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class ReadmeTests(unittest.TestCase):
    def test_documents_new_permission_model_and_rollback(self) -> None:
        text = (DEPLOY_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("非 root 运行用户", text)
        self.assertIn("自动回滚", text)
        self.assertIn("setfacl", text)
        self.assertIn("CAP_DAC_READ_SEARCH", text)

    def test_documents_pipeline_full_timer_and_sync_scope(self) -> None:
        text = (DEPLOY_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("deepseek-pipeline-full.timer", text)
        self.assertIn("/opt/deepseek-pipeline/pipeline", text)
        self.assertIn("/var/lib/deepseek-pipeline", text)
        # 同步范围里必须写明 pipeline/ 与四个新单元。
        self.assertIn("pipeline/", text)
        self.assertIn("deepseek-pipeline-full.service", text)
        self.assertIn("deepseek-pipeline.service", text)
        # 2026-12-08 加了每日日报的两个单元，同步范围从十个变十二个
        self.assertIn("deepseek-pipeline-daily.service", text)
        # 2026-12-10 判读拆成独立服务、回放清理再加两个单元；现在是十六个。
        self.assertIn("deepseek-judge.service", text)
        self.assertIn("deepseek-replay-retention.service", text)
        self.assertIn("十六个", text)

    def test_documents_pipeline_light_round_unit(self) -> None:
        text = (DEPLOY_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("deepseek-pipeline.timer", text)
        self.assertIn("PIPELINE_ROUND_BUDGET=240", text)
        self.assertIn("只安装、不启用", text)

    def test_manual_rollback_covers_all_five_timers_and_tools(self) -> None:
        text = (DEPLOY_DIR / "README.md").read_text(encoding="utf-8")
        section = text.split("### 6.2 手动回滚当前流水线", 1)[1].split("### 6.3", 1)[0]
        for timer in ("deepseek-pipeline.timer", "deepseek-pipeline-full.timer",
                      "deepseek-pipeline-daily.timer", "deepseek-judge.timer",
                      "deepseek-replay-retention.timer"):
            self.assertIn(timer, section)
        self.assertIn("deepseek-pipeline/tools/", section)


# 假 systemctl：前 active_ticks 次报 activating（oneshot 运行中），之后报 inactive。
# sleep 也换成空实现，等待时长只体现在 waited 计数上，测试不真的睡。
_WAIT_HARNESS = r"""
set -u
log_dir="$1"
function_file="$2"
DEPLOY_WAIT_ROUND="$3"
active_ticks="$4"

systemctl() {
  printf '%s %s\n' "$1" "$2" >> "$log_dir/systemctl.log"
  local svc="$2" ticks=0 state_file="$log_dir/ticks.$2"
  if [ -f "$state_file" ]; then read -r ticks < "$state_file"; fi
  ticks=$((ticks + 1))
  printf '%s\n' "$ticks" > "$state_file"
  if [ "$ticks" -le "$active_ticks" ]; then
    printf 'activating\n'
    return 0
  fi
  printf 'inactive\n'
  return 3
}

sleep() { printf 'sleep\n' >> "$log_dir/sleep.log"; }

. "$function_file"
wait_round_finish
"""


@unittest.skipUnless(shutil.which("bash"), "bash 不在 PATH（Windows 沙箱常见）")
class WaitRoundFinishBehaviourTests(unittest.TestCase):
    """用假 systemctl 真跑 wait_round_finish：oneshot 运行中必须等。

    只验文本形状的测试抓不到这类回归——旧实现只认 active，假 systemctl 返回
    activating 时一次都不等，函数自己看起来却没有任何语法问题。
    """

    def setUp(self) -> None:
        script = APPLY_SCRIPT.read_text(encoding="utf-8")
        start = script.index("wait_round_finish() {")
        end = script.index("\n}", start) + 2
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.function_file = root / "wait-function.sh"
        self.function_file.write_bytes(script[start:end].encode("utf-8"))
        self.log_dir = root / "logs"
        self.log_dir.mkdir()
        self.harness = root / "harness.sh"
        self.harness.write_bytes(_WAIT_HARNESS.lstrip("\n").encode("utf-8"))

    def run_wait(self, *, limit: int, active_ticks: int) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["bash", str(self.harness), str(self.log_dir),
             str(self.function_file), str(limit), str(active_ticks)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        if "signal pipe" in result.stderr:
            raise unittest.SkipTest("沙箱挡了 MSYS 信号管道，bash 起不来")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def read_log(self, name: str) -> list[str]:
        path = self.log_dir / name
        if not path.exists():
            return []
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line]

    def test_waits_while_oneshot_reports_activating(self) -> None:
        result = self.run_wait(limit=4, active_ticks=2)
        self.assertEqual(len(self.read_log("sleep.log")), 6, "三个服务各等 2 轮")
        self.assertIn("已等 12s", result.stderr)
        self.assertIn("is-active deepseek-judge.service",
                      self.read_log("systemctl.log"))

    def test_does_not_wait_when_nothing_is_running(self) -> None:
        result = self.run_wait(limit=4, active_ticks=0)
        self.assertEqual(self.read_log("sleep.log"), [])
        self.assertNotIn("已等", result.stderr)


if __name__ == "__main__":
    unittest.main()
