"""pipeline 测试包。

大部分 fingerprint 用例验证的是「有 key 时怎么比对」；测试进程默认把
PIPELINE_FINGERPRINT_ENABLED 设为 1，保持这些用例覆盖真实分支。
开关本身的默认关闭行为由 test_config.FingerprintSwitchTests / test_compare 的
专门用例验证（它们会显式 patch 环境变量）。
"""

from __future__ import annotations

import os

os.environ.setdefault("PIPELINE_FINGERPRINT_ENABLED", "1")
