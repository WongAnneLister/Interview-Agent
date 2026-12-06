"""前台面试官：按状态机指令流式生成台词，并按句切分给语音层。"""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence

import structlog
from pydantic import BaseModel, ConfigDict, Field

from interview.db.models import InterviewStyle, Language, TurnRole, UsageRole
from interview.domain import interviewer_tasks_en as en
from interview.domain.state_machine import Directive, Phase, Reason
from interview.observability.tracing import OpenSpan, open_span
from interview.prompts.loader import get_prompt_library
from interview.providers.base import ChatMessage, LLMProvider, LLMStream

MAX_HISTORY_TURNS = 12
MAX_SENTENCE_CHARS = 60

_CJK_END = frozenset("。！？；…")
_EN_END = frozenset(".!?;")
_SENTENCE_END = _CJK_END | _EN_END
_RIGHT = frozenset("”’」』）)")
_COMMA = frozenset("，,、")
_ABBREVIATION = re.compile(r"(?:mr|mrs|dr|e\.g|i\.e|vs|etc)\.$", re.IGNORECASE)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HEADING = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]*")
_LIST = re.compile(r"(?m)^[ \t]*(?:[-*•]|\d+[.)])[ \t]+")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")

# 英文面试里模型偶尔整句说中文（PR-30 实测开场整段中文）：第一句就跑偏时带上这条重新生成一次
ENGLISH_ONLY = "Reply in English only. Do not use any Chinese."
# 重新生成后仍然没有一句英文时，按指令种类说的兜底话（ask 的题目原文另由代码念出）
_EN_FALLBACK: Mapping[str, str] = {
    "opening": (
        "Hi, I'm your AI interviewer today. We'll start with a short self-introduction, "
        "then go through a few questions. Are you ready?"
    ),
    "check_in": "Take your time. Would you like a hint, or shall we move on?",
    "pause": "Sure, let's pause here. Just tell me when you're ready to continue.",
    "closing": "Thank you for your time today. Your report will be ready shortly. Goodbye.",
}
_EN_DEFAULT_FALLBACK = "Could you tell me a bit more about that?"
# 模型说完没提问时，让它接着补一句问题（C44：只说了 “Let's clarify that.” 就停下）
_ASK_NOW: Mapping[Language, str] = {
    Language.ZH: (
        "你刚才的话没有提问，候选人不知道该说什么。接着只说一句以问号结尾的问题，不要重复刚才的话。"
    ),
    Language.EN: (
        "You did not ask a question, so the candidate does not know what to answer. "
        "Continue with exactly one question ending with a question mark. "
        "Do not repeat what you just said. Reply in English only."
    ),
}
# 这些指令说完不需要候选人回答
_NO_QUESTION_KINDS = frozenset({"closing", "pause"})
_QUESTION_END = re.compile(r"[?？][\s”’」』）)]*$")
# 模型偶尔漏掉问号（“Can you introduce yourself”），代码当成没提问又补问一遍（C58）
_EN_QUESTION_START = re.compile(
    r"^(?:can|could|would|will|do|does|did|is|are|have|has|what|how|why|when|where|which|who)\b",
    re.IGNORECASE,
)
_ENDS_SENTENCE = re.compile(r"[.!?。！？…][\s\"”’)）]*$")
_NOT_WORD = re.compile(r"[\W_]+")


def _same_words(text: str) -> str:
    """比较重复用：去掉标点空格、忽略大小写（“Mm-hmm.” 和 “mm hmm” 算同一句）。"""
    return _NOT_WORD.sub("", text).casefold()


def close_question(sentence: str) -> str:
    """英文句子没有结尾标点、又以疑问词开头时补上问号。"""
    if _ENDS_SENTENCE.search(sentence) or not _EN_QUESTION_START.match(sentence):
        return sentence
    return sentence + "?"


