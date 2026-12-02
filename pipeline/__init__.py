"""pipeline —— 重构后的统一流水线（影子运行阶段，不碰线上）。

结构：
    config.py   六个来源的定义（唯一一处）
    fetch.py    唯一的安全抓取
    compare.py  唯一的完整比对
    rules.py    唯一的规则引擎（0/1/2/3）
    store.py    唯一的存储（SQLite）
    judge.py    唯一的 AI 终审入口
    notify.py   唯一的通知出口（邮件 + QQ）
    run.py      巡检入口
"""

__version__ = "0.1.0-shadow"
