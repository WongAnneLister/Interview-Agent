"""候选人断线后的等待（PR-39）：离开即暂停，时限内回来继续，超时结束。"""

from __future__ import annotations

import asyncio

from interview.voice.reconnect import AwayWatch


def make(grace_s: float = 0.05) -> tuple[AwayWatch, list[str]]:
    calls: list[str] = []
    watch = AwayWatch(
        grace_s,
        on_away=lambda: calls.append("away"),
        on_back=lambda: calls.append("back"),
        on_gone=lambda: calls.append("gone"),
    )
    return watch, calls


async def test_back_within_the_grace_period_resumes() -> None:
    watch, calls = make(0.2)
    watch.left()
    watch.left()  # 重复的离开事件只算一次
    assert watch.away
    await asyncio.sleep(0.05)
    watch.joined()
    await asyncio.sleep(0.25)  # 计时已取消，不会再结束
    assert calls == ["away", "back"]
    assert not watch.away


async def test_not_back_in_time_ends_the_interview() -> None:
    watch, calls = make(0.05)
    watch.left()
    await asyncio.sleep(0.1)
    watch.joined()  # 已经结束：回来也不再继续
    watch.left()
    assert calls == ["away", "gone"]


async def test_joining_without_leaving_does_nothing_and_close_cancels() -> None:
    watch, calls = make(0.05)
    watch.joined()
    watch.left()
    await watch.aclose()
    await asyncio.sleep(0.1)
    assert calls == ["away"]