_PHASE_LABELS: Mapping[Phase, str] = {
    Phase.OPENING: "开场",
    Phase.SELF_INTRO: "自我介绍",
    Phase.RESUME_DEEP_DIVE: "简历深挖",
    Phase.TECHNICAL: "技术问题",
    Phase.BEHAVIORAL: "行为问题",
    Phase.CANDIDATE_QUESTIONS: "候选人提问",
    Phase.CLOSING: "收尾",
}
_REASON_HINTS: Mapping[str, str] = {
    "stage_timeout": "时间到了，自然地收尾这道题再进入下一部分。",
    "total_timeout": "总时间到了，自然地收尾并准备结束。",
    "user_skip": "候选人想跳过这道题，自然过渡到下一题。",
    "user_end": "候选人想结束面试，自然收尾。",
    "follow_up_limit": "追问次数已到上限，准备换下一题。",
}

log = structlog.get_logger(__name__)


class HistoryTurn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: TurnRole
    text: str


class InterviewerInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    directive: Directive
    style: InterviewStyle
    language: Language
    history: list[HistoryTurn] = Field(default_factory=list[HistoryTurn])
    candidate_name: str = ""
    # 编排器在这一轮开头已经说出的过渡语（如“嗯，明白了。”）；模型不要再说一遍
    transition_spoken: str = ""


# 没有题目的阶段里接完话怎么把话轮交回候选人（PR-29 语音实测：只接话不提问，候选人不知道该说什么）
_CONVERSE_HANDBACK: Mapping[Phase, str] = {
    Phase.OPENING: "最后问一个轻松的小问题让候选人开口，例如今天状态怎么样。",
    Phase.SELF_INTRO: "最后请候选人开始或继续自我介绍。",
    Phase.CANDIDATE_QUESTIONS: "最后问候选人还有没有别的问题。",
}


# 候选人反问“什么意思”时（C44 实测被当成回答直接换题）
_CLARIFY_LEAD = (
    "候选人没听懂上一条内容，在反问。先用一两句更简单、更具体的话解释它在问什么，"
    "可以举一个小场景帮助理解；不给答案，不提示要点。然后再把问题问一遍。"
)


def _with_reason(text: str, reason: Reason | None) -> str:
    hint = _REASON_HINTS.get(reason) if reason is not None else None
    return f"{text}\n提示：{hint}" if hint else text


def _base_task(directive: Directive) -> str:
    phase = directive.phase
    question = directive.question_text or ""
    if directive.kind == "opening":
        return (
            "开场：向候选人打招呼，介绍本场面试的流程，并说明本次面试由 AI 面试官进行。"
            "最后用一个简短的问题把话轮交给候选人，例如问对方是否准备好了。"
        )
    if directive.kind == "stage_prompt":
        label = _PHASE_LABELS.get(phase, phase.value)
        text = f"引导进入新阶段（{label}，{phase.value}）。"
        if directive.transition_from is not None:
            text += f"从 {directive.transition_from.value} 过渡到 {phase.value}。"
        return text
    if directive.kind == "ask":
        # 原来只让模型说过渡语、题目原文由代码照念（C22），听起来像照单念题（C44）。
        # 现在让模型接住候选人的话、用口语把题问出来；没以问句结尾时代码再补上题目原文
        text = (
            "先用半句话接住候选人上一轮说的一个具体点（只复述或回应，不评价对错）；"
            "候选人上一轮说不会、没听清或只说了一两个字时跳过这半句。"
            "然后用口语把下一道题问出来：意思和考察范围不变，题目里的条件和限定不能丢，"
            "可以换说法、拆短句，但不要加提示或答案；最后一句必须是以问号结尾的问句。"
        )
        if directive.transition_from is not None:
            text += f"这是从 {directive.transition_from.value} 进入 {phase.value}，先用半句话点明。"
        if question:
            text += f"\n下一道题：{question}"
        return text
    if directive.kind == "follow_up":
        parts = ["围绕追问方向追问一句，不要把追问方向原样念出来。"]
        if question:
            parts.append(f"参考主问题：{question}")
        if directive.focus:
            parts.append(f"追问方向：{directive.focus}")
        return "\n".join(parts)
    if directive.kind == "converse":
        text = f"在当前阶段（{phase.value}）自然接话，例如回应候选人的提问或寒暄。"
        if question:
            return f"{text}接完话用一句话把话题引回当前题目，请候选人回答。\n当前题目：{question}"
        return text + _CONVERSE_HANDBACK.get(phase, "最后用一句话把话轮交回候选人。")
    if directive.kind == "check_in":
        text = "候选人思考超时，温和地询问要不要给一点提示，或者换一道题。"
        if question:
            text += f"当前题目：{question}"
        return text
    if directive.kind == "pause":
        return "确认暂停，告诉候选人随时可以继续。"
    if directive.kind == "resume":
        return "说“我们继续”，并复述当前题目。" + (f"当前题目：{question}" if question else "")
    if directive.kind == "closing":
        return "感谢候选人，说明报告稍后生成，并道别。"
    return "按指令继续。"


