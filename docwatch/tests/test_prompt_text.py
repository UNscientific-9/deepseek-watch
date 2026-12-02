"""docwatch 提示词回归：不确定信息只能进内部缺口区，不能写成公共叙述。

覆盖 wake.py 的 JUDGE_PROMPT 与 docwatch/AGENT.md 两份运行时模板：
- 不再出现「拿不准的写『无法确认』」这句会教模型往公共叙述里写模糊词的指令；
- 改为要求无法确认的内容写进 model_note/evidence，不进 headline/tldr/sections/what_changed。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from docwatch import wake

OLD_RULE = "拿不准的写「无法确认」"
NEW_RULE = (
    "无法确认的内容写进 model_note/evidence，"
    "不要写进 headline/tldr/sections/what_changed 等公共叙述"
)


def _args() -> SimpleNamespace:
    return SimpleNamespace(mode="normal", max_steps=12, toolbox="")


def _manifest() -> dict:
    return {
        "id": 101,
        "created_at": "2026-11-30T10:00:00+08:00",
        "mode": "normal",
        "pages_changed": 1,
        "pages_total": 58,
        "signals": [{"kind": "page_text", "page": "https://api-docs.deepseek.com/zh-cn/"}],
    }


class PromptTextTests(unittest.TestCase):
    def test_judge_prompt_uses_new_rule(self) -> None:
        self.assertNotIn(OLD_RULE, wake.JUDGE_PROMPT)
        self.assertIn(NEW_RULE, wake.JUDGE_PROMPT)

    def test_agent_md_uses_new_rule(self) -> None:
        text = Path(wake.__file__).with_name("AGENT.md").read_text(encoding="utf-8")
        self.assertNotIn(OLD_RULE, text)
        self.assertIn(NEW_RULE, text)

    def test_judge_prompt_matches_template_v3(self) -> None:
        """模板 v3（2026-11-30）的三条关键规则，两份运行时模板都要有。"""
        agent_md = Path(wake.__file__).with_name("AGENT.md").read_text(encoding="utf-8")
        for text, name in ((wake.JUDGE_PROMPT, "JUDGE_PROMPT"), (agent_md, "AGENT.md")):
            # 1) DOCS / 控制台证据区固定两行版本对比
            self.assertIn("前端哈希：原哈希 → 现哈希", text, name)
            self.assertIn("前端版本号：原版本 → 现版本", text, name)
            # 2) 禁止把字数 / 行数 / 字节数当变化写
            self.assertIn("字节", text, name)
            # 3) 纯重建只写一条版本号对比
            self.assertIn("正文无变化", text, name)

    def test_built_judge_prompt_contains_new_rule(self) -> None:
        prompt = wake.build_judge_prompt(Path("job-101"), _manifest(), _args(), 2)
        self.assertNotIn(OLD_RULE, prompt)
        self.assertIn(NEW_RULE, prompt)


if __name__ == "__main__":
    unittest.main()
