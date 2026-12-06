"""语音层评测的纯逻辑：行为安排、判定、汇总。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import pytest

from evals.voice_metrics import (
    BehaviorCheck,
    VoiceSessionResult,
    behavior_for,
    check_backchannel,
    check_barge_in,
    check_quiet,
    percentile,
    render_markdown,
    summarize,
)


def test_schedule_puts_each_behavior_after_the_opening() -> None:
    assert [behavior_for(i) for i in range(1, 8)] == [
        "normal",
        "normal",
        "pause",
        "think",
        "backchannel",
        "barge_in",
        "normal",
    ]


def test_checks() -> None:
    assert not check_quiet("pause", 1.2, 3.0).passed  # 停顿里插进来
    assert check_quiet("pause", None, 3.0).passed
    assert check_quiet("think", 12.0, 10.0).passed
    assert not check_backchannel(0.8).passed  # 一句“嗯”就停了：误打断
    assert check_backchannel(None).passed
    assert check_barge_in(0.9).passed
    assert not check_barge_in(None).passed
    assert not check_barge_in(3.0).passed


def test_summary_and_markdown() -> None:
    done = VoiceSessionResult("en_backend", "average", "a", ended=True, report_ready=True)
    done.e2e_ms = [2000, 3000, 4000]
    done.overlaps = 1
    done.checks = [BehaviorCheck("backchannel", False, "x"), BehaviorCheck("barge_in", True, "y")]
    broken = VoiceSessionResult("en_backend", "non_native", "b", error="worker 没进房间")
    summary = summarize([done, broken])
    assert summary.completion_rate == 0.5
    assert (summary.overlaps, summary.false_interruptions) == (1, 1)
    assert summary.e2e_p50_ms == 3000
    assert (summary.checks_passed, summary.checks_total) == (1, 2)
    assert percentile([], 50) is None and percentile([5], 95) == 5
    md = render_markdown("run", [done, broken], "¥1.00")
    assert "完成率 50%" in md and "误打断 1 次" in md and "worker 没进房间" in md


def test_pause_goes_into_the_quietest_gap_near_the_middle() -> None:
    import numpy as np

    from evals.voice_run import quiet_split

    frame = 480  # 10 毫秒 @ 24 kHz、16 位
    loud = (np.ones(240, dtype="<i2") * 3000).tobytes()
    quiet = bytes(frame)
    pcm = loud * 45 + quiet + loud * 54  # 第 45 帧（45%）是词间空隙
    assert quiet_split(pcm, frame) == 45 * frame
    assert quiet_split(b"", frame) == 0


def test_cap_answer_cuts_at_a_sentence_end() -> None:
    from evals.voice_run import cap_answer

    text = "First point about the queue. " * 20
    capped = cap_answer(text, 100)
    assert len(capped) <= 100 and capped.endswith(".")
    assert cap_answer("short answer.", 100) == "short answer."


def test_recent_states_are_relative_to_the_last_change() -> None:
    from evals.voice_candidate import StateChange
    from evals.voice_run import recent_states

    states = [StateChange(10.0, "thinking"), StateChange(12.5, "speaking")]
    assert recent_states(states) == "thinking(-2.5s) → speaking(+0.0s)"
    assert recent_states([]) == "无"


class FakeInterviewer:
    """按脚本切换状态：[(几秒后, 状态), ...]。"""

    def __init__(self, script: list[tuple[float, str]]) -> None:
        from evals.voice_candidate import StateChange

        self.state: str | None = None
        self.states: list[StateChange] = []
        self._changed = asyncio.Event()

        async def play() -> None:
            start = time.monotonic()
            for at, value in script:
                await asyncio.sleep(max(0.0, start + at - time.monotonic()))
                self.state = value
                self.states.append(StateChange(time.monotonic(), value))
                self._changed.set()

        self.task = asyncio.create_task(play())

    async def wait_state(self, accept: Callable[[str | None], bool], timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while not accept(self.state):
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), deadline - time.monotonic())
            except TimeoutError:
                return False
        return True


async def test_barge_in_waits_past_a_short_transition_for_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from evals import voice_run
    from evals.voice_run import wait_sustained_speech

    monkeypatch.setattr(voice_run, "BODY_WAIT_S", 0.2)

    # 过渡语 0.05 秒 → 想 0.05 秒 → 正文：插在正文里，不落在过渡语后的空档
    interviewer = FakeInterviewer([(0.0, "speaking"), (0.05, "thinking"), (0.1, "speaking")])
    assert await wait_sustained_speech(interviewer, 0.08, 1.0)
    assert interviewer.state == "speaking" and len(interviewer.states) == 3
    # 整段回复都很短：交回话轮后不再插
    short = FakeInterviewer([(0.0, "speaking"), (0.03, "listening")])
    assert not await wait_sustained_speech(short, 0.08, 1.0)


class FakeCandidate(FakeInterviewer):
    """插话用：合成要 0.2 秒，记下发出插话时面试官的状态。"""

    def __init__(self, script: list[tuple[float, str]]) -> None:
        super().__init__(script)
        self.sent_while: str | None = None

    async def synthesize(self, text: str) -> bytes:
        await asyncio.sleep(0.2)
        return text.encode()

    def enqueue(self, pcm: bytes) -> None:
        self.sent_while = self.state

    async def drained(self) -> None:
        return None

    def first_change_after(self, since: float, values: set[str]) -> float | None:
        for change in self.states:
            if change.at >= since and change.value in values:
                return change.at - since
        return None


async def test_barge_in_is_synthesized_before_waiting_so_a_short_reply_is_not_missed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import Any, cast

    from evals import voice_run
    from evals.voice_run import interrupt_while_speaking

    monkeypatch.setattr(voice_run, "BACKCHANNEL_GRACE_S", 0.0)
    # 回复只说 0.2 秒：说满 0.1 秒再合成（0.2 秒）就落在说完之后
    candidate = FakeCandidate([(0.25, "speaking"), (0.45, "listening")])
    stopped = await interrupt_while_speaking(cast(Any, candidate), "Sorry, one more thing?", 0.1)
    assert candidate.sent_while == "speaking"
    assert stopped is not None and stopped < 0.2