def ends_with_question(text: str) -> bool:
    """这句话是不是以问句结尾（看最后的问号，忽略收尾的引号括号）。"""
    return bool(_QUESTION_END.search(text.strip()))


def appended_kind(directive: Directive) -> str:
    return (directive.repeat_of if directive.kind == "repeat" else None) or directive.kind


def needs_question(directive: Directive) -> bool:
    """这条指令说完要不要把话轮交回候选人（以问句结尾）。"""
    kind = directive.repeat_of if directive.kind == "repeat" else directive.kind
    return (kind or directive.kind) not in _NO_QUESTION_KINDS


def last_question(history: Sequence[HistoryTurn]) -> str | None:
    """面试官最近一次真正问出口的问题（最后一句问句）。"""
    for turn in reversed(history):
        if turn.role != TurnRole.INTERVIEWER:
            continue
        for sentence in reversed(_split_sentences(turn.text)):
            if ends_with_question(sentence):
                return sentence
    return None


def last_sentence_heard(full: str, spoken: str) -> bool:
    """被打断的一段话里，最后一句（通常是问题）有没有完整播出来（C60）。"""
    sentences = [s for s in _split_sentences(full) if _same_words(s)]
    return not sentences or _same_words(sentences[-1]) in _same_words(spoken)


def _split_sentences(text: str) -> list[str]:
    splitter = SentenceSplitter()
    return [*splitter.feed(text), *splitter.flush()]


def appended_question(directive: Directive, history: Sequence[HistoryTurn] = ()) -> str | None:
    """模型（含补问一次）仍没以问句结尾时，由代码接在后面念出的问题。

    提问（含重复、解释）补题目原文，保证题目一定被问出来（C22）；
    其他要交回话轮的指令补面试官上一次真正问过的问题，没有就补当前题目（C45：
    原来补一句通用的 “Could you tell me a bit more about that?”，候选人请求重复时答非所问）。
    """
    kind = directive.repeat_of if directive.kind == "repeat" else directive.kind
    if kind == "ask":
        return directive.question_text or None
    if not needs_question(directive):
        return None
    return last_question(history) or directive.question_text or None


def _task_text(directive: Directive, language: Language = Language.ZH) -> str:
    if language == Language.EN:
        return en.task_text(directive)
    if directive.kind == "repeat":
        lead = (
            _CLARIFY_LEAD
            if directive.reason == "user_clarify"
            else "把上一条内容换个说法再说一遍。"
        )
        reason = None if directive.reason == "user_clarify" else directive.reason
        base_kind = directive.repeat_of
        if base_kind and base_kind != "repeat":
            base = directive.model_copy(
                update={"kind": base_kind, "repeat_of": None, "reason": None}
            )
            return _with_reason(lead + _task_text(base), reason)
        return _with_reason(lead, reason)
    return _with_reason(_base_task(directive), directive.reason)


_WORD = re.compile(r"[A-Za-z0-9']+")
MIN_SUBSTANTIVE_HAN = 6
MIN_SUBSTANTIVE_WORDS = 4


def is_substantive(text: str) -> bool:
    """候选人这一轮够不够一句话的内容。太短（“yeah.”、识别错的 “Padden”）时不先说过渡语：
    评估还没出结果就回一句 “Got it.”，像是听懂了一个没听懂的回答（PR-37 首场英文实测）。"""
    han = len(_HAN.findall(text))
    if han:
        return han >= MIN_SUBSTANTIVE_HAN
    return len(_WORD.findall(text)) >= MIN_SUBSTANTIVE_WORDS


def is_mostly_chinese(text: str) -> bool:
    """按字数比较汉字和英文字母（一个汉字约等于一个词）：英文句里夹公司名之类的中文不算。"""
    return len(_HAN.findall(text)) * 2 > len(_LATIN.findall(text))


