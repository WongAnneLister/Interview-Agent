"""候选人断线后的等待（PR-39）。

LiveKit Agents 1.8.11 默认只在候选人主动离开（CLIENT_INITIATED，含刷新页面）时关掉面试官会话；
断网时会话不关，房间输入等同一身份的候选人回来后自动重新接上。worker 把 close_on_disconnect 关掉，
所有离开都交给这里统一处理：

- 离开：on_away（静默暂停、存档、打断面试官正在说的话），开始等 grace_s 秒；
- 时限内回来：取消等待，on_back（面试官“我们继续”并复述当前题目）；
- 超时：on_gone（不说收尾话直接结束，记为提前结束，用已有内容生成报告）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import structlog

log = structlog.get_logger(__name__)


class AwayWatch:
    def __init__(
        self,
        grace_s: float,
        *,
        on_away: Callable[[], None],
        on_back: Callable[[], None],
        on_gone: Callable[[], None],
    ) -> None:
        self._grace_s = grace_s
        self._on_away = on_away
        self._on_back = on_back
        self._on_gone = on_gone
        self._timer: asyncio.Task[None] | None = None
        self._gone = False

    @property
    def away(self) -> bool:
        return self._timer is not None and not self._timer.done()

    def left(self) -> None:
        if self.away or self._gone:
            return
        log.info("voice_candidate_left", grace_s=self._grace_s)
        self._on_away()
        self._timer = asyncio.create_task(self._expire(), name="voice_away_timer")

    def joined(self) -> None:
        if not self.away or self._timer is None:
            return
        self._timer.cancel()
        self._timer = None
        log.info("voice_candidate_back")
        self._on_back()

    async def _expire(self) -> None:
        await asyncio.sleep(self._grace_s)
        self._gone = True
        log.info("voice_candidate_gone", grace_s=self._grace_s)
        self._on_gone()

    async def aclose(self) -> None:
        if self._timer is not None and not self._timer.done():
            self._timer.cancel()
