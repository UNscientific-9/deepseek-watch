"""deploy/sshconfig.py：同步 / 自检 / 备份三处共用的 SSH 配置必须同一份。

拆分前这三个脚本各写了一遍 DEEPSEEK_SSH_CONFIG 默认路径 + SSH_HOST；
这里钉住默认值、环境变量名，以及「命令拼接仍走可替换的模块级常量」。
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

DEPLOY_DIR = Path(__file__).resolve().parents[1]
ROOT = DEPLOY_DIR.parent
for _path in (DEPLOY_DIR, ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import sshconfig  # noqa: E402
import sync_server  # noqa: E402
import workspace_check  # noqa: E402
from tools import backup_weekly  # noqa: E402

DEFAULT_CONFIG = r"~/.ssh/config"


class DefaultValueTests(unittest.TestCase):
    def test_defaults_point_at_the_local_tunnel_config(self) -> None:
        self.assertEqual(sshconfig.DEFAULT_CONFIG, DEFAULT_CONFIG)
        self.assertEqual(sshconfig.DEFAULT_HOST, "watch-server")
        self.assertEqual(sshconfig.config_path(), Path(DEFAULT_CONFIG))
        self.assertEqual(sshconfig.host(), "watch-server")

    def test_environment_variable_names_are_unchanged(self) -> None:
        self.assertEqual(sshconfig.CONFIG_ENV, "DEEPSEEK_SSH_CONFIG")
        self.assertEqual(sshconfig.HOST_ENV, "DEEPSEEK_SSH_HOST")
        env = {"DEEPSEEK_SSH_CONFIG": r"E:\custom\config", "DEEPSEEK_SSH_HOST": "custombox"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(sshconfig.config_path(), Path(r"E:\custom\config"))
            self.assertEqual(sshconfig.host(), "custombox")


class ConsumerTests(unittest.TestCase):
    def test_modules_take_the_shared_defaults(self) -> None:
        for config, host in (
                (sync_server.SSH_CONFIG, sync_server.SSH_HOST),
                (workspace_check.DEFAULT_SSH_CONFIG, workspace_check.DEFAULT_SSH_HOST),
                (backup_weekly.SSH_CONFIG, backup_weekly.SSH_HOST)):
            self.assertEqual(config, Path(DEFAULT_CONFIG))
            self.assertEqual(host, "watch-server")

    def test_sync_server_builds_ssh_command_from_module_constants(self) -> None:
        with mock.patch.object(sync_server, "SSH_CONFIG", Path(r"C:\x\config")), \
                mock.patch.object(sync_server, "SSH_HOST", "box"), \
                mock.patch.object(sync_server, "run_command") as run:
            sync_server.ssh_run(["-p", "1"])
        args = run.call_args[0][0]
        self.assertEqual(args[:5], ["ssh", "-F", r"C:\x\config", "-o", "BatchMode=yes"])
        self.assertEqual(args[5], "box")
        self.assertEqual(args[6:], ["-p", "1"])

    def test_backup_builds_ssh_command_from_module_constants(self) -> None:
        with mock.patch.object(backup_weekly, "SSH_CONFIG", Path(r"C:\x\config")), \
                mock.patch.object(backup_weekly, "SSH_HOST", "box"), \
                mock.patch.object(backup_weekly, "_run") as run:
            backup_weekly._ssh("true")
        args = run.call_args[0][0]
        self.assertEqual(args[:11], ["ssh", "-F", r"C:\x\config", "-o", "BatchMode=yes",
                                     "-o", "ConnectTimeout=20",
                                     "-o", "ServerAliveInterval=30",
                                     "-o", "ServerAliveCountMax=6"])
        self.assertEqual(args[11], "box")
        self.assertEqual(args[12], "true")


if __name__ == "__main__":
    unittest.main()
