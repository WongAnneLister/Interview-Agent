"""语音会话里驱动面试编排器：转写 → 编排器 → 句子队列（不依赖 LiveKit，可单独测试）。

- 时钟：会话开始时刻为零点；续面时从上次保存的 clock_ms 接着走，断线期间不计入（与文字面试一致）。
  用墙钟换算，是因为 LiveKit 的事件（如候选人开口）带的是墙钟时间。
- 新面试先说一句固定声明，再转发编排器的开场；进行中的面试重新进房时先说“我们继续”，
  再让编排器重复上一句（通常是当前题目），不然候选人进房后一片安静（PR-29 实测）。
  完整的续面（断线期间的上下文、前端提示）见 PR-39。
- 候选人的每一轮放进收件箱，由 run() 串行交给编排器；没有新一轮时每秒 tick 一次，
  推进阶段超时、思考超时。
- 说话：过渡语用 Speaker.say() 立即合成（盖住评估的等待）；面试官正文逐句推进同一个
  SentenceSink（边生成边说），InterviewerDone 时关闭。每句补一个空格再推：合成插件的分句器
  遇到“句末标点在缓冲末尾”会先等下一段，不补空格每句都要等下一句生成出来才开口（C8）。
- 结束：收到 EndedEvent 等最后一段播完，run() 返回 True；无论怎么退出都 checkpoint() + aclose()。
- 打断（PR-31）：一段回答（过渡语 + 正文）里任何一段播放被候选人打断，就打断后面排队的、
  不再推新句子；处理下一件事之前，把实际播出的文字交给编排器截断这一轮面试官发言。
  开场声明不可打断。打断它的只是应答词（语音层不交给编排器，调 backchannel_ignored()）、
  之后候选人也没再说别的时，面试官换个说法把被打断的话重说一遍，不然会停在半句（C56）。
- 前端（PR-32）：控制命令（暂停、继续、重复、跳过、结束）和候选人的回答进同一个收件箱，按顺序处理。
  编排器的阶段事件和面试官一轮说完（InterviewerDone，带 turn_id）经 on_event 转出
  （开始和续面时先补发一次当前快照）；on_interrupted 在一段回答被打断时调用（PR-33 指标）；
  on_busy 告诉语音层“正在处理上一轮或命令”：交给编排器时为 True，这次回应的最后一段播完为 False。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Protocol

import structlog

from interview.db.models import Language
from interview.domain.orchestrator_events import (
    CommandName,
    EndedEvent,
    InterviewerDone,
    InterviewerSentence,
    OrchestratorEvent,
    StageEvent,
)
from interview.domain.state_machine import InterviewState

log = structlog.get_logger(__name__)

RESUME = {Language.ZH: "好的，我们继续。", Language.EN: "All right, let's continue."}

DISCLOSURE = {
    Language.ZH: "你好，本次面试由 AI 面试官进行，全程录音用于生成面试报告。",
    Language.EN: (
        "Hello. This interview is conducted by an AI interviewer "
        "and is recorded in full to generate your report."
    ),
}


class Playout(Protocol):
    async def wait(self) -> None:
        """等这段话播完（被取消也算结束）。"""
        ...

    @property
    def interrupted(self) -> bool: ...

    @property
    def spoken(self) -> str:
        """实际播出的文字（播完或被打断后才准确）。"""
        ...

    def interrupt(self) -> None:
        """停下这段话（还没开始的直接取消）。"""
        ...

    def on_done(self, callback: Callable[[Playout], None]) -> None: ...


class SentenceSink(Protocol):
    @property
    def playout(self) -> Playout: ...

    def push(self, sentence: str) -> None: ...

    def close(self) -> Playout:
        """不再有新句子；返回整段话的播放句柄。"""
        ...


class Speaker(Protocol):
    def say(self, text: str, *, interruptible: bool = True) -> Playout:
        """一整段文字立即合成，排在已有的话后面播放。"""
        ...

    def stream(self) -> SentenceSink:
        """开始一段边生成边说的话。"""
        ...


class Orchestrator(Protocol):
    @property
    def state(self) -> InterviewState | None: ...

    def start(self, now_ms: int) -> AsyncGenerator[OrchestratorEvent, None]: ...

    def on_user_turn(
        self, text: str, start_ms: int, end_ms: int
    ) -> AsyncGenerator[OrchestratorEvent, None]: ...

    def on_tick(self, now_ms: int) -> AsyncGenerator[OrchestratorEvent, None]: ...

    def on_command(
        self, command: CommandName, now_ms: int
    ) -> AsyncGenerator[OrchestratorEvent, None]: ...

    async def truncate_interviewer_turn(self, spoken: str) -> None: ...

    async def correct_candidate_turn(self, old: str, new: str) -> bool: ...

    async def pause_silently(self, now_ms: int) -> bool: ...

    async def abandon(self, now_ms: int) -> None: ...

    def snapshot(self) -> list[OrchestratorEvent]: ...

    async def checkpoint(self) -> None: ...

    async def aclose(self) -> None: ...


class SessionClock:
    def __init__(self, base_ms: int = 0, *, wall: Callable[[], float] = time.time) -> None:
        self._base_ms = base_ms
        self._wall = wall
        self._t0 = wall()

    def now_ms(self) -> int:
        return self.at(self._wall())

    def at(self, wall_ts: float) -> int:
        """把墙钟时间换算成会话毫秒；早于会话开始的算 0 点（续面时算 base）。"""
        return self._base_ms + max(0, int((wall_ts - self._t0) * 1000))


@dataclass(frozen=True, slots=True)
class _UserTurn:
    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class _Command:
    name: CommandName


@dataclass(frozen=True, slots=True)
class _Correction:
    old: str
    new: str


@dataclass(frozen=True, slots=True)
class _Backchannel:
    """候选人这一轮只是应答词，语音层没交给编排器。"""


@dataclass(frozen=True, slots=True)
class _Away:
    """候选人断线：静默暂停（PR-39）。"""


@dataclass(frozen=True, slots=True)
class _Abandon:
    """断线超过等待时限：不说话直接结束（PR-39）。"""


class VoiceDriver:
    def __init__(
        self,
        orchestrator: Orchestrator,
        speaker: Speaker,
        clock: SessionClock,
        *,
        language: Language,
        tick_interval_s: float = 1.0,
        on_state: Callable[[InterviewState | None], None] | None = None,
        on_event: Callable[[OrchestratorEvent], None] | None = None,
        on_busy: Callable[[bool], None] | None = None,
        on_interrupted: Callable[[], None] | None = None,
        user_in_turn: Callable[[], bool] | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        self._speaker = speaker
        self._clock = clock
        self._language = language
        self._tick_interval_s = tick_interval_s
        self._on_state = on_state  # 每段事件转发完回调，语音层据此调轮次参数（PR-30）
        self._on_event = on_event
        self._on_busy = on_busy
        self._on_interrupted = on_interrupted
        # 候选人这一轮还没说完（含中途停顿）时不跑定时检查：思考超时的询问、阶段超时的收尾
        # 会在他开口回答时插进来、被打断，回答也被切成两段（PR-38 语音评测实测）
        self._user_in_turn = user_in_turn
        self._busy_round = 0  # 第几次交给编排器；旧回应播完时不清掉新一轮的“处理中”
        self._inbox: asyncio.Queue[
            _UserTurn | _Command | _Correction | _Backchannel | _Away | _Abandon
        ] = asyncio.Queue()
        self._sink: SentenceSink | None = None
        self._last: Playout | None = None
        self._reply: list[Playout] = []  # 当前这段回答的各段播放（过渡语、正文）
        self._new_reply = True
        self._cut = False  # 当前这段回答被打断了
        self._cut_unanswered = False  # 上一段回答被打断后，候选人还没说过算数的话

    def user_turn(self, text: str, start_ms: int, end_ms: int) -> None:
        self._inbox.put_nowait(_UserTurn(text, start_ms, max(start_ms, end_ms)))

    def command(self, name: CommandName) -> None:
        self._inbox.put_nowait(_Command(name))

    def backchannel_ignored(self) -> None:
        """候选人这一轮只是应答词（或英文面试里只有语气字），没交给编排器。"""
        self._inbox.put_nowait(_Backchannel())

    def candidate_away(self) -> None:
        """候选人断线：暂停计时、存档，面试官不说话（PR-39）。回来时调用 command("resume")。"""
        self._inbox.put_nowait(_Away())

    def abandon(self) -> None:
        """断线超过等待时限：结束面试并生成报告，run() 随后返回 True。"""
        self._inbox.put_nowait(_Abandon())

    def correct_turn(self, old: str, new: str) -> None:
        """识别的最终结果晚到：排在它更正的那一轮之后处理（C55）。"""
        self._inbox.put_nowait(_Correction(old, new))

    async def run(self) -> bool:
        """跑到面试结束返回 True；被取消时抛 CancelledError。两种情况都会存档并释放编排器。"""
        orchestrator = self._orchestrator
        try:
            opening = orchestrator.state is None
            if opening:
                # AI 声明念完到开场白开口之间也算“在想”，不显示“在听”：候选人会以为轮到自己、
                # 开口打断开场白（PR-38 语音评测实测）。开场白播完再清
                self._set_busy()
                self._last = self._speaker.say(DISCLOSURE[self._language], interruptible=False)
                events = orchestrator.start(self._clock.now_ms())
            else:
                self._last = self._speaker.say(RESUME[self._language])
                events = orchestrator.on_command("repeat", self._clock.now_ms())
            if await self._forward(events):
                return await self._finish()
            if opening:
                self._release_busy()
            for event in orchestrator.snapshot():
                self._emit(event)  # 续面时编排器不会再发阶段事件
            while True:
                try:
                    item = await asyncio.wait_for(self._inbox.get(), self._tick_interval_s)
                except TimeoutError:
                    _raise_if_cancelling()
                    await self._settle_cut()
                    if not self._inbox.empty():
                        # 等打断的音频停下要好几秒，期间候选人的话可能已经提交：先处理它。
                        # 否则定时检查的时间晚于这句话说完的时间，状态机报时间倒退（C62）
                        continue
                    if self._user_in_turn is not None and self._user_in_turn():
                        continue
                    events = orchestrator.on_tick(self._clock.now_ms())
                    if await self._forward(events):
                        return await self._finish()
                    continue
                if isinstance(item, _Away):
                    paused = await orchestrator.pause_silently(self._clock.now_ms())
                    log.info("voice_candidate_away", paused=paused)
                    continue
                if isinstance(item, _Abandon):
                    await orchestrator.abandon(self._clock.now_ms())
                    log.info("voice_candidate_gone")
                    return True
                if isinstance(item, _Correction):
                    corrected = await orchestrator.correct_candidate_turn(item.old, item.new)
                    log.info("voice_turn_corrected", applied=corrected)
                    continue
                await self._settle_cut()
                if isinstance(item, _Backchannel):
                    if not self._cut_unanswered:
                        continue
                    log.info("voice_cut_by_backchannel_repeat")
                    item = _Command("repeat")
                self._cut_unanswered = False
                self._set_busy()
                if isinstance(item, _Command):
                    events = orchestrator.on_command(item.name, self._clock.now_ms())
                else:
                    events = orchestrator.on_user_turn(item.text, item.start_ms, item.end_ms)
                if await self._forward(events):
                    return await self._finish()
                self._release_busy()
        finally:
            self._close_sink()
            try:
                await orchestrator.checkpoint()
            except Exception as exc:
                log.warning("voice_checkpoint_failed", error=type(exc).__name__)
            await orchestrator.aclose()

    async def _forward(self, events: AsyncGenerator[OrchestratorEvent, None]) -> bool:
        self._new_reply = True
        try:
            return await self._relay(events)
        finally:
            if self._on_state is not None:
                self._on_state(self._orchestrator.state)

    async def _relay(self, events: AsyncGenerator[OrchestratorEvent, None]) -> bool:
        async with aclosing(events) as stream:
            async for event in stream:
                match event:
                    case InterviewerSentence() if self._cut and not self._new_reply:
                        pass  # 这段回答已被打断：后面生成的句子不再说
                    case InterviewerSentence(transition=True):
                        self._start_reply()
                        self._close_sink()
                        self._last = self._track(self._speaker.say(event.text))
                    case InterviewerSentence():
                        self._start_reply()
                        if self._sink is None:
                            self._sink = self._speaker.stream()
                            self._track(self._sink.playout)
                        self._sink.push(event.text + " ")
                    case InterviewerDone():
                        self._close_sink()
                        self._emit(event)
                    case EndedEvent():
                        self._close_sink()
                        return True
                    case StageEvent():
                        self._emit(event)
                    case _:
                        pass
        return False

    def _emit(self, event: OrchestratorEvent) -> None:
        if self._on_event is not None:
            self._on_event(event)

    def _set_busy(self) -> None:
        self._busy_round += 1
        if self._on_busy is not None:
            self._on_busy(True)

    def _release_busy(self) -> None:
        """这次回应的最后一段播完再清（没说话就立即清），免得开口前闪一下“在听”。"""
        on_busy, round_ = self._on_busy, self._busy_round
        if on_busy is None:
            return

        def release(_: Playout | None = None) -> None:
            if round_ == self._busy_round:
                on_busy(False)

        if self._last is None:
            release()
        else:
            self._last.on_done(release)

    def _start_reply(self) -> None:
        if self._new_reply:
            self._new_reply = False
            self._reply = []
            self._cut = False

    def _track(self, playout: Playout) -> Playout:
        self._reply.append(playout)
        playout.on_done(self._on_playout_done)
        return playout

    def _on_playout_done(self, playout: Playout) -> None:
        if not playout.interrupted or self._cut or playout not in self._reply:
            return
        self._cut = True
        log.info("voice_interrupted", parts=len(self._reply))
        if self._on_interrupted is not None:
            self._on_interrupted()
        # 排在它后面的段落（还没播或刚开始）不再播；前面的已经播完，不动
        for other in self._reply[self._reply.index(playout) + 1 :]:
            other.interrupt()
        self._close_sink()

    async def _settle_cut(self) -> None:
        """上一段回答被打断过：等各段都停下，把实际播出的文字交给编排器截断。"""
        if not self._cut:
            return
        reply, self._reply, self._cut = self._reply, [], False
        for playout in reply:
            await playout.wait()
        separator = " " if self._language == Language.EN else ""
        spoken = separator.join(text for p in reply if (text := p.spoken.strip()))
        await self._orchestrator.truncate_interviewer_turn(spoken)
        self._cut_unanswered = True

    def _close_sink(self) -> None:
        if self._sink is not None:
            self._last = self._sink.close()
            self._sink = None

    async def _finish(self) -> bool:
        if self._last is not None:
            await self._last.wait()  # 收尾语播完再挂断
        return True


def _raise_if_cancelling() -> None:
    """取消和超时同时到达时，超时会把取消吞掉（C16），这里补抛。"""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
