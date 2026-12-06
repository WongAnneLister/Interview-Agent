"""过渡语提前合成（C8）。

候选人说完后面试官先说一句过渡语（“I see.”“嗯，明白了。”），盖住实时评估的等待。过渡语只有
固定的几句（domain/interviewer.py 的 TRANSITIONS），现合成每次要等首包（约 0.4–0.6 秒）。
这里把这场面试会用到的几句提前合成成音频帧，说的时候直接交给 session.say(audio=...)。

- 候选人第一次开口时才开始合成：合成厂商只保留一条空闲连接（providers/dashscope_ws.py），
  和开场白同时合成会抢走它、拖慢开场。候选人说第一段话的这几秒足够把几句合成完。
- 用单独的 ProviderTTS 实例：会话只订阅它自己那个 TTS 的指标，这里的合成不会被算进某一轮的
  合成首包。用量照常按 TTS 角色记账（每场约几十个字）。
- 某句还没合成好或合成失败，就照常现合成，不影响说话。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol

import structlog
from livekit import rtc
from livekit.agents import tts, utils

log = structlog.get_logger(__name__)

PHRASE_TIMEOUT_S = 10.0


class Synthesizer(Protocol):
    """ProviderTTS 的整段合成接口。"""

    def synthesize(self, text: str) -> AbstractAsyncContextManager[tts.ChunkedStream]: ...


class TransitionAudio:
    def __init__(self, synthesizer: Synthesizer, phrases: Callable[[], Sequence[str]]) -> None:
        self._tts = synthesizer
        self._phrases = phrases  # 编排器加载后才知道面试风格，所以开始合成时再取
        self._frames: dict[str, list[rtc.AudioFrame]] = {}
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """开始在后台合成；重复调用无效。"""
        if self._task is None:
            self._task = asyncio.create_task(self._fill(), name="transition_audio")

    def audio(self, text: str) -> AsyncIterator[rtc.AudioFrame] | None:
        """这句已经合成好时返回它的音频，否则 None（调用方照常现合成）。"""
        frames = self._frames.get(text)
        if frames is None:
            return None

        async def play() -> AsyncIterator[rtc.AudioFrame]:
            for frame in frames:
                yield frame

        return play()

    async def _fill(self) -> None:
        started = time.monotonic()
        phrases = list(dict.fromkeys(self._phrases()))
        for phrase in phrases:
            try:
                async with (
                    asyncio.timeout(PHRASE_TIMEOUT_S),
                    self._tts.synthesize(phrase) as stream,
                ):
                    frames = [event.frame async for event in stream]
            except Exception as exc:
                log.warning("transition_audio_failed", error=type(exc).__name__)
                continue
            if frames:
                self._frames[phrase] = frames
        log.info(
            "transition_audio_ready",
            cached=len(self._frames),
            phrases=len(phrases),
            ms=round((time.monotonic() - started) * 1000),
        )

    async def aclose(self) -> None:
        if self._task is not None:
            await utils.aio.cancel_and_wait(self._task)