def english_fallback(directive: Directive) -> str | None:
    kind = directive.repeat_of if directive.kind == "repeat" else directive.kind
    if kind == "ask":
        return None  # 只缺一句过渡语，题目照样念
    return _EN_FALLBACK.get(kind or "", _EN_DEFAULT_FALLBACK)


def clean_output(text: str) -> str:
    text = _LINK.sub(r"\1", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = _HEADING.sub("", text)
    text = _LIST.sub("", text)
    return text.strip()


class SentenceSplitter:
    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, chunk: str) -> list[str]:
        if not chunk:
            return []
        self._buffer += chunk
        return self._drain(flush=False)

    def flush(self) -> list[str]:
        return self._drain(flush=True)

    def _drain(self, *, flush: bool) -> list[str]:
        sentences: list[str] = []
        while self._buffer:
            end = self._find_end(flush=flush)
            if end is not None:
                sentence = self._buffer[:end].strip()
                self._buffer = self._buffer[end:].lstrip()
                if sentence:
                    sentences.append(sentence)
                continue
            if not flush and len(self._buffer) > MAX_SENTENCE_CHARS:
                comma = max(self._buffer.rfind(char) for char in _COMMA)
                if comma > 0:
                    sentence = self._buffer[: comma + 1].strip()
                    self._buffer = self._buffer[comma + 1 :].lstrip()
                    if sentence:
                        sentences.append(sentence)
                    continue
            break
        if flush and self._buffer:
            sentence = self._buffer.strip()
            self._buffer = ""
            if sentence:
                sentences.append(sentence)
        return sentences

    def _find_end(self, *, flush: bool) -> int | None:
        for index, char in enumerate(self._buffer):
            if char not in _SENTENCE_END:
                continue
            if char == "." and not self._period_is_end(index, flush=flush):
                continue
            end = index + 1
            while end < len(self._buffer) and (
                self._buffer[end] in _SENTENCE_END or self._buffer[end] in _RIGHT
            ):
                end += 1
            # 标点在缓冲末尾时，下一段可能还有“！”“””这类要并进同一句的字符，先等
            if end == len(self._buffer) and not flush:
                return None
            return end
        return None

    def _period_is_end(self, index: int, *, flush: bool) -> bool:
        if _ABBREVIATION.search(self._buffer[: index + 1]):
            return False
        rest = self._buffer[index + 1 :].lstrip("".join(_RIGHT))
        return flush if not rest else rest[0].isspace()


TRANSITIONS: Mapping[Language, Mapping[InterviewStyle, tuple[str, ...]]] = {
    Language.ZH: {
        InterviewStyle.GENTLE: (
            "嗯，明白了。",
            "好的。",
            "嗯，好。",
            "了解。",
            "好的，谢谢。",
            "嗯。",
        ),
        # 只放中性的确认语：“继续。”这类带指令的话接在“换下一题”前面会自相矛盾（PR-29 实测）
        InterviewStyle.PRESSURE: ("好。", "嗯。", "明白。", "了解。", "行。", "知道了。"),
    },
    Language.EN: {
        InterviewStyle.GENTLE: ("I see.", "Okay.", "Got it.", "Thanks.", "Right.", "Mm-hmm."),
        InterviewStyle.PRESSURE: ("Okay.", "Right.", "Got it.", "Noted.", "Fine.", "Understood."),
    },
}


class TransitionPicker:
    def __init__(
        self,
        language: Language,
        style: InterviewStyle,
        *,
        rng: random.Random | None = None,
        avoid_last: int = 2,
    ) -> None:
        self._options = TRANSITIONS[language][style]
        if avoid_last < 0 or avoid_last >= len(self._options):
            raise ValueError("avoid_last 必须在 0 到可选句数减一之间")
        self._avoid_last = avoid_last
        self._rng = rng or random.Random()  # noqa: S311
        self._recent: list[str] = []

    @property
    def options(self) -> tuple[str, ...]:
        return self._options

    def pick(self) -> str:
        forbidden: set[str] = set(self._recent[-self._avoid_last :]) if self._avoid_last else set()
        candidates = [item for item in self._options if item not in forbidden]
        choice = self._rng.choice(candidates)
        self._recent.append(choice)
        self._recent = self._recent[-self._avoid_last :] if self._avoid_last else []
        return choice


