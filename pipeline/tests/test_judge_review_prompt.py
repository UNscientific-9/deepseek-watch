"""独立事实复核任务指引测试。"""

from __future__ import annotations

import shutil
import unittest
import uuid
from pathlib import Path

from pipeline import judge_agent, judge_review_prompt

ROOT = Path(__file__).resolve().parents[2]
AUTHOR_NAV_LINE = (
    "判读规则已提供，不用再去读 `导航.md`。"
    "变化索引在下方，缺失或不全时按需补读 index.md。"
)
AUTHOR_WRITE_LINE = (
    "有证据写 `analysis.json` 并通过 check；"
    "全部缺证按导航写 `pending-evidence.json` 并停下。"
)


class JudgeReviewPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp_root = ROOT / ".tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"judge-review-prompt-{uuid.uuid4().hex[:12]}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _build_workspace(self, *, old_text: str, new_text: str) -> Path:
        workdir = self.tmp / "work"
        judge_agent.build_workspace(
            workdir,
            task_id="docs.page",
            source="docs",
            level=0,
            reasons=["页面正文变化"],
            pairs=[(
                "docs/notice.txt",
                "docs/notice.txt",
                old_text.encode("utf-8"),
                new_text.encode("utf-8"),
            )],
        )
        return workdir

    def _render_card(
        self,
        workdir: Path,
        *,
        reasons: list[str] | None = None,
        facts: dict | None = None,
    ) -> str:
        return judge_agent.render_task_card(
            "docs.page",
            "docs",
            reasons or ["页面正文变化"],
            workdir=workdir,
            facts=facts,
        )

    def test_review_card_preserves_rules_and_materials_and_removes_author_write_instructions(self) -> None:
        workdir = self._build_workspace(
            old_text="旧版第一行\n旧版第二行\n",
            new_text="新版第一行\n新版第二行\n",
        )
        facts = {
            "complete": False,
            "incomplete": [{
                "key": "docs.page/docs/notice.txt",
                "status": "fetch_failed",
                "detail": "http: 503",
            }],
            "incomplete_total": 1,
            "notes": ["核对边界"],
            "pairs": 1,
            "old_side_missing": 0,
            "new_side_missing": 0,
        }
        task_card = self._render_card(workdir, facts=facts)
        self.assertIn(AUTHOR_NAV_LINE, task_card)
        self.assertIn(AUTHOR_WRITE_LINE, task_card)
        self.assertIn(judge_agent._LEVEL_RULES, task_card)
        self.assertIn("## 本轮情况（采集事实，不是结论）", task_card)
        self.assertIn("# 变化索引", task_card)
        self.assertIn("## 完整 full.diff", task_card)

        review_card = judge_review_prompt.render_review_card(task_card)

        for preserved in (
            "# 本次判读任务",
            "- 任务：docs.page",
            "- 来源：docs",
            "- 变化线索：页面正文变化",
            "单条 bash 命令最多 ",
            "difflib",
            "全量逐字符比对",
        ):
            with self.subTest(preserved=preserved):
                self.assertIn(preserved, review_card)

        facts_start = "## 本轮情况（采集事实，不是结论）"
        level_start = "## 怎么定级"
        self.assertEqual(
            review_card[review_card.index(facts_start):review_card.index(level_start)],
            task_card[task_card.index(facts_start):task_card.index(level_start)],
        )
        self.assertEqual(review_card.count(judge_agent._LEVEL_RULES), 1)
        self.assertEqual(
            review_card[review_card.index(level_start):],
            task_card[task_card.index(level_start):],
        )
        full_diff = (workdir / "full.diff").read_text(encoding="utf-8")
        self.assertIn(full_diff, review_card)

        header = review_card[:review_card.index(facts_start)]
        for removed in (
            AUTHOR_NAV_LINE,
            AUTHOR_WRITE_LINE,
            "有证据写 `analysis.json`",
            "全部缺证按导航写 `pending-evidence.json` 并停下",
            "analysis.json",
            "pending-evidence.json",
        ):
            with self.subTest(removed=removed):
                self.assertNotIn(removed, header)
        for added in (
            "review.json",
            "verify-review",
        ):
            with self.subTest(added=added):
                self.assertIn(added, header)
        self.assertNotIn("analysis.json", review_card)
        self.assertEqual(
            review_card.count("pending-evidence.json"),
            judge_agent._LEVEL_RULES.count("pending-evidence.json"),
        )

    def test_review_card_keeps_same_named_instructions_outside_header(self) -> None:
        workdir = self._build_workspace(
            old_text=f"版本一\n{AUTHOR_NAV_LINE}\n{AUTHOR_WRITE_LINE}\n",
            new_text=f"版本二\n{AUTHOR_NAV_LINE}\n{AUTHOR_WRITE_LINE}\n",
        )
        index_path = workdir / "index.md"
        index_path.write_text(
            index_path.read_text(encoding="utf-8")
            + f"\n保留索引原文\n{AUTHOR_NAV_LINE}\n{AUTHOR_WRITE_LINE}\n",
            encoding="utf-8",
        )
        reasons = [f"保留线索 {AUTHOR_NAV_LINE} {AUTHOR_WRITE_LINE}", "页面正文变化"]
        facts = {
            "complete": True,
            "incomplete": [],
            "incomplete_total": 0,
            "notes": [f"保留备注 {AUTHOR_NAV_LINE} {AUTHOR_WRITE_LINE}"],
            "pairs": 1,
            "old_side_missing": 0,
            "new_side_missing": 0,
        }
        task_card = self._render_card(workdir, reasons=reasons, facts=facts)
        self.assertGreaterEqual(task_card.count(AUTHOR_NAV_LINE), 5)
        self.assertGreaterEqual(task_card.count(AUTHOR_WRITE_LINE), 5)

        review_card = judge_review_prompt.render_review_card(task_card)
        task_lines = task_card.splitlines()
        review_lines = review_card.splitlines()
        boundary = next(
            index for index, line in enumerate(task_lines)
            if line.startswith("## ") or line == "---"
        )
        self.assertEqual(len(review_lines), len(task_lines))
        self.assertEqual(review_lines[boundary:], task_lines[boundary:])
        for prefix in ("- 任务：", "- 来源：", "- 变化线索："):
            self.assertEqual(
                next(line for line in task_lines if line.startswith(prefix)),
                next(line for line in review_lines if line.startswith(prefix)),
            )
        header_lines = review_lines[:boundary]
        self.assertNotIn(AUTHOR_NAV_LINE, header_lines)
        self.assertNotIn(AUTHOR_WRITE_LINE, header_lines)
        self.assertEqual(
            review_card.count(AUTHOR_NAV_LINE),
            task_card.count(AUTHOR_NAV_LINE) - 1,
        )
        self.assertEqual(
            review_card.count(AUTHOR_WRITE_LINE),
            task_card.count(AUTHOR_WRITE_LINE) - 1,
        )
        self.assertIn("review.json", review_card)
        self.assertIn("verify-review", review_card)

    def test_review_instructions_trace_state_transitions_and_user_impact(self) -> None:
        instructions = judge_review_prompt.REVIEW_INSTRUCTIONS
        for required in (
            "状态按时间线核原文",
            "不得把尝试过、次数用完或回调报错写成仍失败",
            "不得把超时或忽略响应写成成功或立即返回",
            "分支逐条件代入原文",
            "用户影响做正反对照",
            "找两版原文证明用户原需做什么",
            "无受理或结果证据不能写成结果不变",
            "不写 `analysis.json`、`pending-evidence.json`、脚本或清单",
            "`pass`",
            "`correct`",
            "`rejudge`",
            "verify-review",
        ):
            with self.subTest(required=required):
                self.assertIn(required, instructions)


if __name__ == "__main__":
    unittest.main()
