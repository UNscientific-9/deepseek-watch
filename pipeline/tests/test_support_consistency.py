"""三份 tests/support.py 必须逐字节一致（P-WC-01）。

pipeline/tests 之前缺这份垫片，15 处裸 tempfile 临时目录在 Windows 沙箱下整批
PermissionError（本地 1114 例里 211 例失败，见 TASKS.md）。垫片一旦只在某一份
目录里被改动，其它目录就会退回「本机能过、本机跑不了」的旧状态，所以这里把
3 份钉在一起。

旧链路（docwatch / webwatch / watchsite）2026-12-08 已归档，它们那份垫片随之删除；
现在只剩 deploy / tools / pipeline 三份。

改垫片时的正确做法：改一份，然后原样复制到另外 2 份；不要只改其中一份。
"""

from __future__ import annotations

import unittest
from pathlib import Path

# 仓库根：pipeline/tests/test_support_consistency.py -> parents[2]
REPO_ROOT = Path(__file__).resolve().parents[2]

# 需要垫片的测试目录；第一项作为比对基线，报错信息按这个顺序列。
SUPPORT_DIRS = ("deploy", "tools", "pipeline")

# 禁止的写法拼出来再匹配：本文件自己要写这个字符串，直接写死会把检查对象变成
# 它自己（第一次跑就是这么挂的）。
_BARE_TEMP_DIR = "tempfile" + ".TemporaryDirectory("


def _support_path(directory: str) -> Path:
    return REPO_ROOT / directory / "tests" / "support.py"


class SupportShimConsistencyTests(unittest.TestCase):
    """六份 tests/support.py 内容必须逐字节相同。"""

    def test_every_copy_exists(self) -> None:
        missing = [name for name in SUPPORT_DIRS if not _support_path(name).is_file()]
        self.assertEqual(missing, [], f"缺少 tests/support.py：{missing}")

    def test_copies_are_byte_identical(self) -> None:
        baseline = _support_path(SUPPORT_DIRS[0]).read_bytes()
        # 一致本身不代表可用：垫片必须真的提供 temp_dir / cleanup 两个入口。
        for marker in (b"def temp_dir(", b"def cleanup("):
            self.assertIn(marker, baseline, f"垫片缺少 {marker!r}")
        for name in SUPPORT_DIRS[1:]:
            with self.subTest(copy=name):
                self.assertEqual(_support_path(name).read_bytes(), baseline,
                                 f"{name} 的 support.py 与 {SUPPORT_DIRS[0]} 不一致")

    def test_pipeline_tests_never_use_bare_temporary_directory(self) -> None:
        """pipeline 测试里不许再出现裸 TemporaryDirectory()。

        这正是 P-WC-01 要消灭的写法：0o700 目录在本机沙箱里写不进也删不掉。
        """
        offenders = [path.name
                     for path in sorted((REPO_ROOT / "pipeline" / "tests").glob("test_*.py"))
                     if _BARE_TEMP_DIR in path.read_text(encoding="utf-8")]
        self.assertEqual(offenders, [], f"还在用裸 TemporaryDirectory()：{offenders}；"
                                        "改用 pipeline.tests.support 的 temp_dir() + cleanup()")
