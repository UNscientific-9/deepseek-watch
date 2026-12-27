"""部署 / 备份脚本共用的 SSH 连接配置。

默认值指向本机 WireGuard 隧道用的 ssh 配置（见 AGENTS.md「本机凭证与服务器连接」）：
同步、自检、备份三条链路必须用同一份，路径或主机别名只在这里改。
环境变量在调用时读取；各脚本仍在 import 时取一次值，取值时机与拆分前一致。
"""

from __future__ import annotations

import os
from pathlib import Path

CONFIG_ENV = "DEEPSEEK_SSH_CONFIG"
HOST_ENV = "DEEPSEEK_SSH_HOST"
DEFAULT_CONFIG = r"~/.ssh/config"
DEFAULT_HOST = "watch-server"


def config_path() -> Path:
    """ssh -F / scp -F 用的配置文件路径。"""
    return Path(os.environ.get(CONFIG_ENV, DEFAULT_CONFIG))


def host() -> str:
    """ssh / scp 用的主机别名。"""
    return os.environ.get(HOST_ENV, DEFAULT_HOST)