class Utterance:
    def __init__(
        self,
        llm: LLMProvider,
        messages: Sequence[ChatMessage],
        *,
        interview_id: uuid.UUID,
        kind: str,
        language: Language,
        fallback: str | None = None,
        must_ask: bool = False,
        already_said: str = "",
    ) -> None:
        self._llm = llm
        # 这一轮已经说出的话（编排器先说的过渡语）；模型再说一遍就不播（C58）
        self._said = {_same_words(already_said)} - {""}
        self._must_ask = must_ask
        self._language = language
        self._messages = list(messages)
        self._english = language == Language.EN
        self._fallback = fallback
        self._interview_id = interview_id
        self._kind = kind
        self._separator = " " if language == Language.EN else ""
        self._parts: list[str] = []
        self._sentences = 0
        self._first_sentence_ms: float | None = None
        self._cancelled = False
        self._done = False
        self._gen: AsyncGenerator[str, None] | None = None
        self._pending: asyncio.Future[str] | None = None

    def __aiter__(self) -> AsyncIterator[str]:
        return self

    async def __anext__(self) -> str:
        if self._done:
            raise StopAsyncIteration
        if self._gen is None:
            self._gen = self._run()
        # 放进任务里等，aclose() 才能从别的协程（如语音层检测到打断）取消它
        self._pending = asyncio.ensure_future(anext(self._gen))
        try:
            return await self._pending
        except StopAsyncIteration:
            self._done = True
            raise
        except asyncio.CancelledError:
            if self._cancelled:
                raise StopAsyncIteration from None
            raise
        finally:
            self._pending = None

    @property
    def text(self) -> str:
        return self._separator.join(self._parts)

    @property
    def first_sentence_ms(self) -> float | None:
        return self._first_sentence_ms

    async def aclose(self) -> None:
        if self._done:
            return
        self._cancelled = True
        pending = self._pending
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                await pending
        if self._gen is not None:
            await self._gen.aclose()
        self._done = True

    async def _run(self) -> AsyncGenerator[str, None]:
        started = time.perf_counter()
        span = open_span(
            "interviewer.speak",
            interview_id=str(self._interview_id),
            role=UsageRole.FRONT.value,
        )
        current = span.span
        error: BaseException | None = None
        try:
            messages = self._messages
            for attempt in range(2):
                retry = False
                with span.activate():
                    stream = self._llm.stream_chat(
                        messages, max_tokens=200, temperature=0.7, extra=None
                    )
                async with stream, contextlib.aclosing(self._sentences_of(stream, span)) as found:
                    async for sentence in found:
                        if self._english and is_mostly_chinese(sentence):
                            if not self._parts and attempt == 0:
                                retry = True
                                break
                            self._wrong_language("dropped")
                            continue
                        if self._repeated(sentence):
                            continue
                        self._keep(sentence, started)
                        yield sentence
                if not retry:
                    break
                self._wrong_language("retried")
                messages = [*self._messages, ChatMessage(role="user", content=ENGLISH_ONLY)]
            if not self._parts and self._fallback is not None:
                self._wrong_language("fallback")
                self._keep(self._fallback, started)
                yield self._fallback
            if self._must_ask and self._parts and not ends_with_question(self.text):
                # 前面的话已经在播，这里补问一句；还没问出来的由调用方补上一次的问题
                log.info("interviewer_asked_again", kind=self._kind)
                async for sentence in self._ask_now(span, started):
                    yield sentence
        except (asyncio.CancelledError, GeneratorExit):
            self._cancelled = True
            raise
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._done = True
            latency_ms = int((time.perf_counter() - started) * 1000)
            current.set_attribute("directive.kind", self._kind)
            current.set_attribute("interviewer.sentences", self._sentences)
            if self._first_sentence_ms is not None:
                current.set_attribute("interviewer.first_sentence_ms", self._first_sentence_ms)
            current.set_attribute("interviewer.cancelled", self._cancelled)
            span.end(error)
            log.info(
                "interviewer_spoke",
                kind=self._kind,
                sentences=self._sentences,
                latency_ms=latency_ms,
                first_sentence_ms=self._first_sentence_ms,
                cancelled=self._cancelled,
            )

    async def _ask_now(self, span: OpenSpan, started: float) -> AsyncGenerator[str, None]:
        messages = [
            *self._messages,
            ChatMessage(role="assistant", content=self.text),
            ChatMessage(role="user", content=_ASK_NOW[self._language]),
        ]
        with span.activate():
            stream = self._llm.stream_chat(messages, max_tokens=100, temperature=0.7, extra=None)
        async with stream, contextlib.aclosing(self._sentences_of(stream, span)) as found:
            async for sentence in found:
                if self._english and is_mostly_chinese(sentence):
                    continue
                if self._repeated(sentence):
                    continue
                self._keep(sentence, started)
                yield sentence
                if ends_with_question(sentence):
                    return

    async def _sentences_of(self, stream: LLMStream, span: OpenSpan) -> AsyncGenerator[str, None]:
        splitter = SentenceSplitter()
        while True:
            with span.activate():
                try:
                    chunk = await anext(stream)
                except StopAsyncIteration:
                    break
            for sentence in splitter.feed(chunk):
                if cleaned := clean_output(sentence):
                    yield cleaned
        for sentence in splitter.flush():
            if cleaned := clean_output(sentence):
                yield close_question(cleaned) if self._english else cleaned

    def _repeated(self, sentence: str) -> bool:
        """同一轮里一字不差（忽略标点大小写）又说一遍的句子不播：补问时模型常把前面的话重复一遍。"""
        key = _same_words(sentence)
        if key and key in self._said:
            log.info("interviewer_repeat_dropped", kind=self._kind)
            return True
        self._said.add(key)
        return False

    def _keep(self, sentence: str, started: float) -> None:
        self._parts.append(sentence)
        self._sentences += 1
        if self._first_sentence_ms is None:
            self._first_sentence_ms = (time.perf_counter() - started) * 1000

    def _wrong_language(self, action: str) -> None:
        # 只记动作，不记台词原文（日志不出现对话内容）
        log.warning("interviewer_wrong_language", kind=self._kind, action=action)


