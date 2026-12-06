"""按说话时长打断：连续说满时长就把识别词数门槛降到 0，停下时恢复（C56）。"""

from __future__ import annotations

import asyncio

from livekit.agents import InterruptionOptions
from structlog.testing import capture_logs

from interview.voice.barge_in import LongSpeechBargeIn


def options() -> InterruptionOptions:
    return {"enabled": True, "min_duration": 0.6, "min_words": 2}


async def test_long_speech_lowers_the_word_gate_until_the_candidate_stops() -> None:
    interruption = options()
    barge_in = LongSpeechBargeIn(0.02, interruption, lambda: True)
    with capture_logs() as logs:
        barge_in.user_started()
        await asyncio.sleep(0.05)
    assert interruption.get("min_words") == 0
    assert [e["event"] for e in logs] == ["voice_long_speech_barge_in"]
    barge_in.user_stopped()
    assert interruption.get("min_words") == 2


async def test_short_speech_keeps_the_word_gate() -> None:
    # 应答词：门槛时长之前就停下了
    interruption = options()
    barge_in = LongSpeechBargeIn(0.05, interruption, lambda: True)
    barge_in.user_started()
    await asyncio.sleep(0.01)
    barge_in.user_stopped()
    await asyncio.sleep(0.06)
    assert interruption.get("min_words") == 2


async def test_lowered_quietly_when_the_interviewer_is_not_speaking() -> None:
    # 候选人在长段回答，面试官还没开口：照样降，面试官一开口就停；但不记打断日志
    interruption = options()
    barge_in = LongSpeechBargeIn(0.01, interruption, lambda: False)
    with capture_logs() as logs:
        barge_in.user_started()
        await asyncio.sleep(0.03)
    assert interruption.get("min_words") == 0
    assert logs == []


async def test_disabled_by_zero_duration_or_no_word_gate() -> None:
    for after_s, min_words in [(0.0, 2), (0.01, 0)]:
        interruption = options()
        interruption["min_words"] = min_words
        barge_in = LongSpeechBargeIn(after_s, interruption, lambda: True)
        assert not barge_in.enabled
        barge_in.user_started()
        await asyncio.sleep(0.03)
        barge_in.user_stopped()
        assert interruption.get("min_words") == min_words
