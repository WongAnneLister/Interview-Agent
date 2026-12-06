"""文字面试编排：串起状态机、评估器和前台面试官，与传输方式无关（文字和语音共用）。

事件定义见 orchestrator_events.py，数据库读写见 orchestrator_store.py。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import aclosing, contextmanager
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from interview.db.models import InterviewStatus, InterviewStyle, Language, TurnRole, UsageRole
from interview.domain.asr_context import build_asr_context
from interview.domain.evaluator import EvaluationInput, TranscriptTurn
from interview.domain.history import TurnRecord, build_history
from interview.domain.interviewer import TransitionPicker, is_substantive, last_sentence_heard
from interview.domain.orchestrator_eval import TurnBackground
from interview.domain.orchestrator_events import (
    DEFAULT_CONFIG,
    CommandName,
    EndedEvent,
    InterviewerDelta,
    InterviewerDone,
    InterviewerSentence,
    OrchestratorConfig,
    OrchestratorEvent,
    StageEvent,
    StateEvent,
)
from interview.domain.orchestrator_speech import Speech, separator_for
from interview.domain.orchestrator_store import InterviewStore
from interview.domain.plan import InterviewPlan, PlanCompetency, Question
from interview.domain.state_machine import (
    Command,
    Decision,
    Directive,
    InterviewState,
    Phase,
    Step,
    Think,
    Tick,
    stage_remaining_ms,
    total_remaining_ms,
)
from interview.domain.state_machine import start as machine_start
from interview.domain.state_machine import step as machine_step
from interview.domain.turn_intents import (
    is_add_more_request,
    is_clarify_request,
    is_repeat_request,
    is_think_request,
)
from interview.observability.budget import BudgetStatus
from interview.observability.tracing import OpenSpan, open_span
from interview.providers.observed import CallContext
from interview.providers.registry import ProviderRegistry

__all__ = [
    "DEFAULT_CONFIG",
    "EndedEvent",
    "InterviewOrchestrator",
    "InterviewerDelta",
    "InterviewerDone",
    "InterviewerSentence",
    "OrchestratorConfig",
    "OrchestratorEvent",
    "StageEvent",
    "StateEvent",
]

log = structlog.get_logger(__name__)

# 候选人请求补充时面试官只说这一句，不追加问题（C59）
_GO_AHEAD: dict[Language, str] = {Language.ZH: "好的，请说。", Language.EN: "Sure, go ahead."}


class InterviewOrchestrator:
    def __init__(
        self,
        *,
        interview_id: uuid.UUID,
        user_id: uuid.UUID,
        sessionmaker: async_sessionmaker[AsyncSession],
        providers: ProviderRegistry,
        config: OrchestratorConfig = DEFAULT_CONFIG,
        on_ended: Callable[[uuid.UUID], Awaitable[None]] | None = None,
    ) -> None:
        self._interview_id = interview_id
        self._user_id = user_id
        self._sessionmaker = sessionmaker
        self._providers = providers
        self._config = config
        self._on_ended = on_ended
        self._lock = asyncio.Lock()
        self._store = InterviewStore(sessionmaker, interview_id=interview_id, user_id=user_id)
        self._plan: InterviewPlan | None = None
        self._state: InterviewState | None = None
        self._style = InterviewStyle.GENTLE
        self._language = Language.ZH
        self._picker = TransitionPicker(self._language, self._style)
        self._turns: list[TurnRecord] = []
        self._last_interviewer_turn: uuid.UUID | None = None  # 被打断时截断它（PR-31）
        # C60：面试官换新题的那段话（turn_id, 换题前的题目）；题目没播出来就被打断时记进 _unasked，
        # 候选人下一轮记在换题前的题目下、不按新题评估，面试官再把新题问一遍
        self._prior_question_id: str | None = None
        self._opened: tuple[uuid.UUID, str | None] | None = None
        self._unasked: tuple[str | None] | None = None
        self._question_turns: dict[str, list[TranscriptTurn]] = {}
        # 最近几轮候选人发言（turn_id, 在 _turns 里的下标）：晚到的识别结果按它更正（C55）
        self._recent_candidate: list[tuple[uuid.UUID, int]] = []
        self._resume_terms: list[str] = []
        self._ended_by_user = False
        self._ended_called = False
        self._session_span: OpenSpan | None = None
        self._pending: set[asyncio.Task[Any]] = set()
        self._closed = False

    @classmethod
    async def load(
        cls,
        *,
        interview_id: uuid.UUID,
        user_id: uuid.UUID,
        sessionmaker: async_sessionmaker[AsyncSession],
        providers: ProviderRegistry,
        config: OrchestratorConfig = DEFAULT_CONFIG,
        on_ended: Callable[[uuid.UUID], Awaitable[None]] | None = None,
    ) -> InterviewOrchestrator:
        orchestrator = cls(
            interview_id=interview_id,
            user_id=user_id,
            sessionmaker=sessionmaker,
            providers=providers,
            config=config,
            on_ended=on_ended,
        )
        loaded = await orchestrator._store.load()
        orchestrator._plan = loaded.plan
        orchestrator._state = loaded.state
        orchestrator._style = loaded.style
        orchestrator._language = loaded.language
        orchestrator._picker = TransitionPicker(loaded.language, loaded.style)
        orchestrator._turns = loaded.turns
        orchestrator._question_turns = loaded.question_turns
        orchestrator._ended_by_user = loaded.ended_by_user
        orchestrator._resume_terms = loaded.resume_terms
        return orchestrator

    @property
    def state(self) -> InterviewState | None:
        """当前状态机状态；还没 start() 时为空。"""
        return self._state

    @property
    def current_question(self) -> Question | None:
        """当前题目；还没开始、或不在题目上（开场、收尾）时为空。语音界面显示用（PR-32）。"""
        return None if self._plan is None or self._state is None else self._current_question()

    def _require(self) -> tuple[InterviewPlan, InterviewState]:
        if self._plan is None or self._state is None:
            raise RuntimeError("面试还没开始")
        return self._plan, self._state

    def _current_question(self) -> Question | None:
        plan, state = self._require()
        if state.current_question_id is None:
            return None
        return next(
            (question for question in plan.questions if question.id == state.current_question_id),
            None,
        )

    def _competency_for(self, question: Question) -> PlanCompetency | None:
        plan, _ = self._require()
        return next(
            (item for item in plan.competencies if item.name == question.competency),
            None,
        )

    def _stage_event(self) -> StageEvent:
        plan, state = self._require()
        return StageEvent(
            phase=state.phase,
            remaining_s=max(0, stage_remaining_ms(plan, state)) // 1000,
            total_remaining_s=max(0, total_remaining_ms(plan, state)) // 1000,
        )

    @contextmanager
    def _turn_span(self, kind: str) -> Generator[OpenSpan]:
        if self._session_span is not None:
            with self._session_span.activate():
                span = open_span("interview.turn", interview_id=str(self._interview_id))
        else:
            span = open_span("interview.turn", interview_id=str(self._interview_id))
        span.span.set_attribute("turn.kind", kind)
        span.span.set_attribute("directive.kind", "")
        span.span.set_attribute("orchestrator.eval_degraded", False)
        span.span.set_attribute("orchestrator.eval_wait_ms", 0)
        span.span.set_attribute("budget.status", BudgetStatus.OK.value)
        try:
            yield span
        except (asyncio.CancelledError, GeneratorExit):
            span.end(None)
            raise
        except BaseException as exc:
            span.end(exc)
            raise
        else:
            span.end(None)
        finally:
            # 面试结束时，会话 span 在最后一轮的 span 之后结束，trace 时间线才正确
            if self._ended_called:
                self._end_session_span()

    def _end_session_span(self) -> None:
        if self._session_span is not None:
            self._session_span.end()
            self._session_span = None

    async def _append_turn(
        self,
        *,
        role: TurnRole,
        text: str,
        question_id: str | None,
        phase: Phase,
        start_ms: int,
        end_ms: int,
    ) -> uuid.UUID:
        turn_id = await self._store.append_turn(
            role=role, text=text, question_id=question_id, start_ms=start_ms, end_ms=end_ms
        )
        self._remember_turn(turn_id, role, text, question_id, phase, start_ms, end_ms)
        if role == TurnRole.INTERVIEWER:
            self._last_interviewer_turn = turn_id
        return turn_id

    async def truncate_interviewer_turn(self, spoken: str) -> None:
        """面试官上一段话被候选人打断：转写和下一轮的上下文都只保留实际播出的部分（PR-31）。"""
        async with self._lock:
            turn_id, self._last_interviewer_turn = self._last_interviewer_turn, None
            if turn_id is None:
                return
            await self._store.mark_interrupted(turn_id, spoken)
            full = ""
            for index in range(len(self._turns) - 1, -1, -1):
                if self._turns[index].role == TurnRole.INTERVIEWER:
                    full = self._turns[index].text
                    self._turns[index] = self._turns[index].model_copy(update={"text": spoken})
                    break
            if (
                self._opened is not None
                and self._opened[0] == turn_id
                and not last_sentence_heard(full, spoken)
            ):
                self._unasked = (self._opened[1],)
                log.info("orchestrator_question_cut_before_asked")
            for turns in self._question_turns.values():
                for index, turn in enumerate(turns):
                    if turn.turn_id == turn_id:
                        turns[index] = turn.model_copy(update={"text": spoken})

    @property
    def transition_phrases(self) -> tuple[str, ...]:
        """这场面试会用到的过渡语（按语言和风格），语音层提前合成（C8）。"""
        return self._picker.options

    def asr_context(self) -> str | None:
        """语音识别的上下文：专有名词 + 面试官最近一句话（每段识别开始时取一次，C55）。"""
        if self._plan is None:
            return None
        last = next((t.text for t in reversed(self._turns) if t.role == TurnRole.INTERVIEWER), "")
        return build_asr_context(self._plan, last, self._language, self._resume_terms)

    async def correct_candidate_turn(self, old: str, new: str) -> bool:
        """识别的最终结果晚到：把最近几轮候选人发言里的 old 换成 new（内存和数据库，C55）。

        这一轮的实时评估已经按旧文字做过；更正让之后的上下文、报告用准确的话。找不到返回 False。
        """
        async with self._lock:
            for turn_id, index in reversed(self._recent_candidate):
                text = self._turns[index].text
                at = text.rfind(old)
                if at < 0:
                    continue
                corrected = text[:at] + new + text[at + len(old) :]
                await self._store.set_turn_text(turn_id, corrected)
                self._turns[index] = self._turns[index].model_copy(update={"text": corrected})
                for turns in self._question_turns.values():
                    for i, turn in enumerate(turns):
                        if turn.turn_id == turn_id:
                            turns[i] = turn.model_copy(update={"text": corrected})
                return True
            return False

    def _remember_turn(
        self,
        turn_id: uuid.UUID,
        role: TurnRole,
        text: str,
        question_id: str | None,
        phase: Phase,
        start_ms: int,
        end_ms: int,
    ) -> None:
        """内存里的对话历史和本题发言（面试官上下文、实时评估输入）。"""
        self._turns.append(TurnRecord(role=role, text=text, question_id=question_id, phase=phase))
        if role == TurnRole.CANDIDATE:
            self._recent_candidate = [*self._recent_candidate[-2:], (turn_id, len(self._turns) - 1)]
        if question_id is not None:
            self._question_turns.setdefault(question_id, []).append(
                TranscriptTurn(
                    turn_id=turn_id,
                    role=role,
                    text=text,
                    start_ms=start_ms,
                    end_ms=end_ms,
                )
            )

    async def _save_state(
        self,
        *,
        status: InterviewStatus | None = None,
        started: bool = False,
        ended: bool = False,
    ) -> None:
        _, state = self._require()
        await self._store.save_state(
            state, ended_by_user=self._ended_by_user, status=status, started=started, ended=ended
        )

    def _track(self, task: asyncio.Task[Any]) -> None:
        """后台任务登记到 _pending，完成后自动移除；aclose() 会等它们跑完。"""
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _record_ignored_turn(self, text: str, start_ms: int, end_ms: int) -> None:
        """暂停中或已结束时的发言：照样写入转写，但不推进状态。"""
        _, state = self._require()
        log.warning(
            "orchestrator_user_turn_ignored",
            interview_id=str(self._interview_id),
            phase=state.phase.value,
            paused=state.paused,
        )
        question_id = None if state.phase is Phase.ENDED else state.current_question_id
        await self._append_turn(
            role=TurnRole.CANDIDATE,
            text=text,
            question_id=question_id,
            phase=state.phase,
            start_ms=start_ms,
            end_ms=end_ms,
        )

    async def _speak_events(
        self,
        directive: Directive,
        *,
        trigger_ms: int,
        transition: str,
        span: OpenSpan,
    ) -> AsyncGenerator[OrchestratorEvent, None]:
        plan, state = self._require()
        self._unasked = None  # 面试官重新开口了：没问出来的题这次会再问
        yield StateEvent(value="speaking")
        front = self._providers.llm(
            "llm_front",
            CallContext(
                user_id=self._user_id,
                interview_id=self._interview_id,
                usage_role=UsageRole.FRONT,
            ),
        )
        speech = Speech(
            front,
            directive,
            style=self._style,
            language=self._language,
            history=build_history(self._turns, plan, state.phase, language=self._language),
            interview_id=self._interview_id,
            span=span,
            transition_spoken=transition,
        )
        async with aclosing(speech.events()) as events:
            async for event in events:
                yield event
        separator = separator_for(self._language)
        spoken = speech.text
        full_text = (
            f"{transition}{separator}{spoken}" if transition and spoken else transition or spoken
        )
        turn_id = await self._append_turn(
            role=TurnRole.INTERVIEWER,
            text=full_text,
            question_id=state.current_question_id,
            phase=state.phase,
            start_ms=trigger_ms,
            end_ms=trigger_ms,
        )
        opens = (
            directive.question_id is not None and directive.question_id != self._prior_question_id
        )
        self._opened = (turn_id, self._prior_question_id) if opens else None
        yield InterviewerDone(turn_id=turn_id, text=full_text)
        yield StateEvent(value="paused" if state.paused else "listening")

    async def _say_fixed(
        self, text: str, trigger_ms: int
    ) -> AsyncGenerator[OrchestratorEvent, None]:
        """不调模型，直接说一句固定的话（请求补充时的“请说”）。"""
        _, state = self._require()
        yield StateEvent(value="speaking")
        yield InterviewerDelta(text=text)
        yield InterviewerSentence(text=text)
        turn_id = await self._append_turn(
            role=TurnRole.INTERVIEWER,
            text=text,
            question_id=state.current_question_id,
            phase=state.phase,
            start_ms=trigger_ms,
            end_ms=trigger_ms,
        )
        yield InterviewerDone(turn_id=turn_id, text=text)
        yield StateEvent(value="listening")

    async def _finish_ended(self) -> None:
        if self._ended_called:
            return
        self._ended_called = True
        status = InterviewStatus.ABORTED if self._ended_by_user else InterviewStatus.COMPLETED
        try:
            await self._save_state(status=status, ended=True)
        except Exception as exc:
            log.warning(
                "orchestrator_end_save_failed",
                interview_id=str(self._interview_id),
                error=type(exc).__name__,
            )
        if self._on_ended is not None:
            try:
                await self._on_ended(self._interview_id)
            except Exception as exc:
                log.warning(
                    "orchestrator_on_ended_failed",
                    interview_id=str(self._interview_id),
                    error=type(exc).__name__,
                )

    async def _respond(
        self,
        step: Step,
        *,
        previous_phase: Phase,
        trigger_ms: int,
        transition: str,
        span: OpenSpan,
    ) -> AsyncGenerator[OrchestratorEvent, None]:
        self._prior_question_id = (
            self._state.current_question_id if self._state is not None else None
        )
        self._state = step.state
        span.span.set_attribute("state.phase", step.state.phase.value)
        if step.directive is not None:
            span.span.set_attribute("directive.kind", step.directive.kind)
            if step.directive.kind == "closing" and step.directive.reason == "user_end":
                self._ended_by_user = True
        if step.state.phase != previous_phase:
            yield self._stage_event()
        if step.directive is not None:
            async with aclosing(
                self._speak_events(
                    step.directive,
                    trigger_ms=trigger_ms,
                    transition=transition,
                    span=span,
                )
            ) as events:
                async for event in events:
                    yield event
        if step.directive is not None and step.directive.kind == "closing":
            # 收尾语说完就结束，不等调用方再发 tick：否则状态停在 in_progress，报告也不会生成
            plan, _ = self._require()
            step = machine_step(
                plan,
                step.state,
                Decision(now_ms=step.state.clock_ms, action="next_question"),
                self._config.machine,
            )
            self._state = step.state
            yield self._stage_event()
        if step.state.phase is Phase.ENDED:
            await self._finish_ended()
            yield EndedEvent()
        else:
            await self._save_state()

    async def start(self, now_ms: int) -> AsyncGenerator[OrchestratorEvent, None]:
        async with self._lock:
            if self._state is not None:
                return
            plan = self._require_plan()
            self._session_span = open_span(
                "interview.session", interview_id=str(self._interview_id)
            )
            with self._turn_span("start") as span:
                step = machine_start(plan, now_ms, self._config.machine)
                self._state = step.state
                span.span.set_attribute("state.phase", step.state.phase.value)
                await self._save_state(status=InterviewStatus.IN_PROGRESS, started=True)
                yield self._stage_event()
                if step.directive is not None:
                    span.span.set_attribute("directive.kind", step.directive.kind)
                    async with aclosing(
                        self._speak_events(
                            step.directive,
                            trigger_ms=now_ms,
                            transition="",
                            span=span,
                        )
                    ) as events:
                        async for event in events:
                            yield event
                if step.state.phase is Phase.ENDED:
                    await self._finish_ended()
                    yield EndedEvent()

    async def on_user_turn(
        self, text: str, start_ms: int, end_ms: int
    ) -> AsyncGenerator[OrchestratorEvent, None]:
        async with self._lock:
            plan, state = self._require()
            if state.phase is Phase.ENDED:
                # 结束后的发言照样记录，但不再开 span：会话 span 已经结束
                await self._record_ignored_turn(text, start_ms, end_ms)
                return
            with self._turn_span("user_turn") as span:
                span.span.set_attribute("state.phase", state.phase.value)
                if state.paused:
                    await self._record_ignored_turn(text, start_ms, end_ms)
                    return
                question = self._current_question()
                # 状态机不许时间倒退：定时检查可能已用更晚的时间推进过（C62），按较晚的算
                now_ms = max(end_ms, state.clock_ms)
                # C60：新题没问出来就被打断，这一轮是候选人接着说上一题，记在上一题下
                unasked, self._unasked = self._unasked, None
                turn_question_id = unasked[0] if unasked else state.current_question_id
                # 写库放到后台：经隧道的开发库一次写入要好几秒，原来过渡语要等它写完才说
                # （PR-30 实测说完到开口 12 秒）。先记进内存（评估要用），面试官正式回答前再等写完，
                # 保证转写顺序；评估结果落库也等这一轮写完（外键）。
                candidate_turn_id = uuid.uuid4()
                self._remember_turn(
                    candidate_turn_id,
                    TurnRole.CANDIDATE,
                    text,
                    turn_question_id,
                    state.phase,
                    start_ms,
                    end_ms,
                )
                saved = asyncio.create_task(
                    self._store.append_turn(
                        role=TurnRole.CANDIDATE,
                        text=text,
                        question_id=turn_question_id,
                        start_ms=start_ms,
                        end_ms=end_ms,
                        turn_id=candidate_turn_id,
                    )
                )
                self._track(saved)
                # 明确的“请再说一遍 / 我想一下”不交给评估：评估失败或超时会按换题降级，
                # 题目就被跳过了（C33）。照样记进转写，由状态机直接重复题目或进入等待（PR-30）
                # 反问“什么意思”也不交给评估（C44：被当成回答直接换题），按重复处理但先解释
                shortcut: Command | Think | None = None
                intent = ""
                if is_repeat_request(text):
                    shortcut, intent = Command(now_ms=now_ms, command="repeat"), "repeat"
                elif is_clarify_request(text):
                    shortcut, intent = Command(now_ms=now_ms, command="repeat"), "clarify"
                elif is_think_request(text, self._config.keywords):
                    shortcut, intent = Think(now_ms=now_ms), "think"
                elif is_add_more_request(text, self._config.keywords):
                    # 请求补充（C59）：交给评估会被当成回答，追问次数满了就直接换题。
                    # 面试官只说一句“请说”，之后按“我想一下”等候选人，接着说的算同一题的回答
                    shortcut, intent = Think(now_ms=now_ms), "add_more"
                elif unasked is not None:
                    # 不按新题评估、不算追问：把被打断的新题再问一遍
                    shortcut, intent = Command(now_ms=now_ms, command="repeat"), "reask"
                if unasked is not None and isinstance(shortcut, Think):
                    self._unasked = unasked  # 等候选人说完再问
                if shortcut is not None:
                    await saved
                    span.span.set_attribute("turn.intent", intent)
                    with span.activate():
                        step = machine_step(plan, state, shortcut, self._config.machine)
                    if intent == "add_more":
                        async with aclosing(
                            self._say_fixed(_GO_AHEAD[self._language], now_ms)
                        ) as said:
                            async for event in said:
                                yield event
                    if intent == "clarify" and step.directive is not None:
                        step = step.model_copy(
                            update={
                                "directive": step.directive.model_copy(
                                    update={"reason": "user_clarify"}
                                )
                            }
                        )
                    async with aclosing(
                        self._respond(
                            step,
                            previous_phase=state.phase,
                            trigger_ms=now_ms,
                            transition="",
                            span=span,
                        )
                    ) as events:
                        async for event in events:
                            yield event
                    return
                yield StateEvent(value="thinking")

                evaluation = None
                competency = self._competency_for(question) if question is not None else None
                if question is not None and competency is not None:
                    data = EvaluationInput(
                        question=question,
                        competency=competency,
                        turns=list(self._question_turns.get(question.id, [])),
                        follow_ups=state.follow_ups,
                        max_follow_ups=self._config.machine.max_follow_ups,
                        stage_remaining_ms=max(0, stage_remaining_ms(plan, state)),
                        language=self._language,
                    )
                    llm = self._providers.live_eval_llm(
                        CallContext(
                            user_id=self._user_id,
                            interview_id=self._interview_id,
                            turn_id=candidate_turn_id,
                            usage_role=UsageRole.EVAL,
                        )
                    )
                    evaluation = (llm, data, candidate_turn_id)
                background = TurnBackground(
                    interview_id=self._interview_id,
                    user_id=self._user_id,
                    sessionmaker=self._sessionmaker,
                    store=self._store,
                    track=self._track,
                    span=span,
                    evaluation=evaluation,
                    turn_saved=saved,
                )

                transition = ""
                if state.phase is not Phase.CLOSING and is_substantive(text):
                    transition = self._picker.pick()
                    yield InterviewerSentence(text=transition, transition=True)

                await saved
                decision = await background.decide(self._config.eval_wait_s)
                with span.activate():
                    step = machine_step(
                        plan,
                        state,
                        Decision(now_ms=now_ms, action=decision.action, focus=decision.focus),
                        self._config.machine,
                    )
                async with aclosing(
                    self._respond(
                        step,
                        previous_phase=state.phase,
                        trigger_ms=now_ms,
                        transition=transition,
                        span=span,
                    )
                ) as events:
                    async for event in events:
                        yield event

    def on_command(
        self, command: CommandName, now_ms: int
    ) -> AsyncGenerator[OrchestratorEvent, None]:
        return self._run_event("command", Command(now_ms=now_ms, command=command))

    def on_think(self, now_ms: int) -> AsyncGenerator[OrchestratorEvent, None]:
        """候选人说“我想一下”（PR-30 调用）。"""
        return self._run_event("think", Think(now_ms=now_ms))

    def on_tick(self, now_ms: int) -> AsyncGenerator[OrchestratorEvent, None]:
        """时间推进：阶段超时、思考超时由状态机判断。"""
        return self._run_event("tick", Tick(now_ms=now_ms))

    async def _run_event(
        self, kind: str, event: Command | Think | Tick
    ) -> AsyncGenerator[OrchestratorEvent, None]:
        async with self._lock:
            plan, state = self._require()
            if state.phase is Phase.ENDED:
                return
            if isinstance(event, Tick):
                quiet = machine_step(plan, state, event, self._config.machine)
                if quiet.directive is None and quiet.state.phase is state.phase:
                    # 没有到期的超时：只推进内存里的时钟，不开 span、不写库（传输层每秒都会 tick）
                    self._state = quiet.state
                    return
            with self._turn_span(kind) as span:
                span.span.set_attribute("state.phase", state.phase.value)
                if isinstance(event, Command) and event.command == "end":
                    self._ended_by_user = True
                with span.activate():
                    step = machine_step(plan, state, event, self._config.machine)
                async with aclosing(
                    self._respond(
                        step,
                        previous_phase=state.phase,
                        trigger_ms=event.now_ms,
                        transition="",
                        span=span,
                    )
                ) as events:
                    async for item in events:
                        yield item

    def snapshot(self) -> list[OrchestratorEvent]:
        """重新连接时告诉客户端当前阶段和状态，不让面试官说话。"""
        _, state = self._require()
        return [self._stage_event(), StateEvent(value="paused" if state.paused else "listening")]

    async def pause_silently(self, now_ms: int) -> bool:
        """候选人断线（PR-39）：暂停计时并存档，面试官不说“好的，先暂停”。

        暂停期间状态机的 active_ms 不累加，阶段时间和思考计时都停住；录音照常按墙钟走。
        已结束、已暂停、正在收尾或还没开始时什么都不做，返回 False。
        """
        async with self._lock:
            if self._plan is None or self._state is None:
                return False
            plan, state = self._plan, self._state
            if state.phase is Phase.ENDED or state.paused:
                return False
            step = machine_step(
                plan, state, Command(now_ms=now_ms, command="pause"), self._config.machine
            )
            if not step.state.paused:  # 收尾阶段不暂停
                return False
            self._state = step.state
            await self._save_state()
            return True

    async def abandon(self, now_ms: int) -> None:
        """断线超过等待时限（PR-39）：不说收尾话，直接结束（记为提前结束），用已有内容生成报告。"""
        async with self._lock:
            if self._plan is None or self._state is None or self._ended_called:
                return
            plan = self._plan
            self._ended_by_user = True
            step = machine_step(
                plan, self._state, Command(now_ms=now_ms, command="end"), self._config.machine
            )
            if step.state.phase is not Phase.ENDED:  # 先进收尾，再从收尾结束
                step = machine_step(
                    plan, step.state, Command(now_ms=now_ms, command="end"), self._config.machine
                )
            self._state = step.state
            await self._finish_ended()
            self._end_session_span()

    async def checkpoint(self) -> None:
        """传输层异常断开后调用：中途放弃的事件流不会存状态，这里把内存里的状态写库。

        状态机已进入 ended 但还没来得及收尾时，补做收尾（写 completed / aborted、触发 on_ended）。
        """
        async with self._lock:
            if self._state is None or self._ended_called:
                return
            if self._state.phase is Phase.ENDED:
                await self._finish_ended()
                self._end_session_span()
                return
            await self._save_state()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        pending = list(self._pending)
        if pending:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=self._config.eval_wait_s * 4,
                )
            except TimeoutError:
                log.warning(
                    "orchestrator_pending_timeout",
                    interview_id=str(self._interview_id),
                    pending=len(pending),
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        self._end_session_span()

    def _require_plan(self) -> InterviewPlan:
        if self._plan is None:
            raise RuntimeError("面试计划不存在")
        return self._plan
