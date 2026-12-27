"""重试间隔的唯一口径：第几次失败后等多久，只在这里算。

为什么要单独一个模块（2026-12-05 收口）：
    「试几次、隔多久」原本散在 4 处代码里——publish / notify 各写一份字面相同的
    RETRY_DELAYS=(2.0,5.0) 与 RETRY_DELAYS[min(attempt-1, len-1)]，judge 与
    fetch 各写一遍线性退避 base * attempt。改退避策略要改四处，还容易只改一半。
    第 5 处 config.py 的渠道 retries / backoff 是纯数据，最终也走 fetch._with_retry。

口径（两个纯函数，不读配置、不 sleep、不记日志）：
    delay_for  按「失败后等待秒数表」取第 attempt 次失败后的等待，超出表长沿用
               最后一个——这是 publish / notify 的既有语义（补发不能越等越久）。
    linear     线性退避 base * attempt——judge / fetch 的既有语义。

调用方仍然自己持有 RETRY_DELAYS / MAX_ATTEMPTS / 基数这些模块级常量，并**作为
参数**传进来：测试靠 mock.patch.object(publish, "RETRY_DELAYS", (0, 0)) 把等待
压成 0（7 处依赖），常量搬进本模块会让这些 patch 静默失效、真跑 2 秒 + 5 秒。

onebot 的 timeout / budget 是超时预算不是重试，不并入这里。
"""

from __future__ import annotations

from typing import Sequence


def delay_for(attempt: int, delays: Sequence[float]) -> float:
    """第 attempt 次（1 起）失败后该等多久；超出表长就沿用最后一个。"""
    index = min(max(int(attempt), 1) - 1, len(delays) - 1)
    return float(delays[index])


def linear(attempt: int, base: float) -> float:
    """线性退避：第 attempt 次（1 起）失败后等 base * attempt 秒。"""
    return float(base) * max(int(attempt), 0)
