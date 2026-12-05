"""语音层评测的模拟候选人（PR-38）：以普通参与者身份进 LiveKit 房间，说话、听面试官。

- 说：文字用百炼合成（和面试官不同的音色），PCM 按实时速度送进麦克风轨道。没话说时也持续送
  静音帧——没有音频帧的话面试官那边的 VAD 判断不了“停下了”。
- 听：面试官的状态读 worker 的 interview.events（listening / thinking / speaking …），
  面试官说的话读 LiveKit Agents 的 lk.transcription 字幕（和播放同步，被打断时停在打断处）。
  字幕流里也有对候选人自己的转写，按 lk.transcribed_track_id 等于自己的轨道区分开。
  方案选了读字幕而不是把面试官的音频再识别一遍：文字准确、不花钱，“说完了”的信号也明确。
- 状态变化带时间记下来，脚本行为（停顿、插话、打断）据此判断面试官的反应。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

import structlog
from livekit import rtc

from interview.providers.base import TTSProvider
from interview.voice.events import EVENTS_TOPIC

log = structlog.get_logger(__name__)

RATE = 24_000  # 合成的采样率，直接送进麦克风轨道
FRAME_SAMPLES = RATE // 100  # 10 毫秒一帧
FRAME_BYTES = FRAME_SAMPLES * 2
SILENCE = bytes(FRAME_BYTES)
TRANSCRIPTION_TOPIC = "lk.transcription"
TRACK_ATTRIBUTE = "lk.transcribed_track_id"


@dataclass(frozen=True, slots=True)
class StateChange:
    at: float  # time.monotonic()
    value: str


class VoiceCandidate:
    def __init__(self, tts: TTSProvider, *, voice: str, language: str) -> None:
        self._tts = tts
        self._voice = voice
        self._language = language
        self._room = rtc.Room()
        self._source = rtc.AudioSource(RATE, 1, queue_size_ms=100)
        self._queue: deque[bytes] = deque()
        self._drained = asyncio.Event()
        self._drained.set()
        self._pump: asyncio.Task[None] | None = None
        self._track_sid = ""
        self._tasks: set[asyncio.Task[None]] = set()
        self.state: str | None = None
        self.states: list[StateChange] = []
        self._state_changed = asyncio.Event()
        self.ended = asyncio.Event()
        self._captions: list[str] = []

    # ---- 进房间 ----

    async def join(self, url: str, token: str) -> None:
        self._room.register_text_stream_handler(EVENTS_TOPIC, self._on_events)
        self._room.register_text_stream_handler(TRANSCRIPTION_TOPIC, self._on_caption)
        await self._room.connect(url, token)
        track = rtc.LocalAudioTrack.create_audio_track("microphone", self._source)
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        publication = await self._room.local_participant.publish_track(track, options)
        self._track_sid = publication.sid
        self._pump = asyncio.create_task(self._run_pump(), name="voice_eval_pump")

    async def leave(self) -> None:
        for task in [*self._tasks, *([self._pump] if self._pump else [])]:
            task.cancel()
        await self._room.disconnect()

    def _spawn(self, work: Callable[[], Coroutine[Any, Any, None]]) -> None:
        task = asyncio.create_task(work())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---- 听 ----

    def _on_events(self, reader: rtc.TextStreamReader, _sender: str) -> None:
        async def read() -> None:
            try:
                message = json.loads(await reader.read_all())
            except (ValueError, TypeError):
                return
            if message.get("type") == "state":
                self.state = str(message.get("value"))
                self.states.append(StateChange(time.monotonic(), self.state))
                self._state_changed.set()
            elif message.get("type") == "ended":
                self.ended.set()
                self._state_changed.set()

        self._spawn(read)

    def _on_caption(self, reader: rtc.TextStreamReader, _sender: str) -> None:
        attributes = reader.info.attributes or {}
        if attributes.get(TRACK_ATTRIBUTE) == self._track_sid:
            return  # 对自己说的话的转写

        async def read() -> None:
            text = (await reader.read_all()).strip()
            if text:
                self._captions.append(text)

        self._spawn(read)

    def take_interviewer_text(self) -> str:
        """取走上次之后面试官说的话。"""
        text, self._captions = " ".join(self._captions), []
        return text

    async def wait_state(self, accept: Callable[[str | None], bool], timeout_s: float) -> bool:
        """等到状态满足 accept（或面试结束）；超时返回 False。"""
        deadline = time.monotonic() + timeout_s
        while not accept(self.state) and not self.ended.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._state_changed.clear()
            try:
                await asyncio.wait_for(self._state_changed.wait(), remaining)
            except TimeoutError:
                return False
        return True

    def first_change_after(self, since: float, values: set[str]) -> float | None:
        """since 之后第一次变成 values 里某个状态，距 since 多少秒；没有返回 None。"""
        for change in self.states:
            if change.at >= since and change.value in values:
                return change.at - since
        return None

    # ---- 说 ----

    async def synthesize(self, text: str) -> bytes:
        async def chunks() -> AsyncIterator[str]:
            yield text

        audio = bytearray()
        async with self._tts.synthesize(
            chunks(), voice=self._voice, language=self._language, sample_rate=RATE
        ) as stream:
            async for chunk in stream:
                audio.extend(chunk)
        return bytes(audio)

    def enqueue(self, pcm: bytes) -> None:
        for start in range(0, len(pcm), FRAME_BYTES):
            self._queue.append(pcm[start : start + FRAME_BYTES].ljust(FRAME_BYTES, b"\0"))
        if self._queue:
            self._drained.clear()

    def enqueue_silence(self, seconds: float) -> None:
        self.enqueue(SILENCE * round(seconds * 100))

    async def drained(self) -> None:
        """等排队的声音全部送出去。"""
        await self._drained.wait()

    async def say(self, text: str) -> None:
        self.enqueue(await self.synthesize(text))
        await self.drained()

    async def _run_pump(self) -> None:
        while True:
            chunk = self._queue.popleft() if self._queue else SILENCE
            if not self._queue:
                self._drained.set()
            frame = rtc.AudioFrame(chunk, RATE, 1, FRAME_SAMPLES)
            await self._source.capture_frame(frame)  # 队列满时等待：按实时速度送
