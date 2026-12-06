"""过渡语提前合成（C8）：合成好的直接播，没合成好或失败的照常现合成。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace, TracebackType
from typing import Any
from unittest.mock import MagicMock

from livekit import rtc
from livekit.agents import NOT_GIVEN
from structlog.testing import capture_logs

from interview.voice.transition_audio import TransitionAudio
from interview.voice.worker import LiveKitSpeaker


def frame() -> rtc.AudioFrame:
    return rtc.AudioFrame(bytes(480), sample_rate=24000, num_channels=1, samples_per_channel=240)


class FakeStream:
    def __init__(self, text: str, fail: bool) -> None:
        self._text, self._fail = text, fail

    async def __aenter__(self) -> FakeStream:
        return self

    async def __aexit__(
        self, *_: type[BaseException] | BaseException | TracebackType | None
    ) -> None:
        return None

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._events()

    async def _events(self) -> AsyncIterator[Any]:
        if self._fail:
            raise RuntimeError("tts down")
        for _ in range(len(self._text)):
            yield SimpleNamespace(frame=frame())


class FakeSynthesizer:
    def __init__(self, failing: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self._failing = failing or set()

    def synthesize(self, text: str) -> Any:
        self.calls.append(text)
        return FakeStream(text, text in self._failing)


async def frames_of(audio: AsyncIterator[rtc.AudioFrame] | None) -> int:
    assert audio is not None
    return len([f async for f in audio])


async def test_prepares_each_phrase_once_and_skips_failures() -> None:
    synthesizer = FakeSynthesizer(failing={"Right."})
    prepared = TransitionAudio(synthesizer, lambda: ("I see.", "Right.", "I see.", "Okay."))
    assert prepared.audio("I see.") is None  # 还没开始合成：现合成
    with capture_logs() as logs:
        prepared.start()
        prepared.start()  # 重复调用无效
        await asyncio.sleep(0.01)
    assert synthesizer.calls == ["I see.", "Right.", "Okay."]
    assert await frames_of(prepared.audio("I see.")) == len("I see.")
    assert await frames_of(prepared.audio("I see.")) == len("I see.")  # 每次都能从头播
    assert prepared.audio("Right.") is None  # 合成失败：照常现合成
    ready = [e for e in logs if e["event"] == "transition_audio_ready"]
    assert [(e["cached"], e["phrases"]) for e in ready] == [(2, 3)]
    await prepared.aclose()


async def test_speaker_plays_prepared_audio_and_falls_back_to_live_synthesis() -> None:
    prepared = TransitionAudio(FakeSynthesizer(), lambda: ("Got it.",))
    prepared.start()
    await asyncio.sleep(0.01)
    session = MagicMock()
    speaker = LiveKitSpeaker(session, prepared=prepared)
    speaker.say("Got it.")
    speaker.say("Tell me more about the queue.")
    cached, live = session.say.call_args_list
    assert cached.args == ("Got it.",) and await frames_of(cached.kwargs["audio"]) == 7
    assert live.kwargs["audio"] is NOT_GIVEN
