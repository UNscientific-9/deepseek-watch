"""统一的级别定义。全项目只有这一处。"""

from __future__ import annotations

LEVEL_NOISE = 0
LEVEL_MINOR = 1
LEVEL_NOTABLE = 2
LEVEL_IMPORTANT = 3

LEVEL_LABEL = {
    LEVEL_NOISE: "噪音",
    LEVEL_MINOR: "轻微",
    LEVEL_NOTABLE: "值得看",
    LEVEL_IMPORTANT: "重要",
}

# 只有 >= 这个级别才推送（邮件 / QQ）。0 级照常上站、归档，但不打扰。
PUSH_MIN_LEVEL = 1
