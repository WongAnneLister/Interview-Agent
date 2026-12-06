"""轮次策略：按面试官上一句的类型给出停顿参数。"""

from __future__ import annotations

import pytest

from interview.config import TurnSettings
from interview.domain.state_machine import Directive, DirectiveKind, InterviewState, Phase
from interview.domain.turn_intents import default_keywords
from interview.voice.turn_policy import (
    Endpointing,
    TurnKind,
    adjust_for_transcript,
    classify,
    endpointing_for,
)


def state(
    kind: DirectiveKind | None, phase: Phase, *, repeat_of: str | None = None
) -> InterviewState:
    directive = Directive(kind=kind, phase=phase, repeat_of=repeat_of) if kind is not None else None
    return InterviewState.model_construct(phase=phase, last_directive=directive)


@pytest.mark.parametrize(
    ("kind", "phase", "expected"),
    [
        ("opening", Phase.OPENING, "short"),  # “准备好了吗”
        ("converse", Phase.OPENING, "short"),  # 开场寒暄
        ("check_in", Phase.TECHNICAL, "short"),  # 思考超时后的询问
        ("pause", Phase.TECHNICAL, "short"),
        ("resume", Phase.TECHNICAL, "short"),
        ("closing", Phase.CLOSING, "short"),
        ("ask", Phase.TECHNICAL, "open"),
        ("follow_up", Phase.RESUME_DEEP_DIVE, "open"),
        ("stage_prompt", Phase.SELF_INTRO, "open"),  # 请做自我介绍
        ("converse", Phase.SELF_INTRO, "open"),  # 自我介绍中途的“请继续”
        ("converse", Phase.CANDIDATE_QUESTIONS, "open"),
    ],
)
def test_classify_by_last_directive(kind: DirectiveKind, phase: Phase, expected: TurnKind) -> None:
    assert classify(state(kind, phase)) == expected


def test_repeat_counts_as_what_was_repeated() -> None:
    assert classify(state("repeat", Phase.TECHNICAL, repeat_of="ask")) == "open"
    assert classify(state("repeat", Phase.OPENING, repeat_of="opening")) == "short"


def test_no_state_or_directive_is_open() -> None:
    assert classify(None) == "open"
    assert classify(state(None, Phase.OPENING)) == "open"


def test_endpointing_values_come_from_settings() -> None:
    settings = TurnSettings.model_validate({})
    assert endpointing_for("short", settings) == Endpointing(0.6, 2.0)
    assert endpointing_for("open", settings) == Endpointing(1.2, 3.0)
    custom = TurnSettings.model_validate({"open_min_delay_s": 2.0, "open_max_delay_s": 5.0})
    assert endpointing_for("open", custom) == Endpointing(2.0, 5.0)


def test_max_below_min_is_rejected() -> None:
    with pytest.raises(ValueError, match="TURN_OPEN_MAX_DELAY_S"):
        TurnSettings.model_validate({"open_min_delay_s": 3.0, "open_max_delay_s": 2.0})


def test_long_answer_after_a_short_question_waits_like_an_open_answer() -> None:
    # “Ready?” 之后直接开始自我介绍：说到 5 个英文词就不再 0.6 秒接话（C56）
    english = TurnSettings.model_validate({}).for_language("en")
    keywords = default_keywords()
    assert adjust_for_transcript("short", "Yes, I'm ready.", english, keywords) == Endpointing(
        0.6, 2.0
    )
    long = "Yes. My name is Chen Yu, I'm a backend engineer."
    assert adjust_for_transcript("short", long, english, keywords) == Endpointing(2.0, 3.0)
    chinese = TurnSettings.model_validate({})
    assert adjust_for_transcript("short", "好的，我叫陈宇，是后端", chinese, keywords) == (
        Endpointing(1.2, 3.0)
    )


def test_dangling_ending_raises_only_the_max_delay() -> None:
    settings = TurnSettings.model_validate({}).for_language("en")
    keywords = default_keywords()
    half = "We moved the queue to Kafka because"
    assert adjust_for_transcript("open", half, settings, keywords) == Endpointing(2.0, 5.0)
    assert adjust_for_transcript("short", "Yes, and", settings, keywords) == Endpointing(0.6, 5.0)
    done = "We moved the queue to Kafka."
    assert adjust_for_transcript("open", done, settings, keywords) == Endpointing(2.0, 3.0)
    # 上限本来就更长时不缩短
    roomy = settings.model_copy(update={"open_max_delay_s": 8.0})
    assert adjust_for_transcript("open", half, roomy, keywords) == Endpointing(2.0, 8.0)
