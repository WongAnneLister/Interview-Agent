"""语音 worker（livekit-agents 1.8.11）。

- build_server() 建 AgentServer：按配置的 agent_name 接 API 显式派发的任务（PR-26），
  LiveKit 地址和密钥取自配置，不依赖环境变量。CLI 入口在 voice/main.py，
  本模块导入时没有副作用，单元测试可以直接导入。
- prewarm() 在每个空闲进程里提前加载 Silero VAD、配置日志和链路追踪。
- entrypoint() 每场面试一个进程：解析派发 metadata，加载面试编排器，
  InterviewAgent 把候选人每一轮的最终转写交给 VoiceDriver（voice/driver.py），
  编排器吐出的句子经我们的合成插件说出来；不用 LiveKit 自带的大模型调用。
- 面试结束：driver 返回后 ctx.shutdown()，会话关闭并删除房间，候选人随之断开；
  on_session_end 钩子（会话关闭后、进程退出前，有 session_end_timeout）等报告写完。
  候选人中途离开：driver 被取消时 checkpoint() 存档，面试保持 in_progress（续面见 PR-39）。
- 打断（PR-31）：面试官说话时候选人开口会打断它（开场声明除外），至少说 0.6 秒、
  识别出 2 个词（中文按字）才算，单独一个“嗯”不触发；连续说满 1.5 秒不等识别也打断
  （voice/barge_in.py，C56）。没成句的插话约 2 秒后面试官接着说（LiveKit 的
  resume_false_interruption）。打断模式固定为 VAD：不让框架在 dev 模式下自动启用
  LiveKit Cloud 的打断检测（会把候选人音频发出去，同 C34）。面试官说话时候选人只说了应答词（词表
  turn_keywords.yaml 的 backchannel），这一轮不交给编排器。被打断的那段话只记录实际播出的文字
  （SpeechHandle.chat_items），截断在 driver 里做。TURN_INTERRUPTION_ENABLED=false 可关闭。
- 前端事件（PR-32，协议见 voice/events.py）：状态、阶段、当前题目、结束经 EventChannel 按顺序发给
  候选人；面试结束先把 ended 发出去再关会话。控制命令走 RPC interview.command，只接受本场候选人，
  排进 driver 的收件箱。字幕用框架自带的 lk.transcription；框架的文字输入（lk.chat）关掉，
  候选人只能用语音回答。
- 每轮指标（PR-33，口径见 voice/turn_metrics.py）：InterviewAgent 把转写交出、面试官开口、
  候选人插话、合成首包（框架的 TTSMetrics）、前台模型首 token（observed 的
  first_latency_listener）、面试官一轮的 turn_id 和打断交给 TurnRecorder；每轮导出 Prometheus
  并在后台写 turn_metrics。任务跑在子进程里，Prometheus 用 LiveKit 的多进程模式汇总，
  由主进程在 127.0.0.1:WORKER_METRICS_PORT 暴露（OBSERVABILITY_ENABLED=false 时不暴露）。
- 录音（PR-34，见 voice/recording.py）：on_enter 开头把 RecorderIO 接到会话的输入输出上，
  on_session_end 里停止录制，转成单声道 MP3 存进 recordings 桶并写一行 recordings。
  RECORDING_ENABLED=false 时不录。
- 优雅退出由 LiveKit CLI 完成（非 dev 模式）：收到停止信号后不再接新任务，
  最多等 drain_timeout_s 让进行中的面试结束。

livekit-agents 的 Agent / AgentSession 签名里有未指定类型参数的泛型（STT[Unknown] 等），
严格模式下调用它们的几处只能逐行忽略 reportUnknownMemberType。
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import structlog
from livekit import rtc
from livekit.agents import (
    NOT_GIVEN,
    Agent,
    AgentServer,
    AgentSession,
    AgentStateChangedEvent,
    JobContext,
    JobProcess,
    MetricsCollectedEvent,
    TurnHandlingOptions,
    UserInputTranscribedEvent,
    UserStateChangedEvent,
    llm,
    metrics,
    room_io,
    utils,
)
from livekit.agents.inference import TurnDetector
from livekit.agents.voice import SpeechHandle
from livekit.plugins import silero
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from interview.config import Settings, TurnSettings, get_settings
from interview.db.models import Language, TurnMetric, UsageRole
from interview.db.scope import bind_user
from interview.db.session import create_engine, make_sessionmaker
from interview.domain.orchestrator import InterviewOrchestrator
from interview.domain.orchestrator_events import (
    CommandName,
    InterviewerDone,
    OrchestratorEvent,
    WireEvent,
    orchestrator_config,
)
from interview.domain.orchestrator_store import InterviewNotFound
from interview.domain.report import ReportRunner, request_report
from interview.domain.state_machine import InterviewState, Phase
from interview.domain.turn_intents import (
    TurnKeywords,
    clean_english_transcript,
    default_keywords,
    ends_with_done,
    is_backchannel,
    load_keywords,
)
from interview.logging import configure_logging
from interview.observability.tracing import init_tracing
from interview.providers.observed import CallContext, first_latency_listener
from interview.providers.registry import ProviderRegistry
from interview.storage.s3 import S3ObjectStore
from interview.voice.barge_in import LongSpeechBargeIn
from interview.voice.driver import Playout, SentenceSink, SessionClock, Speaker, VoiceDriver
from interview.voice.events import (
    COMMAND_METHOD,
    EVENTS_TOPIC,
    VoiceEvents,
    parse_command,
)
from interview.voice.reconnect import AwayWatch
from interview.voice.recording import SAVE_TIMEOUT_S as RECORDING_SAVE_TIMEOUT_S
from interview.voice.recording import SessionRecording
from interview.voice.session import DispatchMetadata, candidate_identity
from interview.voice.stt_plugin import ProviderSTT
from interview.voice.transition_audio import TransitionAudio
from interview.voice.tts_plugin import ProviderTTS
from interview.voice.turn_metrics import TurnRecorder, TurnSample, observe
from interview.voice.turn_policy import (
    Endpointing,
    TurnKind,
    adjust_for_transcript,
    classify,
    endpointing_for,
)

log = structlog.get_logger(__name__)

# 报告生成之外再给的余量（秒）：存档、等用量写库
SESSION_END_MARGIN_S = 60
# 发一条前端事件最多等多久（候选人已离开时不卡住）；收尾时最多等多久把排队的发完
EVENT_SEND_TIMEOUT_S = 5.0
EVENT_DRAIN_TIMEOUT_S = 10.0
METRIC_WRITE_TIMEOUT_S = 10.0
# 多进程 Prometheus 的数据目录；worker 启动时由 LiveKit 清空
PROMETHEUS_MULTIPROC_DIR = Path(tempfile.gettempdir()) / "interview-worker-prometheus"


class TurnMetricWriter:
    """每轮指标：导出 Prometheus、记日志，并在后台写 turn_metrics；写库失败只记日志。"""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        user_id: uuid.UUID,
        interview_id: uuid.UUID,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._user_id = user_id
        self._interview_id = interview_id
        self._tasks: set[asyncio.Task[None]] = set()

    def write(self, sample: TurnSample) -> None:
        observe(sample)
        log.info(
            "voice_turn_metrics",
            **{k: v for k, v in asdict(sample).items() if k != "turn_id"},
        )
        task = asyncio.create_task(self._insert(sample), name="voice_turn_metric")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _insert(self, sample: TurnSample) -> None:
        try:
            async with asyncio.timeout(METRIC_WRITE_TIMEOUT_S), self._sessionmaker() as session:
                bind_user(session.sync_session, self._user_id)
                session.add(
                    TurnMetric(
                        interview_id=self._interview_id, user_id=self._user_id, **asdict(sample)
                    )
                )
                await session.commit()
        except Exception as exc:
            log.warning("voice_turn_metric_write_failed", error=type(exc).__name__)

    async def aclose(self) -> None:
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=METRIC_WRITE_TIMEOUT_S)


class EventChannel:
    """按顺序把前端事件发到房间（文本流 interview.events）；发不出去只记日志。"""

    def __init__(self, send: Callable[[str], Awaitable[object]]) -> None:
        self._send = send
        self._queue: asyncio.Queue[WireEvent | None] = asyncio.Queue()
        self._task = asyncio.create_task(self._run(), name="voice_events")

    @classmethod
    def for_room(cls, room: rtc.Room) -> EventChannel:
        return cls(lambda text: room.local_participant.send_text(text, topic=EVENTS_TOPIC))

    def send(self, event: WireEvent) -> None:
        if not self._task.done():
            self._queue.put_nowait(event)

    async def _run(self) -> None:
        while (event := await self._queue.get()) is not None:
            try:
                await asyncio.wait_for(self._send(event.model_dump_json()), EVENT_SEND_TIMEOUT_S)
            except Exception as exc:
                log.warning(
                    "voice_event_send_failed", kind=type(event).__name__, error=type(exc).__name__
                )

    async def aclose(self) -> None:
        """发完已排队的再停（最多 EVENT_DRAIN_TIMEOUT_S）；可重复调用。"""
        if self._task.done():
            return
        self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(asyncio.shield(self._task), EVENT_DRAIN_TIMEOUT_S)
        except TimeoutError:
            await utils.aio.cancel_and_wait(self._task)


class _HandlePlayout:
    def __init__(self, handle: SpeechHandle) -> None:
        self._handle = handle

    async def wait(self) -> None:
        await self._handle.wait_for_playout()

    @property
    def interrupted(self) -> bool:
        return self._handle.interrupted

    @property
    def spoken(self) -> str:
        # 框架把实际播出的部分（被打断时截到打断处）作为一条助手消息记进 chat_items
        return "".join(
            item.text_content or ""
            for item in self._handle.chat_items
            if isinstance(item, llm.ChatMessage) and item.role == "assistant"
        )

    def interrupt(self) -> None:
        self._handle.interrupt(force=True)

    def on_done(self, callback: Callable[[Playout], None]) -> None:
        self._handle.add_done_callback(lambda _: callback(self))


class _QueueSink:
    """一段边生成边说的话：句子进队列，session.say() 从队列里读。"""

    def __init__(self, session: AgentSession[None], *, interruptible: bool) -> None:
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        handle = session.say(  # pyright: ignore[reportUnknownMemberType]
            self._texts(), allow_interruptions=interruptible
        )
        self._playout = _HandlePlayout(handle)

    async def _texts(self) -> AsyncIterator[str]:
        while (sentence := await self._queue.get()) is not None:
            yield sentence

    @property
    def playout(self) -> Playout:
        return self._playout

    def push(self, sentence: str) -> None:
        self._queue.put_nowait(sentence)

    def close(self) -> Playout:
        self._queue.put_nowait(None)
        return self._playout


class LiveKitSpeaker:
    def __init__(
        self,
        session: AgentSession[None],
        *,
        interruptions: bool = True,
        prepared: TransitionAudio | None = None,
    ) -> None:
        self._session = session
        self._interruptions = interruptions  # TURN_INTERRUPTION_ENABLED
        self._prepared = prepared  # 提前合成好的过渡语（C8）

    def say(self, text: str, *, interruptible: bool = True) -> Playout:
        audio = self._prepared.audio(text) if self._prepared is not None else None
        handle = self._session.say(  # pyright: ignore[reportUnknownMemberType]
            text,
            audio=audio if audio is not None else NOT_GIVEN,
            allow_interruptions=interruptible and self._interruptions,
        )
        return _HandlePlayout(handle)

    def stream(self) -> SentenceSink:
        return _QueueSink(self._session, interruptible=self._interruptions)


StateCallback = Callable[[InterviewState | None], None]


class TurnTaker:
    """按编排器状态切换“停顿多久算说完”（PR-30），候选人说的过程中再按听到的话调整（C56）。

    参数变了才下发，并记日志便于调参（不记原话）。
    """

    def __init__(
        self,
        settings: TurnSettings,
        apply: Callable[[Endpointing], None],
        keywords: TurnKeywords | None = None,
    ) -> None:
        self._settings = settings
        self._apply = apply
        self._keywords = keywords or default_keywords()
        self._kind: TurnKind = "open"
        self._current = endpointing_for("open", settings)  # 会话按开放回答的参数启动

    def _set(self, endpointing: Endpointing) -> bool:
        if endpointing == self._current:
            return False
        self._current = endpointing
        self._apply(endpointing)
        return True

    def heard(self, transcript: str) -> None:
        """候选人这一轮到目前为止的转写（含中间结果）。"""
        endpointing = adjust_for_transcript(self._kind, transcript, self._settings, self._keywords)
        if self._set(endpointing):
            log.info(
                "turn_policy_adjusted",
                kind=self._kind,
                min_delay=endpointing.min_delay,
                max_delay=endpointing.max_delay,
            )

    def reset(self) -> None:
        """这一轮提交了：回到按面试官上一句定的参数。"""
        self._set(endpointing_for(self._kind, self._settings))

    def update(self, state: InterviewState | None) -> None:
        kind = self._kind = classify(state)
        endpointing = endpointing_for(kind, self._settings)
        if not self._set(endpointing):
            return
        directive = state.last_directive if state is not None else None
        log.info(
            "turn_policy_applied",
            kind=kind,
            min_delay=endpointing.min_delay,
            max_delay=endpointing.max_delay,
            directive=directive.kind if directive is not None else None,
            phase=state.phase.value if state is not None else None,
        )


class InterviewAgent(Agent):
    def __init__(
        self,
        clock: SessionClock,
        *,
        make_driver: Callable[[Speaker, StateCallback], VoiceDriver],
        on_ended: Callable[[], Awaitable[None]],
        turn: TurnSettings,
        keywords: TurnKeywords,
        events: VoiceEvents | None = None,
        recorder: TurnRecorder | None = None,
        recording: SessionRecording | None = None,
        language: Language = Language.ZH,
        transitions: TransitionAudio | None = None,
    ) -> None:
        super().__init__(instructions="interview")  # pyright: ignore[reportUnknownMemberType]
        self._clock = clock
        self._make_driver = make_driver
        self._on_ended = on_ended
        self._turn = turn
        self._keywords = keywords
        self._events = events
        self._recorder = recorder
        self._recording = recording
        self._language = language
        self._transitions = transitions
        # 识别的最终结果晚到（C55）：这一轮还没提交时先记下，提交时直接换掉；已提交的交给编排器更正
        self._pending_corrections: list[tuple[str, str]] = []
        self._last_committed = ""
        self._session: AgentSession[None] | None = None
        self._done_requested = False  # 本轮已经因为“我说完了”提前结束过
        self._driver: VoiceDriver | None = None
        self._task: asyncio.Task[None] | None = None
        self._speech_started_ms: int | None = None
        self._stopped_at: float | None = None  # 候选人最近一次停下说话的墙钟时间，用来量延迟
        self._agent_speaking = False
        self._overlapped = False  # 候选人这一轮是在面试官说话时开口的
        self._turns: TurnTaker | None = None
        self._barge_in: LongSpeechBargeIn | None = None
        self._finals: list[str] = []  # 这一轮已经定下来的识别结果，按句

    async def on_enter(self) -> None:
        session: AgentSession[None] = self.session  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if self._recording is not None:
            # 房间的输入输出此时已就绪、开场白还没播：与框架自己接录音的时机相同
            await self._recording.attach(session)
        session.on("user_state_changed", self._on_user_state)  # pyright: ignore[reportUnknownMemberType]
        session.on("agent_state_changed", self._on_agent_state)  # pyright: ignore[reportUnknownMemberType]
        session.on("user_input_transcribed", self._on_transcript)  # pyright: ignore[reportUnknownMemberType]
        session.on("metrics_collected", self._on_metrics)  # pyright: ignore[reportUnknownMemberType]
        self._session = session

        def apply(endpointing: Endpointing) -> None:
            session.update_options(
                endpointing_opts={
                    "min_delay": endpointing.min_delay,
                    "max_delay": endpointing.max_delay,
                }
            )

        turns = self._turns = TurnTaker(self._turn, apply, self._keywords)
        self._barge_in = LongSpeechBargeIn(
            self._turn.interruption_long_speech_s,
            session.options.interruption,
            lambda: self._agent_speaking,
        )
        events = self._events

        def on_state(state: InterviewState | None) -> None:
            turns.update(state)
            if events is not None:
                events.state(state)

        speaker = LiveKitSpeaker(
            session, interruptions=self._turn.interruption_enabled, prepared=self._transitions
        )
        self._driver = self._make_driver(speaker, on_state)
        self._task = asyncio.create_task(self._drive(self._driver), name="voice_driver")

    async def _drive(self, driver: VoiceDriver) -> None:
        # 只在这个任务里（编排器的调用都在其中发起）收前台模型的首 token
        first_latency_listener.set(self._on_first_latency)
        try:
            finished = await driver.run()
        except Exception:
            # 原来异常留在任务里没人取，面试官就此不说话、也没有日志（C62）
            log.exception("voice_driver_failed")
            raise
        if finished:
            if self._events is not None:
                self._events.ended()
            await self._on_ended()

    def command(self, name: CommandName) -> bool:
        """前端的控制命令；driver 还没起来时返回 False。"""
        if self._driver is None:
            return False
        log.info("voice_command", command=name)
        self._driver.command(name)
        return True

    def _on_first_latency(self, role: UsageRole, ms: float) -> None:
        if role is UsageRole.FRONT and self._recorder is not None:
            self._recorder.first_token(ms)

    def _on_metrics(self, event: MetricsCollectedEvent) -> None:
        report = event.metrics
        if (
            isinstance(report, metrics.TTSMetrics)
            and not report.cancelled
            and report.ttfb >= 0
            and self._recorder is not None
        ):
            self._recorder.tts_ttfb(report.ttfb)

    def _on_user_state(self, event: UserStateChangedEvent) -> None:
        if event.new_state == "speaking" and self._agent_speaking and self._recorder is not None:
            self._recorder.spoke_over(event.created_at)
        if event.new_state == "speaking" and self._speech_started_ms is None:
            self._speech_started_ms = self._clock.at(event.created_at)
            self._overlapped = self._agent_speaking
        if event.old_state == "speaking" and event.new_state == "listening":
            self._stopped_at = event.created_at
        if event.new_state == "speaking" and self._transitions is not None:
            self._transitions.start()  # 开场白已经说完，合成连接空出来了
        if self._barge_in is not None:
            if event.new_state == "speaking":
                self._barge_in.user_started()
            elif event.old_state == "speaking":
                self._barge_in.user_stopped()

    def _on_transcript(self, event: UserInputTranscribedEvent) -> None:
        if event.is_final:
            self._finals.append(event.transcript)
        if self._turns is not None:
            heard = self._finals if event.is_final else [*self._finals, event.transcript]
            self._turns.heard(" ".join(heard))
        # 候选人说“我说完了 / that's all”：不再等停顿判定，立即结束本轮（PR-30）
        if self._done_requested or self._session is None:
            return
        if ends_with_done(event.transcript, self._keywords):
            self._done_requested = True
            log.info("turn_done_phrase", is_final=event.is_final)
            self._session.commit_user_turn()

    def _on_agent_state(self, event: AgentStateChangedEvent) -> None:
        self._agent_speaking = event.new_state == "speaking"
        if self._events is not None:
            self._events.speaking(self._agent_speaking)
        # 一轮的体感延迟：候选人停下 → 面试官开口（过渡语或正文），C8 / PR-33
        if event.new_state != "speaking":
            return
        since: float | None = None
        if self._stopped_at is not None:
            since = event.created_at - self._stopped_at
            log.info("voice_reply_started", since_user_stopped_ms=round(since * 1000))
            self._stopped_at = None
        if self._recorder is not None:
            self._recorder.reply_started(at=event.created_at, since_user_stopped_s=since)

    def candidate_away(self) -> None:
        """候选人断线（PR-39）：打断面试官正在说的话，静默暂停。"""
        self._speech_started_ms = None  # 没说完的这一轮作废，定时检查不再等它
        self._overlapped = False
        self._end_turn()
        if self._barge_in is not None:
            self._barge_in.user_stopped()
        if self._session is not None:
            self._session.interrupt(force=True)
        if self._driver is not None:
            self._driver.candidate_away()

    def candidate_back(self) -> None:
        """候选人在等待时限内回来：面试官“我们继续”并复述当前题目。"""
        if self._driver is not None:
            self._driver.command("resume")

    def candidate_gone(self) -> None:
        """断线超过等待时限：结束面试，用已有内容生成报告。"""
        if self._driver is not None:
            self._driver.abandon()

    def _end_turn(self) -> None:
        self._finals = []
        if self._turns is not None:
            self._turns.reset()

    def user_in_turn(self) -> bool:
        """候选人开口了、这一轮还没提交（中途停顿也算在内）。"""
        return self._speech_started_ms is not None

    def on_stt_correction(self, old: str, new: str) -> None:
        """识别插件回调：顶替用的中间结果 old，晚到的最终结果 new。"""
        if self._language == Language.EN:
            old, new = clean_english_transcript(old), clean_english_transcript(new)
        if not old or not new or old == new or self._driver is None:
            return
        if old in self._last_committed:
            self._driver.correct_turn(old, new)
        else:
            self._pending_corrections.append((old, new))

    def _apply_pending_corrections(self, text: str) -> str:
        pending, self._pending_corrections = self._pending_corrections, []
        for old, new in pending:
            at = text.rfind(old)
            if at >= 0:
                text = text[:at] + new + text[at + len(old) :]
                log.info("voice_turn_corrected_before_commit")
        return text

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        text = (new_message.text_content or "").strip()
        started, self._speech_started_ms = self._speech_started_ms, None
        overlapped, self._overlapped = self._overlapped, False
        self._done_requested = False
        self._end_turn()
        if self._language == Language.EN:
            # 去掉中文语气字、日文假名（C55）；整句只有语气字时不算一轮回答
            text = clean_english_transcript(text)
            if not text and self._driver is not None:
                log.info("voice_filler_ignored")
                self._driver.backchannel_ignored()
                return
        text = self._apply_pending_corrections(text)
        if not text or self._driver is None:
            return
        if overlapped and is_backchannel(text, self._keywords):
            # 面试官说话时的“嗯”“对”：不是回答，不交给编排器（只记动作，不记原话）
            log.info("voice_backchannel_ignored")
            self._driver.backchannel_ignored()
            return
        end_ms = self._clock.now_ms()
        if self._recorder is not None:
            report = new_message.metrics
            self._recorder.begin(
                eou_s=report.get("end_of_turn_delay"), stt_s=report.get("transcription_delay")
            )
        if self._stopped_at is not None:
            log.info(
                "voice_turn_committed",
                since_user_stopped_ms=round((time.time() - self._stopped_at) * 1000),
            )
        # 交给 driver 就返回：评估和面试官生成在 driver 里跑，不挡住框架处理下一轮
        self._last_committed = text
        self._driver.user_turn(text, end_ms if started is None else started, end_ms)

    async def stop(self) -> None:
        """会话结束后调用：取消还在跑的 driver，等它存档（driver 的 finally）。"""
        if self._task is not None and not self._task.done():
            await utils.aio.cancel_and_wait(self._task)
        if self._recorder is not None:
            self._recorder.flush()  # 最后一轮


def turn_handling(settings: Settings, language: str = "zh") -> TurnHandlingOptions:
    """会话开始时按开放回答的停顿参数（TURN_OPEN_*），之后由 TurnTaker 按题型切换。

    轮次检测用 livekit-agents 1.8.11 的音频模型 TurnDetector(version="v1-mini")：
    本机推理（livekit-local-inference 自带权重，不用下载），不连 LiveKit Cloud
    （"v1" 才走云端，会把候选人音频发出去），支持中英文。执行文档写的 MultilingualModel
    在这个版本已标为 deprecated。TURN_DETECTOR_ENABLED=false 时只靠静音判断。
    英文面试用 TURN_OPEN_*_EN_S（C55）。
    """
    turn = settings.turn.for_language(language)
    options = TurnHandlingOptions(
        endpointing={"min_delay": turn.open_min_delay_s, "max_delay": turn.open_max_delay_s},
        # PR-31：短于 min_duration、少于 min_words 个词（中文按字）的插话不打断；
        # 打断后约 2 秒没成句就从停下的地方接着说
        interruption={
            "enabled": turn.interruption_enabled,
            "min_duration": turn.interruption_min_duration_s,
            "min_words": turn.interruption_min_words,
            "resume_false_interruption": True,
            # 固定按声音判断：不写时 dev 模式会自动启用 LiveKit Cloud 的打断检测，
            # 候选人音频会出本机（同 C34）
            "mode": "vad",
        },
    )
    if turn.detector_enabled:
        options["turn_detection"] = TurnDetector(version="v1-mini")
    return options


def command_handler(
    agent: InterviewAgent, candidate: str
) -> Callable[[rtc.RpcInvocationData], Awaitable[str]]:
    """RPC interview.command 的处理函数：只接受本场候选人，载荷不合法回 400。"""

    async def handle(data: rtc.RpcInvocationData) -> str:
        if data.caller_identity != candidate:
            raise rtc.RpcError(403, "forbidden")
        try:
            name = parse_command(data.payload)
        except ValueError:
            raise rtc.RpcError(400, "invalid command") from None
        if not agent.command(name):
            raise rtc.RpcError(409, "interview not started")
        return "ok"

    return handle


@dataclass
class _JobState:
    """一个任务进程里 on_session_end 要收尾的对象（一个进程只跑一场面试）。"""

    agent: InterviewAgent | None
    reports: ReportRunner
    metrics: TurnMetricWriter | None = None
    recording: SessionRecording | None = None


def build_server(settings: Settings) -> AgentServer:
    livekit = settings.livekit
    exported = settings.observability.enabled
    server = AgentServer(
        ws_url=livekit.url,
        api_key=livekit.api_key.get_secret_value(),
        api_secret=livekit.api_secret.get_secret_value(),
        setup_fnc=prewarm,
        num_idle_processes=livekit.worker_idle_processes,
        drain_timeout=livekit.drain_timeout_s,
        load_threshold=livekit.load_threshold,
        session_end_timeout=max(settings.report.total_timeout_s, RECORDING_SAVE_TIMEOUT_S)
        + SESSION_END_MARGIN_S,
        host="127.0.0.1",  # 健康检查和 /metrics 只给本机（VPS 上的 Prometheus 经隧道来抓）
        prometheus_port=settings.metrics.worker_metrics_port if exported else None,
        prometheus_multiproc_dir=str(PROMETHEUS_MULTIPROC_DIR) if exported else None,
    )
    server.rtc_session(entrypoint, agent_name=livekit.agent_name, on_session_end=on_session_end)
    return server


def prewarm(proc: JobProcess) -> None:
    settings = get_settings()
    configure_logging(level=settings.app.log_level, fmt=settings.app.log_format)
    init_tracing(
        "worker", settings.observability, settings.langfuse, environment=settings.app.app_env
    )
    proc.userdata["vad"] = silero.VAD.load()


async def on_session_end(ctx: JobContext) -> None:
    job = ctx.proc.userdata.pop("job", None)
    if not isinstance(job, _JobState):
        return
    if job.agent is not None:
        await job.agent.stop()
    if job.metrics is not None:
        await job.metrics.aclose()
    # 录音存储（失败只记日志）和等报告写完（最长 REPORT_TOTAL_TIMEOUT_S）同时进行，
    # 总时长不超过 session_end_timeout
    await asyncio.gather(
        job.recording.save() if job.recording is not None else asyncio.sleep(0),
        job.reports.aclose(),
    )


async def entrypoint(ctx: JobContext) -> None:
    try:
        meta = DispatchMetadata.parse(ctx.job.metadata)
    except ValidationError:
        # 不记录 metadata 原文：只可能来自我们签发的 token，格式不对说明版本不一致
        log.error("voice_dispatch_metadata_invalid", room=ctx.room.name)
        ctx.shutdown("invalid dispatch metadata")
        return
    structlog.contextvars.bind_contextvars(interview_id=str(meta.interview_id))

    settings = get_settings()
    engine = create_engine(settings.db.url.get_secret_value(), db=settings.db)
    sessionmaker = make_sessionmaker(engine)
    registry = ProviderRegistry(settings.providers, sessionmaker=sessionmaker)
    job = _JobState(agent=None, reports=ReportRunner(sessionmaker, registry, settings.report))
    ctx.proc.userdata["job"] = job

    async def close() -> None:
        await registry.aclose()  # 先等后台用量写完
        await engine.dispose()

    ctx.add_shutdown_callback(close)

    async def on_ended(interview_id: object) -> None:
        await request_report(meta.interview_id, user_id=meta.user_id, runner=job.reports)

    try:
        orchestrator = await InterviewOrchestrator.load(
            interview_id=meta.interview_id,
            user_id=meta.user_id,
            sessionmaker=sessionmaker,
            providers=registry,
            config=orchestrator_config(settings.turn),
            on_ended=on_ended,
        )
    except InterviewNotFound:
        log.error("voice_interview_not_found")
        ctx.shutdown("interview not found")
        return
    state = orchestrator.state
    if state is not None and state.phase is Phase.ENDED:
        await orchestrator.checkpoint()  # 上次进入 ended 后没来得及收尾：补做
        await orchestrator.aclose()
        ctx.shutdown("interview already ended")
        return

    def call(role: UsageRole) -> CallContext:
        return CallContext(user_id=meta.user_id, interview_id=meta.interview_id, usage_role=role)

    stt = ProviderSTT(
        registry.stt(call(UsageRole.ASR)),
        language=meta.language,
        language_hint=settings.providers.stt.language_hint(meta.language.value),
        debug_dir=settings.livekit.debug_audio_dir,
    )
    tts = ProviderTTS(
        registry.tts(call(UsageRole.TTS)),
        language=meta.language,
        voice=settings.providers.tts.voice_for(meta.language.value) or None,
    )
    # 进房前建好厂商连接，避免把建连时间算进第一句的延迟（C8）
    stt.prewarm()
    tts.prewarm()
    transitions = TransitionAudio(
        ProviderTTS(
            registry.tts(call(UsageRole.TTS)),
            language=meta.language,
            voice=settings.providers.tts.voice_for(meta.language.value) or None,
        ),
        lambda: orchestrator.transition_phrases,
    )
    ctx.add_shutdown_callback(transitions.aclose)

    channel = EventChannel.for_room(ctx.room)
    ctx.add_shutdown_callback(channel.aclose)
    events = VoiceEvents(channel.send, lambda: orchestrator.current_question)
    job.metrics = TurnMetricWriter(
        sessionmaker, user_id=meta.user_id, interview_id=meta.interview_id
    )
    recorder = TurnRecorder(job.metrics.write, overlap_window_s=settings.turn.overlap_window_s)

    def relay(event: OrchestratorEvent) -> None:
        events.relay(event)
        if isinstance(event, InterviewerDone):
            recorder.interviewer_turn(event.turn_id)

    async def hang_up() -> None:
        await channel.aclose()  # ended 发出去再关房间，前端据此去报告页
        ctx.shutdown("interview ended")

    clock = SessionClock(state.clock_ms if state is not None else 0)
    if settings.recording.enabled:
        job.recording = SessionRecording(
            clock,
            store=S3ObjectStore(settings.s3),
            bucket=settings.s3.bucket_recordings,
            sessionmaker=sessionmaker,
            user_id=meta.user_id,
            interview_id=meta.interview_id,
            bit_rate_kbps=settings.recording.bit_rate_kbps,
        )
    agent = InterviewAgent(
        clock,
        make_driver=lambda speaker, on_state: VoiceDriver(
            orchestrator,
            speaker,
            clock,
            language=meta.language,
            tick_interval_s=settings.app.ws_tick_interval_s,
            on_state=on_state,
            on_event=relay,
            on_busy=events.busy,
            on_interrupted=recorder.interrupted,
            user_in_turn=lambda: job.agent is not None and job.agent.user_in_turn(),
        ),
        on_ended=hang_up,
        turn=settings.turn.for_language(meta.language.value),
        keywords=load_keywords(settings.turn.keywords_file),
        events=events,
        recorder=recorder,
        recording=job.recording,
        language=meta.language,
        transitions=transitions,
    )
    job.agent = agent
    stt.on_correction = agent.on_stt_correction
    stt.context = orchestrator.asr_context
    session = AgentSession[None](
        vad=ctx.proc.userdata["vad"],
        stt=stt,
        tts=tts,
        turn_handling=turn_handling(settings, meta.language.value),
        # 口语规范化（speech_text）已经去掉 markdown；框架的 markdown 过滤在流式文本里会先压住片段
        tts_text_transforms=["filter_emoji"],
    )
    # record=False：录音由 InterviewAgent 自己接 RecorderIO（voice/recording.py），不交给框架：
    # 框架的录音在连 LiveKit Cloud 时会上传到 LiveKit Cloud
    await session.start(  # pyright: ignore[reportUnknownMemberType]
        job.agent,
        room=ctx.room,
        # close_on_disconnect=False：主动离开（含刷新页面）也不立刻结束，
        # 统一由 AwayWatch 等候选人回来（PR-39）
        room_options=room_io.RoomOptions(
            delete_room_on_close=True, text_input=False, close_on_disconnect=False
        ),
        record=False,
    )
    # session.start 才连上房间；连上之前访问 local_participant 会抛异常，任务直接崩溃。
    # 命令都由候选人点按钮发起，晚注册的这一小段时间不影响。
    candidate = candidate_identity(meta.user_id)
    ctx.room.local_participant.register_rpc_method(
        COMMAND_METHOD, command_handler(agent, candidate)
    )
    watch = AwayWatch(
        settings.livekit.reconnect_grace_s,
        on_away=agent.candidate_away,
        on_back=agent.candidate_back,
        on_gone=agent.candidate_gone,
    )

    def on_left(participant: rtc.RemoteParticipant) -> None:
        if participant.identity == candidate:
            watch.left()

    def on_joined(participant: rtc.RemoteParticipant) -> None:
        if participant.identity == candidate:
            watch.joined()

    ctx.room.on("participant_disconnected", on_left)  # pyright: ignore[reportUnknownMemberType]
    ctx.room.on("participant_connected", on_joined)  # pyright: ignore[reportUnknownMemberType]
    ctx.add_shutdown_callback(watch.aclose)
    log.info(
        "voice_session_started",
        room=ctx.room.name,
        language=meta.language.value,
        resumed=state is not None,
    )
