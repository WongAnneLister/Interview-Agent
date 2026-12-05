"""英文面试每一轮给前台模型的任务说明（PR-37）。

中文版在 interviewer.py（_base_task / _task_text），两边的指令种类和规则一一对应；
英文版额外照顾非母语候选人：用常见词、短句，没听懂时拆小、举场景，不复述术语。
"""

from __future__ import annotations

from collections.abc import Mapping

from interview.domain.state_machine import Directive, Phase, Reason

PHASE_LABELS: Mapping[Phase, str] = {
    Phase.OPENING: "opening",
    Phase.SELF_INTRO: "self-introduction",
    Phase.RESUME_DEEP_DIVE: "resume deep dive",
    Phase.TECHNICAL: "technical questions",
    Phase.BEHAVIORAL: "behavioral questions",
    Phase.CANDIDATE_QUESTIONS: "candidate's questions",
    Phase.CLOSING: "closing",
}
REASON_HINTS: Mapping[str, str] = {
    "stage_timeout": "Time for this part is up. Wrap up this question naturally and move on.",
    "total_timeout": "The interview time is up. Wrap up naturally and get ready to finish.",
    "user_skip": "The candidate wants to skip this question. Move to the next one naturally.",
    "user_end": "The candidate wants to end the interview. Wrap up naturally.",
    "follow_up_limit": "The follow-up limit is reached. Get ready for the next question.",
}
CONVERSE_HANDBACK: Mapping[Phase, str] = {
    Phase.OPENING: (
        "Then ask one easy small question to get them talking, e.g. how their day is going."
    ),
    Phase.SELF_INTRO: "Then invite the candidate to start or continue their self-introduction.",
    Phase.CANDIDATE_QUESTIONS: "Then ask whether they have any other questions.",
}
CLARIFY_LEAD = (
    "The candidate did not understand your last question and is asking about it. "
    "First explain in one or two sentences what you are asking, using simpler, everyday words; "
    "split it into a smaller first step or give a tiny concrete scenario. Do not reuse the same "
    "jargon, do not give the answer or the key points. Then ask the simpler question. "
)
REPEAT_LEAD = "Say your last message again in different, simpler words. "
MUST_ASK = (
    "\nYour last sentence must be a question ending with a question mark, so the candidate "
    "knows what to answer."
)


def candidate_name_line(name: str) -> str:
    return f"\nThe candidate's name: {name}"


def transition_line(transition: str) -> str:
    # 编排器已先说过渡语盖住评估等待；模型再过渡一次就成了 “Okay. Okay, moving on.”
    return (
        f'\nYou have just said "{transition}". Do not repeat it, and do not start with filler '
        'such as "Okay", "Great" or "Got it". Go straight on.'
    )


def _with_reason(text: str, reason: Reason | None) -> str:
    hint = REASON_HINTS.get(reason) if reason is not None else None
    return f"{text}\nNote: {hint}" if hint else text


def _label(phase: Phase) -> str:
    return PHASE_LABELS.get(phase, phase.value)


def base_task(directive: Directive) -> str:
    phase = directive.phase
    question = directive.question_text or ""
    kind = directive.kind
    if kind == "opening":
        return (
            "Opening: greet the candidate, say this interview is run by an AI interviewer, and "
            "briefly explain the flow (a short self-introduction, then a few questions). "
            "End with a short question to hand over, e.g. whether they are ready."
        )
    if kind == "stage_prompt":
        text = f"Lead into the next part: {_label(phase)}."
        if directive.transition_from is not None:
            text += f" We are moving on from {_label(directive.transition_from)}."
        return text
    if kind == "ask":
        text = (
            "First, in half a sentence, pick up one concrete thing the candidate just said "
            "(only echo or react to it, do not judge it). Skip this if their last reply was "
            "'I don't know', unclear, or only a word or two. Then ask the next question in "
            "spoken, plain English: keep its meaning, scope and conditions, you may rephrase "
            "or split it into short sentences, but add no hints or answers. The last sentence "
            "must be a question ending with a question mark."
        )
        if directive.transition_from is not None:
            moved = f"{_label(directive.transition_from)} to {_label(phase)}"
            text += f" This moves from {moved}; say so briefly first."
        if question:
            text += f"\nNext question: {question}"
        return text
    if kind == "follow_up":
        parts = [
            "Ask one follow-up in the direction below, building on what the candidate just said. "
            "Do not read the direction out."
        ]
        if question:
            parts.append(f"Main question for reference: {question}")
        if directive.focus:
            parts.append(f"Follow-up direction: {directive.focus}")
        return "\n".join(parts)
    if kind == "converse":
        text = (
            f"Respond naturally in the current part ({_label(phase)}), "
            "e.g. answer the candidate's question or small talk."
        )
        if question:
            return (
                f"{text} Then bring the conversation back to the current question in one "
                f"sentence and ask the candidate to answer.\nCurrent question: {question}"
            )
        return f"{text} " + CONVERSE_HANDBACK.get(
            phase, "Then hand the turn back to the candidate in one sentence."
        )
    if kind == "check_in":
        text = (
            "The candidate has been thinking for a while. Kindly ask whether they would like "
            "a small hint or prefer to move to another question."
        )
        return f"{text}\nCurrent question: {question}" if question else text
    if kind == "pause":
        return "Confirm the pause and tell the candidate they can continue whenever they are ready."
    if kind == "resume":
        text = 'Say "Let\'s continue" and restate the current question in plain words.'
        return f"{text}\nCurrent question: {question}" if question else text
    if kind == "closing":
        return "Thank the candidate, say the report will be ready shortly, and say goodbye."
    return "Continue as instructed."


def task_text(directive: Directive) -> str:
    if directive.kind == "repeat":
        clarify = directive.reason == "user_clarify"
        lead = CLARIFY_LEAD if clarify else REPEAT_LEAD
        reason = None if clarify else directive.reason
        base_kind = directive.repeat_of
        if base_kind and base_kind != "repeat":
            base = directive.model_copy(
                update={"kind": base_kind, "repeat_of": None, "reason": None}
            )
            return _with_reason(lead + base_task(base), reason)
        return _with_reason(lead, reason)
    return _with_reason(base_task(directive), directive.reason)
