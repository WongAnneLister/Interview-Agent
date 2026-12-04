"""语音面试的数据通道协议（PR-32）。

- worker → 前端：JSON 文本消息，LiveKit 文本流（send_text）的 topic 为 interview.events。
  state（面试官在听 / 想 / 说 / 等候选人想 / 暂停）、stage（阶段与剩余秒数，沿用编排器的
  StageEvent）、question（当前题目）、ended（面试结束，前端去报告页）。
- 前端 → worker：控制命令走 LiveKit RPC，方法名 interview.command，载荷 {"command": ...}，
  worker 校验后排进 VoiceDriver 的收件箱，交给编排器的 on_command。
- 实时字幕不在这里：LiveKit Agents 本身就在 lk.transcription 文本流上发候选人的转写（含中间结果）
  和面试官的字幕（跟播放同步，被打断时停在打断处），前端直接读。

消息模型并入 OpenAPI 的 components，前端用 openapi-typescript 生成类型。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from interview.domain.orchestrator_events import (
    CommandName,
    EndedEvent,
    OrchestratorEvent,
    StageEvent,
    WireEvent,
)
from interview.domain.plan import Question
from interview.domain.state_machine import InterviewState

EVENTS_TOPIC = "interview.events"
COMMAND_METHOD = "interview.command"

type VoiceActivity = Literal["listening", "thinking", "speaking", "waiting", "paused"]


class VoiceStateEvent(WireEvent):
    type: Literal["state"] = "state"
    value: VoiceActivity


class QuestionEvent(WireEvent):
    """当前题目；开场、收尾等不在题目上时 question_id 和 text 为空。"""

    type: Literal["question"] = "question"
    question_id: str | None
    text: str | None


VoiceServerMessage = Annotated[
    VoiceStateEvent | StageEvent | QuestionEvent | EndedEvent, Field(discriminator="type")
]


class VoiceCommand(BaseModel):
    command: CommandName


_command_adapter = TypeAdapter(VoiceCommand)


def parse_command(payload: str) -> CommandName:
    """解析前端 RPC 的载荷；不合法时抛 ValueError（不回显载荷原文）。"""
    try:
        return _command_adapter.validate_json(payload).command
    except ValidationError as exc:
        raise ValueError("invalid command") from exc


def voice_activity(*, speaking: bool, busy: bool, state: InterviewState | None) -> VoiceActivity:
    """面试官现在在做什么：正在播放优先，其次暂停、处理上一轮、等候选人想、在听。"""
    if speaking:
        return "speaking"
    if state is not None and state.paused:
        return "paused"
    if busy:
        return "thinking"
    if state is not None and state.waiting_for_thought:
        return "waiting"
    return "listening"


class VoiceEvents:
    """汇总语音层和编排器的信号，变了才发给前端。

    send 只负责排队发送（不阻塞）；question 返回编排器当前的题目。
    """

    def __init__(
        self,
        send: Callable[[WireEvent], None],
        question: Callable[[], Question | None],
    ) -> None:
        self._send = send
        self._question = question
        self._speaking = False
        self._busy = False
        self._state: InterviewState | None = None
        self._activity: VoiceActivity | None = None
        self._question_id: str | None = None
        self._question_sent = False

    def speaking(self, value: bool) -> None:
        self._speaking = value
        self._publish_activity()

    def busy(self, value: bool) -> None:
        """候选人这一轮（或一条命令）交给编排器后为 True，回应播完为 False。"""
        self._busy = value
        self._publish_activity()

    def state(self, state: InterviewState | None) -> None:
        self._state = state
        self._publish_activity()
        question = self._question()
        question_id = question.id if question is not None else None
        if self._question_sent and question_id == self._question_id:
            return
        self._question_id, self._question_sent = question_id, True
        self._send(
            QuestionEvent(
                question_id=question_id, text=question.text if question is not None else None
            )
        )

    def relay(self, event: OrchestratorEvent) -> None:
        """编排器的阶段事件原样转发；其余事件语音层自己处理（说话、状态、结束）。"""
        if isinstance(event, StageEvent):
            self._send(event)

    def ended(self) -> None:
        self._send(EndedEvent())

    def _publish_activity(self) -> None:
        activity = voice_activity(speaking=self._speaking, busy=self._busy, state=self._state)
        if activity != self._activity:
            self._activity = activity
            self._send(VoiceStateEvent(value=activity))


def openapi_schemas() -> dict[str, Any]:
    """语音数据通道消息的 JSON Schema，并入 OpenAPI 的 components。"""
    template = "#/components/schemas/{model}"
    schemas: dict[str, Any] = {}
    exports: list[tuple[str, TypeAdapter[Any], Literal["validation", "serialization"]]] = [
        ("VoiceServerMessage", TypeAdapter(VoiceServerMessage), "serialization"),
        ("VoiceCommand", _command_adapter, "validation"),
    ]
    for name, adapter, mode in exports:
        schema = dict(adapter.json_schema(mode=mode, ref_template=template))
        schemas.update(schema.pop("$defs", {}))
        schemas[name] = schema
    return schemas
