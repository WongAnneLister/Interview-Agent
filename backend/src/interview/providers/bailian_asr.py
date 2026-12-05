"""百炼流式语音识别（Fun-ASR 实时，run-task / finish-task WebSocket 协议），直接用 websockets 实现。

协议（https://help.aliyun.com/zh/model-studio/fun-asr-realtime-websocket-api ）：
连接 → run-task → 等 task-started → 发二进制 PCM → finish-task
→ 收 result-generated … → task-finished。
task-finished 后连接可以复用（下一个任务用新的 task_id）；task-failed 后服务端会关闭连接。

- 一次 stream() 是一个任务；audio 结束即发送 finish-task。音频帧原样转发，调用方负责按实时节奏送入。
- run-task 参数：format=pcm、sample_rate，合并配置 STT_EXTRA_BODY（如 language_hints、
  max_sentence_silence），再合并调用参数 language_hint / hotword_list_id。默认不设 language_hints，
  让模型自动识别中英混说。
- 连接复用、预热、task-started 之前重连一次、错误映射：见 providers/dashscope_ws.py。
  出错、task-failed、调用方中途取消时关闭连接，不复用；任务中途掉线直接抛出。
- 超时（timeout_s）：建连握手、等 task-started、每次发送、发出 finish-task 之后等每条消息。
  说话过程中没有识别事件属于正常情况，不设超时，由服务端的无音频超时兜底。
- 计费时长：按任务内发送的音频时长计费（含静音，不是有效语音时长，也不是连接时长）。
  2026-10-17 实测：每个最终结果的 usage.duration 是截至该句结束的累计音频时长（取整到秒），
  最后一句之后的音频不会再报。所以取 max(最大的 usage.duration, 已发送音频时长)。
- 文本为空的识别结果（噪声、尾音）不输出，用量照常累计。
- 日志只记录 task_id、时长、错误码，不记录识别文本。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import structlog

from interview.providers.base import (
    BadResponse,
    GeneratorStream,
    STTEvent,
    STTStream,
    STTUsage,
)
from interview.providers.dashscope_ws import DashScopeTaskClient, command

log = structlog.get_logger(__name__)


@dataclass
class _TaskState:
    sample_rate: int
    sent_bytes: int = 0
    durations: list[float] = field(default_factory=list[float])

    @property
    def sent_seconds(self) -> float:
        return self.sent_bytes / 2 / self.sample_rate

    def billed_seconds(self) -> float:
        return max([*self.durations, self.sent_seconds])


# 上下文（C55）：run-task 的 payload.input.context，只有 fun-asr-realtime 支持；
# 一轮 user 文字最多 400 字符，超出的从末尾截掉（https://help.aliyun.com/zh/model-studio/fun-asr-client-events）
CONTEXT_MAX_CHARS = 400


def context_input(context: str | None) -> dict[str, Any]:
    """run-task 的 input：有上下文时带一条 user 消息，没有时是空对象（文档要求 input 必填）。"""
    text = (context or "").strip()[:CONTEXT_MAX_CHARS]
    if not text:
        return {}
    return {"context": [{"role": "user", "content": [{"type": "input_text", "text": text}]}]}


class BailianASR:
    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        url: str,
        timeout_s: float,
        extra_params: Mapping[str, Any] | None = None,
        provider: str = "bailian",
    ) -> None:
        self.provider = provider
        self.model = model
        self._extra_params = dict(extra_params or {})
        self._ws = DashScopeTaskClient(
            name="asr",
            provider=provider,
            model=model,
            api_key=api_key,
            url=url,
            timeout_s=timeout_s,
        )

    def stream(
        self,
        audio: AsyncIterable[bytes],
        *,
        sample_rate: int = 16000,
        language_hint: str | None = None,
        hotword_list_id: str | None = None,
        context: str | None = None,
    ) -> STTStream:
        params: dict[str, Any] = {"format": "pcm", "sample_rate": sample_rate}
        params.update(self._extra_params)
        if language_hint:
            params["language_hints"] = [language_hint]
        if hotword_list_id:
            params["vocabulary_id"] = hotword_list_id
        task_input = context_input(context)
        return GeneratorStream(
            lambda stream: self._ws.guarded(
                self._run(stream, audio, params, task_input, _TaskState(sample_rate))
            )
        )

    async def warmup(self) -> None:
        await self._ws.warmup()

    async def aclose(self) -> None:
        await self._ws.aclose()

    async def _run(
        self,
        stream: GeneratorStream[STTEvent, STTUsage],
        audio: AsyncIterable[bytes],
        params: dict[str, Any],
        task_input: dict[str, Any],
        state: _TaskState,
    ) -> AsyncGenerator[STTEvent]:
        task_id = uuid.uuid4().hex
        conn = await self._ws.start_task(
            task_id,
            {
                "task_group": "audio",
                "task": "asr",
                "function": "recognition",
                "model": self.model,
                "parameters": params,
                "input": task_input,
            },
        )

        async def send_audio() -> None:
            async for frame in audio:
                if not frame:
                    continue
                stream.mark_start()
                await self._ws.send(conn, frame)
                state.sent_bytes += len(frame)
            await self._ws.send(conn, command("finish-task", task_id, {"input": {}}))

        sender = asyncio.create_task(send_audio())
        reusable = False
        try:
            while True:
                header, payload = self._ws.parse(await self._ws.next_raw(conn, sender))
                event = header.get("event")
                if event == "task-finished":
                    reusable = True
                    return
                if event == "task-failed":
                    raise self._ws.task_error(header)
                if event != "result-generated":
                    continue
                result = self._to_event(payload, state)
                if result is not None:
                    stream.mark_first()
                    yield result
        finally:
            if not sender.done():
                sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            stream.usage = STTUsage(audio_seconds=state.billed_seconds())
            log.info(
                "asr_task_end",
                task_id=task_id,
                completed=reusable,
                billed_s=stream.usage.audio_seconds,
                sent_s=round(state.sent_seconds, 3),
                durations=state.durations,
            )
            if reusable:
                await self._ws.release(conn)
            else:
                await self._ws.discard(conn)

    def _to_event(self, payload: dict[str, Any], state: _TaskState) -> STTEvent | None:
        try:
            sentence: dict[str, Any] = payload["output"]["sentence"]
            if sentence.get("heartbeat"):
                return None
            usage: dict[str, Any] = payload.get("usage") or {}
            duration = usage.get("duration")
            if duration is not None:
                state.durations.append(float(duration))
            text = str(sentence.get("text") or "")
            if not text.strip():
                return None
            begin = int(sentence.get("begin_time") or 0)
            end = sentence.get("end_time")
            if end is None:  # 中间结果的 end_time 可能为空，取最后一个字的结束时间
                words: list[dict[str, Any]] = sentence.get("words") or []
                end = max((int(w.get("end_time") or begin) for w in words), default=begin)
            return STTEvent(
                kind="final" if sentence.get("sentence_end") else "partial",
                text=text,
                start_ms=begin,
                end_ms=int(end),
                language=sentence.get("language") or None,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise self._ws.error(BadResponse, "识别结果格式不正确") from exc
