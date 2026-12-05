"""面试录音：单声道合成、MP3 转码（正弦波）、经 LiveKit RecorderIO 的时间对齐、上传与写库。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import av
import numpy as np
import pytest
from livekit import rtc
from livekit.agents.voice import io
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlite_helpers import create_tables
from test_orchestrator import INTERVIEW_ID, USER, make_plan, seed

from interview.db.models import Interview, Plan, Recording, Resume, User
from interview.db.scope import bind_user
from interview.db.session import make_sessionmaker
from interview.storage.memory import MemoryObjectStore
from interview.voice.driver import SessionClock
from interview.voice.recording import SessionRecording, downmix, recording_key, to_mono_mp3

RATE = 48_000
FRAME_S = 0.02


def tone(freq: float, seconds: float, rate: int = RATE, amp: float = 0.5) -> np.ndarray:
    t = np.arange(round(seconds * rate)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def write_stereo_ogg(path: Path, left: np.ndarray, right: np.ndarray) -> None:
    with av.open(str(path), mode="w", format="ogg") as out:
        stream = out.add_stream("libopus", rate=RATE, layout="stereo")  # pyright: ignore[reportUnknownMemberType]
        block = np.stack([left, right])
        for start in range(0, block.shape[1], 960):
            frame = av.AudioFrame.from_ndarray(
                np.ascontiguousarray(block[:, start : start + 960]), format="fltp", layout="stereo"
            )
            frame.sample_rate = RATE
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)


def decode_mono(data: bytes, tmp: Path) -> tuple[np.ndarray, int]:
    path = tmp / "decoded.mp3"
    path.write_bytes(data)
    chunks: list[np.ndarray] = []
    rate = 0
    with av.open(str(path)) as source:
        for frame in source.decode(audio=0):
            rate = frame.sample_rate
            chunks.append(frame.to_ndarray().reshape(-1).astype(np.float32))
    return np.concatenate(chunks), rate


def dominant_hz(samples: np.ndarray, rate: int) -> float:
    spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
    return float(np.fft.rfftfreq(len(samples), 1 / rate)[int(np.argmax(spectrum))])


def onset_s(samples: np.ndarray, rate: int, freq: float, *, after_s: float = 0.0) -> float:
    """freq 这个音第一次明显出现的时间（20 ms 窗）。"""
    window = round(0.02 * rate)
    t = np.arange(window) / rate
    probe = np.exp(-2j * np.pi * freq * t)
    for start in range(round(after_s * rate), len(samples) - window, window // 4):
        if abs(np.dot(samples[start : start + window], probe)) / window > 0.1:
            return start / rate
    raise AssertionError(f"{freq} Hz not found")


def test_downmix_adds_channels_and_clips() -> None:
    block = np.array([[0.5, 0.0, 0.8], [0.0, 0.25, 0.7]], dtype=np.float32)
    assert downmix(block).tolist() == [[0.5, 0.25, 1.0]]


def test_to_mono_mp3_keeps_both_speakers_at_full_volume(tmp_path: Path) -> None:
    silence = np.zeros(RATE, dtype=np.float32)
    write_stereo_ogg(
        tmp_path / "in.ogg",
        np.concatenate([tone(440, 1), silence]),  # 候选人（左）先说 1 秒
        np.concatenate([silence, tone(880, 1)]),  # 面试官（右）再说 1 秒
    )
    info = to_mono_mp3(tmp_path / "in.ogg", tmp_path / "out.mp3", bit_rate_kbps=48)
    data = (tmp_path / "out.mp3").read_bytes()
    assert info.size_bytes == len(data)
    assert abs(info.duration_ms - 2000) <= 60
    mono, rate = decode_mono(data, tmp_path)
    first, second = mono[int(0.2 * rate) : int(0.8 * rate)], mono[int(1.2 * rate) : int(1.8 * rate)]
    assert abs(dominant_hz(first, rate) - 440) < 10
    assert abs(dominant_hz(second, rate) - 880) < 10
    # 相加而不是取平均：只有一个人说话时音量不减半
    assert np.max(np.abs(first)) > 0.4
    assert np.max(np.abs(second)) > 0.4


class PacedInput(io.AudioInput):
    """像真实房间一样按实时节奏到达的输入：前 0.3 秒静音，之后是 440 Hz。"""

    def __init__(self, seconds: float) -> None:
        super().__init__(label="paced")
        self._frames = round(seconds / FRAME_S)
        self._sent = 0

    async def __anext__(self) -> rtc.AudioFrame:
        if self._sent >= self._frames:
            raise StopAsyncIteration
        await asyncio.sleep(FRAME_S)
        n = round(FRAME_S * RATE)
        start = self._sent * n
        t = (start + np.arange(n)) / RATE
        pcm = 0.5 * np.sin(2 * np.pi * 440 * t) if start >= 0.3 * RATE else np.zeros(n)
        self._sent += 1
        return rtc.AudioFrame(
            data=(pcm * 32767).astype(np.int16).tobytes(),
            sample_rate=RATE,
            num_channels=1,
            samples_per_channel=n,
        )


class Sink(io.AudioOutput):
    def __init__(self) -> None:
        super().__init__(label="sink", capabilities=io.AudioOutputCapabilities(pause=True))

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await super().capture_frame(frame)

    def flush(self) -> None:
        super().flush()

    def clear_buffer(self) -> None:
        pass


@pytest.fixture
async def sm() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await create_tables(conn, User, Resume, Interview, Plan, Recording)
    maker = make_sessionmaker(engine)
    await seed(maker, make_plan())
    yield maker
    await engine.dispose()


def make_recording(
    sm: async_sessionmaker[AsyncSession], store: Any, clock: SessionClock
) -> SessionRecording:
    return SessionRecording(
        clock,
        store=store,
        bucket="recordings",
        sessionmaker=sm,
        user_id=USER,
        interview_id=INTERVIEW_ID,
        bit_rate_kbps=48,
    )


async def test_recording_puts_both_sides_on_the_session_timeline(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    clock = SessionClock(base_ms=5000)  # 续面：会话时间从 5 秒接着走
    sink = Sink()
    session: Any = SimpleNamespace(
        input=SimpleNamespace(audio=PacedInput(1.0)), output=SimpleNamespace(audio=sink)
    )
    store = MemoryObjectStore()
    recording = make_recording(sm, store, clock)
    await recording.attach(session)
    assert recording.start_ms is not None and recording.start_ms >= 5000

    async def consume() -> None:  # 框架的 _forward_audio_task 做的事
        async for _ in session.input.audio:
            pass

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.5)
    reply_at = time.time()  # 面试官这句话开始播出的时刻
    wrapper = session.output.audio
    await wrapper.capture_frame(
        rtc.AudioFrame(
            data=(tone(880, 0.3) * 32767).astype(np.int16).tobytes(),
            sample_rate=RATE,
            num_channels=1,
            samples_per_channel=round(0.3 * RATE),
        )
    )
    wrapper.flush()
    sink.on_playback_started(created_at=reply_at)
    sink.on_playback_finished(playback_position=0.3, interrupted=False)
    await consumer
    heard_at = clock.at(reply_at)

    row = await recording.save()
    assert row is not None
    assert row.key == recording_key(USER, INTERVIEW_ID, recording.start_ms)
    mono, rate = decode_mono(store.objects[("recordings", row.key)], tmp_path)
    # 面试官的话在录音里的位置 = 它在面试时间轴上的位置 - 录音的 start_ms（误差 < 60 ms）
    assert abs(onset_s(mono, rate, 880) * 1000 - (heard_at - row.start_ms)) < 60
    # 候选人的 440 Hz 从输入的第 0.3 秒开始，录音在输入之前就开始了
    assert 0.25 < onset_s(mono, rate, 440) < 0.45
    async with sm() as db:
        bind_user(db.sync_session, USER)
        saved = (await db.scalars(select(Recording))).one()
    assert (saved.start_ms, saved.size_bytes) == (row.start_ms, row.size_bytes)


async def test_save_without_attach_or_audio_io_does_nothing(
    sm: async_sessionmaker[AsyncSession],
) -> None:
    store = MemoryObjectStore()
    recording = make_recording(sm, store, SessionClock())
    no_input: Any = SimpleNamespace(
        input=SimpleNamespace(audio=None), output=SimpleNamespace(audio=Sink())
    )
    await recording.attach(no_input)
    assert await recording.save() is None
    assert store.objects == {}


async def test_failed_insert_removes_the_uploaded_object() -> None:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)  # 没有 recordings 表
    store = MemoryObjectStore()
    recording = make_recording(make_sessionmaker(engine), store, SessionClock())
    session: Any = SimpleNamespace(
        input=SimpleNamespace(audio=PacedInput(0.4)), output=SimpleNamespace(audio=Sink())
    )
    await recording.attach(session)
    async for _ in session.input.audio:
        pass
    assert await recording.save() is None
    assert store.objects == {}
    await engine.dispose()
