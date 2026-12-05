"""面试录音（PR-34）：每次语音会话录一段双方的声音，结束后转成单声道 MP3 存进对象存储。

- 录制直接复用 LiveKit Agents 的 RecorderIO：候选人声音按到达 worker 的墙钟时间、面试官声音按
  实际播出的时刻放到同一条时间轴上（被打断时只录播出的部分），每 2.5 秒编码写盘，内存只占几秒音频。
  我们自己把它接到会话的输入输出上，不用框架的 record 开关：那个开关在连 LiveKit Cloud 时会把
  录音传到 LiveKit Cloud。
- 时间对齐：录音第 0 秒换算成会话毫秒（SessionClock，与 turns.start_ms 同一时间轴）存为
  start_ms，某一轮在录音里的位置 = turn.start_ms - start_ms。
- 续面时一场面试有多段录音，每段一行 recordings。
- 原始录音是立体声（左候选人、右面试官），戴耳机听会一边一个人，所以合成单声道；两人同时说话
  时相加后限幅，不取平均（取平均会让平时只有一个人说话的段落音量减半）。
- worker 崩溃时临时目录里的这一段会丢（C50）。
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import av
import numpy as np
import structlog
from livekit.agents import AgentSession
from livekit.agents.voice.recorder_io import RecorderIO
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from interview.db.models import Recording
from interview.db.scope import bind_user
from interview.observability.tracing import span
from interview.storage.base import ObjectStore

log = structlog.get_logger(__name__)

RAW_FILE = "session.ogg"
MP3_FILE = "session.mp3"
MP3_SAMPLE_RATE = 24_000  # 语音够用；低码率下比 48 kHz 音质好
SAVE_TIMEOUT_S = 120.0  # 转码 + 上传 + 写库；30 分钟的录音转码只要几秒（C50）
CONTENT_TYPE = "audio/mpeg"
_INT_SCALE = {np.dtype(np.int16): 32768.0, np.dtype(np.int32): 2147483648.0}


class _Clock(Protocol):
    def at(self, wall_ts: float) -> int: ...


@dataclass(frozen=True, slots=True)
class Mp3Info:
    duration_ms: int
    size_bytes: int


def recording_key(user_id: uuid.UUID, interview_id: uuid.UUID, start_ms: int) -> str:
    return f"{user_id}/{interview_id}/{start_ms:09d}.mp3"


def downmix(block: np.ndarray) -> np.ndarray:
    """(声道, 采样) 的 float 数组 → (1, 采样)：各声道相加后限幅到 [-1, 1]。"""
    return np.clip(block.sum(axis=0, keepdims=True), -1.0, 1.0).astype(np.float32)


def to_mono_mp3(
    src: Path, dst: Path, *, bit_rate_kbps: int, sample_rate: int = MP3_SAMPLE_RATE
) -> Mp3Info:
    """把录音（任意声道数）合成单声道、固定码率的 MP3。CPU 密集，放线程里跑。"""
    samples = 0
    with av.open(str(src)) as source, av.open(str(dst), mode="w", format="mp3") as out:
        stream = out.add_stream("libmp3lame", rate=sample_rate, layout="mono")  # pyright: ignore[reportUnknownMemberType]
        stream.codec_context.bit_rate = bit_rate_kbps * 1000
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=sample_rate)

        def encode(frame: av.AudioFrame | None) -> None:
            nonlocal samples
            for resampled in resampler.resample(frame):
                samples += resampled.samples
                # PyAV 的类型存根里 Packet 是未指定参数的泛型
                out.mux(stream.encode(resampled))  # pyright: ignore[reportUnknownMemberType]

        for frame in source.decode(audio=0):
            raw = frame.to_ndarray()
            block = raw.astype(np.float32)
            if frame.format.is_packed:  # 交错存放：(1, 采样 × 声道) → (声道, 采样)
                block = block.reshape(-1, len(frame.layout.channels)).T
            if (scale := _INT_SCALE.get(np.dtype(raw.dtype.str))) is not None:
                block /= scale
            mono = av.AudioFrame.from_ndarray(downmix(block), format="fltp", layout="mono")
            mono.sample_rate = frame.sample_rate
            encode(mono)
        encode(None)
        out.mux(stream.encode(None))  # pyright: ignore[reportUnknownMemberType]
    return Mp3Info(duration_ms=round(samples * 1000 / sample_rate), size_bytes=dst.stat().st_size)


class SessionRecording:
    """一次语音会话的录音：attach() 接到会话上开始录，save() 停止并存进对象存储。

    任何一步失败都只记日志，不影响面试本身。
    """

    def __init__(
        self,
        clock: _Clock,
        *,
        store: ObjectStore,
        bucket: str,
        sessionmaker: async_sessionmaker[AsyncSession],
        user_id: uuid.UUID,
        interview_id: uuid.UUID,
        bit_rate_kbps: int,
    ) -> None:
        self._clock = clock
        self._store = store
        self._bucket = bucket
        self._sessionmaker = sessionmaker
        self._user_id = user_id
        self._interview_id = interview_id
        self._bit_rate_kbps = bit_rate_kbps
        self._dir: Path | None = None
        self._recorder: RecorderIO | None = None
        self.start_ms: int | None = None

    async def attach(self, session: AgentSession[None]) -> None:
        """在 Agent.on_enter 开头调用：此时房间的输入输出已就绪，开场白还没播。"""
        if self._recorder is not None:
            return
        if session.input.audio is None or session.output.audio is None:
            log.warning("voice_recording_skipped", reason="no_audio_io")
            return
        try:
            recorder = RecorderIO(agent_session=session)
            session.input.audio = recorder.record_input(session.input.audio)
            session.output.audio = recorder.record_output(session.output.audio)
            self._dir = Path(tempfile.mkdtemp(prefix="interview-recording-"))
            await recorder.start(output_path=self._dir / RAW_FILE)
        except Exception as exc:
            log.warning("voice_recording_start_failed", error=type(exc).__name__)
            self._cleanup()
            return
        self._recorder = recorder
        started_at = recorder.recording_started_at
        self.start_ms = self._clock.at(started_at) if started_at is not None else None

    async def save(self) -> Recording | None:
        """停止录制，转码、上传并写一行 recordings；没录到或失败时返回 None。"""
        recorder, self._recorder = self._recorder, None
        if recorder is None or self._dir is None or self.start_ms is None:
            self._cleanup()
            return None
        try:
            async with asyncio.timeout(SAVE_TIMEOUT_S):
                await recorder.aclose()
                return await self._upload(self._dir, self.start_ms)
        except Exception as exc:
            log.warning("voice_recording_save_failed", error=type(exc).__name__)
            return None
        finally:
            self._cleanup()

    async def _upload(self, directory: Path, start_ms: int) -> Recording | None:
        raw = directory / RAW_FILE
        if not raw.exists() or raw.stat().st_size == 0:
            log.warning("voice_recording_empty")
            return None
        mp3 = directory / MP3_FILE
        with span("recording.transcode", interview_id=str(self._interview_id)):
            info = await asyncio.to_thread(to_mono_mp3, raw, mp3, bit_rate_kbps=self._bit_rate_kbps)
        key = recording_key(self._user_id, self._interview_id, start_ms)
        data = await asyncio.to_thread(mp3.read_bytes)
        await self._store.put(self._bucket, key, data, content_type=CONTENT_TYPE)
        row = Recording(
            interview_id=self._interview_id,
            user_id=self._user_id,
            key=key,
            start_ms=start_ms,
            duration_ms=info.duration_ms,
            size_bytes=info.size_bytes,
        )
        try:
            async with self._sessionmaker() as session:
                bind_user(session.sync_session, self._user_id)
                session.add(row)
                await session.commit()
        except Exception:
            await self._store.delete(self._bucket, key)  # 不留没有记录的对象
            raise
        log.info(
            "voice_recording_saved",
            start_ms=start_ms,
            duration_ms=info.duration_ms,
            size_bytes=info.size_bytes,
        )
        return row

    def _cleanup(self) -> None:
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None
