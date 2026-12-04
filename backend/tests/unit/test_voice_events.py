"""语音数据通道：状态合成、去重、题目、阶段转发、命令解析。"""

from __future__ import annotations

import pytest

from interview.domain.orchestrator_events import EndedEvent, StageEvent, StateEvent, WireEvent
from interview.domain.plan import Question
from interview.domain.state_machine import InterviewState, Phase
from interview.voice.events import (
    QuestionEvent,
    VoiceEvents,
    VoiceStateEvent,
    openapi_schemas,
    parse_command,
    voice_activity,
)


def state(*, paused: bool = False, thinking_since_ms: int | None = None) -> InterviewState:
    return InterviewState.model_construct(
        phase=Phase.TECHNICAL, paused=paused, thinking_since_ms=thinking_since_ms
    )


def question(qid: str, text: str) -> Question:
    return Question.model_construct(id=qid, text=text)


@pytest.mark.parametrize(
    ("speaking", "busy", "current", "expected"),
    [
        (True, True, state(paused=True), "speaking"),  # 正在播放优先（如暂停提示语）
        (False, True, state(paused=True), "paused"),
        (False, True, state(thinking_since_ms=5), "thinking"),
        (False, False, state(thinking_since_ms=5), "waiting"),
        (False, False, state(), "listening"),
        (False, False, None, "listening"),
    ],
)
def test_voice_activity(
    speaking: bool, busy: bool, current: InterviewState | None, expected: str
) -> None:
    assert voice_activity(speaking=speaking, busy=busy, state=current) == expected


def test_events_are_sent_only_when_they_change() -> None:
    sent: list[WireEvent] = []
    current: list[Question | None] = [None]
    events = VoiceEvents(sent.append, lambda: current[0])
    events.state(state())
    events.state(state())  # 每秒 tick 都会回调，没变化不发
    events.speaking(True)
    events.busy(False)
    events.speaking(False)
    current[0] = question("q1", "讲讲缓存。")
    events.state(state())
    events.state(state())
    assert sent == [
        VoiceStateEvent(value="listening"),
        QuestionEvent(question_id=None, text=None),
        VoiceStateEvent(value="speaking"),
        VoiceStateEvent(value="listening"),
        QuestionEvent(question_id="q1", text="讲讲缓存。"),
    ]


def test_stage_is_relayed_and_ended_is_sent() -> None:
    sent: list[WireEvent] = []
    events = VoiceEvents(sent.append, lambda: None)
    stage = StageEvent(phase=Phase.TECHNICAL, remaining_s=300, total_remaining_s=900)
    events.relay(stage)
    events.relay(StateEvent(value="thinking"))  # 编排器的状态由语音层自己算
    events.ended()
    assert sent == [stage, EndedEvent()]


def test_parse_command() -> None:
    assert parse_command('{"command": "skip"}') == "skip"
    for payload in ('{"command": "restart"}', "not json", "{}"):
        with pytest.raises(ValueError, match="invalid command"):
            parse_command(payload)


def test_schemas_exported_for_the_frontend() -> None:
    schemas = openapi_schemas()
    union = schemas["VoiceServerMessage"]["discriminator"]["mapping"]
    assert set(union) == {"state", "stage", "question", "ended"}
    assert schemas["VoiceStateEvent"]["required"] == ["type", "value"]
    assert "VoiceCommand" in schemas
