"""pipeline —— 重构后的统一流水线（影子运行阶段，不碰线上）。

结构：
    config.py   六个来源的定义（唯一一处）
    fetch.py    唯一的安全抓取
    compare.py  唯一的完整比对
    contract.py 任务比对口径指纹（部署闸门读它）
    i18n_facts.py  语言包事实索引（webpack 清单 -> 块号 / URL / 原文路径），不比对 key
    rules.py    事实工具（拼信号文本、扫敏感串），不判级
    store.py    唯一的存储（SQLite）
    judge.py    唯一的 AI 终审入口（实现拆在 judge_*.py 子模块，对外仍是 pipeline.judge.X）
    notify.py   唯一的通知出口（邮件 + QQ）
    run.py      巡检入口
"""

__version__ = "0.1.0-shadow"
