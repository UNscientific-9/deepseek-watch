"""判读分级策略：机械变化直接出文案，其余全部交给模型。

2026-12-10 用户拍板的分级口径（原 deep / light 两档合并为 model）：
    - direct 机械变化：GitHub Release、npm 版本、仓库提交、桌面客户端发版、模型目录、
             价格页模型版本、余额采样、手机 App 版本。这些变化的事实由比对层直接给出，
             不需要模型解释，由代码生成可发布文案（pipeline.judge_answers.direct_answer）。
    - model  其余全部：重点页面（platform.page / chat.page / harness.page）、docs.pages
             的全部页面，以及未知任务，都需要模型判读。原来 deep / light 在 finalize 里
             是逐行相同的两个分支，区分只存在于提示词、没有行为差异，已合并为一个入口。

fingerprint.fp 已有自己的 deterministic 分支（judge.finalize 在本策略之前先判指纹包），
这里也归 direct：它同样不调模型、由代码直接出文案。

未知任务一律按 model 处理：宁可多一次模型调用，也不能把可能重要的变化静默降级（D0-1）。
"""

from __future__ import annotations

from .judge_answers import _TASK_META
from .judge_base import get_field

DIRECT = "direct"
MODEL = "model"

# 机械变化：比对层已经把「变了什么」写成 detail，代码直接生成文案即可。
# 口径：数据不在页面 diff 里的才直出（指纹 / 发版 / App 版本 / 余额）。
# 2026-12-10：fingerprint.versions 已从 compare 改成 page（产 file_change 事实），
# 它现在是「判断类」——价格页改了哪一行、算不算变化，得模型读 diff 才能定。
# 留在直出里会让价格页永远落到 0 级、标题变成一条 URL，等于静默丢弃最高价值来源。
# 直出任务清单只在 judge_answers._TASK_META 维护一份：那里是文案模板的唯一定义处，
# 两处各写一份迟早会漂移（新增任务只加到一边，就会误走模型或直出失败）。
DIRECT_TASKS = frozenset(_TASK_META)


def classify(package: dict) -> str:
    """返回一条证据包的判读级别：direct（不调模型）/ model（需模型）。

    package 是 judge.build_package 的产物（dict）；缺 task_id / 形状异常都按 model 处理，
    绝不因为字段缺失就误判成 direct、跳过模型。
    """
    task_id = str(get_field(package, "task_id") or "").strip().lower()
    if task_id in DIRECT_TASKS:
        return DIRECT
    return MODEL