def _is_opening(directive: Directive) -> bool:
    return directive.kind == "opening" or (
        directive.kind == "repeat" and directive.repeat_of == "opening"
    )


def speak(llm: LLMProvider, data: InterviewerInput, *, interview_id: uuid.UUID) -> Utterance:
    english = data.language == Language.EN
    task = _task_text(data.directive, data.language)
    if needs_question(data.directive) and appended_kind(data.directive) != "ask":
        # C45：追问、重复、接话常常只说一句过渡就停下
        task += (
            en.MUST_ASK if english else "\n最后一句必须是以问号结尾的问句，让候选人知道要回答什么。"
        )
    if data.candidate_name and _is_opening(data.directive):
        name = data.candidate_name
        task += en.candidate_name_line(name) if english else f"\n候选人称呼：{name}"
    if data.transition_spoken:
        # 编排器已经先说了一句过渡语盖住评估等待；模型再过渡一次就成了“Okay. Okay, moving on.”
        task += (
            en.transition_line(data.transition_spoken)
            if english
            else (
                f"\n你刚刚已经说过“{data.transition_spoken}”，不要重复它，"
                "也不要再用“好的”“明白”“Okay”这类套话开头，直接接着说。"
            )
        )
    labels = ("Interviewer: ", "Candidate: ") if english else ("面试官：", "候选人：")
    history = "\n".join(
        f"{labels[0] if turn.role == TurnRole.INTERVIEWER else labels[1]}{turn.text}"
        for turn in data.history[-MAX_HISTORY_TURNS:]
    )
    library = get_prompt_library()
    prompt = library.render(
        library.localized_id("interviewer", data.language.value),
        task=task,
        history=history,
        style=data.style.value,
        language=data.language.value,
    )
    return Utterance(
        llm,
        prompt.messages,
        interview_id=interview_id,
        kind=data.directive.kind,
        language=data.language,
        fallback=english_fallback(data.directive) if data.language == Language.EN else None,
        # 提问由代码补题目原文（appended_question），不用再让模型补问
        must_ask=needs_question(data.directive) and appended_kind(data.directive) != "ask",
        already_said=data.transition_spoken,
    )
