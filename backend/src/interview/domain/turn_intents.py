"""候选人一句话里不用大模型也能确定的意图。

请面试官再说一遍：这种请求不该交给实时评估去猜，评估失败或超时时会按“换下一题”降级，
候选人说“请再说一遍”反而跳到了下一题（PR-29 语音实测，C33）。这里用规则识别，命中就直接重复。

只认短句：长回答里出现“重复”“repeat”多半是在讲技术内容（如幂等、重复下单），不能误判。

PR-30：“我想一下”（要思考时间）和“我说完了”（立即结束本轮）的词表放在
backend/config/turn_keywords.yaml（TURN_KEYWORDS_FILE），中英各一组；“请重复”需要模式匹配，留在代码里。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

import yaml

from interview.config import DEFAULT_TURN_KEYWORDS_FILE

_CJK = re.compile(r"[一-鿿]")
MAX_CJK_CHARS = 30  # 含汉字时最多这么多字
MAX_WORDS = 12  # 英文最多这么多词

_REPEAT_ZH = re.compile(
    r"(再|重新)(说|讲|问|念|读)(一)?(遍|次|下)"
    r"|请重复|重复(一下|一遍|一次)"  # 不认单独的“重复下”：会误中“重复下单”
    r"|没(有)?听(清|清楚|懂|到|明白)"
    r"|(题目|问题)是(什么|啥)"
    r"|刚才(问|说)的是(什么|啥)"
    r"|^\W*(啊|嗯)?\W*(什么|啥)\W*$"  # 只说一句“啊？什么？”
)
_REPEAT_EN = re.compile(
    r"\b(say|ask|read) (it|that|the question) again\b"
    r"|\bsay again\b"
    # 只说一句 “Sorry?” / “ah sorry?” / “What?” 是没听清（C44、C45 实测）
    # “Padden”：首场英文实测 “Pardon” 的识别结果（PR-37）
    r"|^\W*((ah|uh|um|er|oh|hmm)\W+)?(sorry|pardon|padden|parden|what|huh)\W*$"
    r"|\b(can|could|would) you (please )?repeat\b"
    r"|\bplease repeat\b|\brepeat (that|it|the question|please)\b"
    r"|\bcome again\b|\bpardon\b|\bone more time\b"
    r"|\bdid ?n[o']?t (hear|catch|get) (it|that|the question|you)\b"
    r"|\bwhat('?s| is| was) the question\b"
    r"|\bwhat('?s| is| was) your question\b",
    re.IGNORECASE,
)


def _short(text: str) -> bool:
    if _CJK.search(text):
        return len(text) <= MAX_CJK_CHARS
    return len(text.split()) <= MAX_WORDS


def is_repeat_request(text: str) -> bool:
    """候选人这一轮是不是在请面试官再说一遍（中英文都认，候选人常常混说）。

    超过短句长度时见 _request_with_questions；同时在反问意思的算反问（is_clarify_request）。
    """
    stripped = text.strip()
    if not stripped:
        return False
    if _short(stripped):
        return _is_repeat(stripped)
    sentences = _request_with_questions(stripped)
    return any(map(_is_repeat, sentences)) and not any(map(_is_clarify, sentences))


def _is_repeat(text: str) -> bool:
    return bool(_REPEAT_ZH.search(text) or _REPEAT_EN.search(text))


# 候选人没听懂题目、在反问（C44 实测 “What is the real case?” 被当成回答直接换题）
_CLARIFY_ZH = re.compile(
    r"什么意思|啥意思|(指|说)的是(什么|啥|哪)"
    r"|没(太)?(懂|明白|理解)(你|您)?(的意思|说的|问的|题目|这个问题)"
    r"|不(太)?(明白|理解)(你|您)?(的意思|说的|问的|题目|这个问题)"
    r"|能(不能)?(解释|举个例子)|举个例子(吗|呢)?$"
    r"|^\W*(关于|指)?(什么|哪个|哪)(方面|项目|部分)\W*$"
    # 单说“我不懂 / 不会”是在说不会答，交给评估（给提示或换题），不算反问
)
_CLARIFY_EN = re.compile(
    r"\bwhat do you mean\b|\bwhat does (that|it|this|\w+) mean\b"
    r"|^\W*what('?s| is| are) (the|a|an|that|this)\b"
    r"|\b(can|could) you (please )?(explain|clarify|elaborate|give (me )?an example)\b"
    # 非母语候选人常说 “I didn't / can't / don't quite understand”（PR-37）
    r"|\bi (do ?n[o']?t|did ?n[o']?t|can ?n?[o']?t)( really| quite| fully)? "
    r"(understand|get it|get the question|follow)\b"
    r"|\b(more simply|simpler words|simple words|simple english|in simple terms)\b"
    r"|\b(in )?(a )?(simpler|easier|more simple|simple) way\b"  # C64 实测原话
    r"|\bnot sure what you mean\b|\bwhat are you asking\b"
    r"|^\W*(about|of) what\W*$|^\W*which (one|part|project)\W*$",  # “About what?”（C45）
    re.IGNORECASE,
)


def is_clarify_request(text: str) -> bool:
    """候选人这一轮是不是在反问题目的意思（短句才算，长回答里顺带一句不算）。"""
    stripped = text.strip()
    if not stripped:
        return False
    if _short(stripped):
        return _is_clarify(stripped)
    return any(map(_is_clarify, _request_with_questions(stripped)))


def _is_clarify(text: str) -> bool:
    return bool(_CLARIFY_ZH.search(text) or _CLARIFY_EN.search(text))


# 非母语候选人请对方解释时常先复述没听懂的地方，整句超过短句长度（C64 实测 21 个词：
# “Sorry, I don't understand. Millions of events? You mean the tracking service?
# Can you say it again in a simpler way?”）。只放宽到这么长，且每句都得是请求或短问句
MAX_REQUEST_WORDS = 30
MAX_REQUEST_CJK_CHARS = 60
_SENTENCE_END = re.compile(r"(?<=[.?!。？！])\s*")
_QUESTION_END = ("?", "？")


def _request_with_questions(text: str) -> list[str]:
    """长一点的请求：最后一句是请重复 / 请解释，其余每句是请求或短问句，返回各句；否则返回空。

    夹着陈述句的（“We used Kafka. Can you repeat?”）是在答题，不算。
    """
    limit_ok = (
        len(text) <= MAX_REQUEST_CJK_CHARS
        if _CJK.search(text)
        else len(text.split()) <= MAX_REQUEST_WORDS
    )
    if not limit_ok:
        return []
    sentences = [s for s in _SENTENCE_END.split(text) if _words(s)]
    if len(sentences) < 2 or not (_is_repeat(sentences[-1]) or _is_clarify(sentences[-1])):
        return []
    for sentence in sentences:
        request = _is_repeat(sentence) or _is_clarify(sentence)
        if not _short(sentence) or not (request or sentence.rstrip().endswith(_QUESTION_END)):
            return []
    return sentences


_NOISE = re.compile(r"[\W_]+", re.UNICODE)  # 标点、空白：匹配时都忽略


def _squash(text: str) -> str:
    return _NOISE.sub("", unicodedata.normalize("NFKC", text).casefold())


_WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)?")


def _words(text: str) -> list[str]:
    return _WORD.findall(unicodedata.normalize("NFKC", text).casefold())


def answer_units(text: str) -> int:
    """回答有多长：汉字按字、其余按词（中英混说时两者相加）。"""
    return len(_CJK.findall(text)) + len(_WORD.findall(_CJK.sub(" ", text)))


def ends_dangling(text: str, keywords: TurnKeywords | None = None) -> bool:
    """转写停在明显没说完的词上（“and / because / 然后 / 因为”），忽略句尾标点（C56）。"""
    words = _words(text)
    if not words:
        return False
    squashed = "".join(words)
    for phrase in (keywords or default_keywords()).dangling:
        if _CJK.search(phrase):
            if squashed.endswith(phrase.replace(" ", "")):
                return True
        elif words[-len(phrase.split()) :] == phrase.split():
            return True
    return False


@dataclass(frozen=True)
class TurnKeywords:
    think: tuple[str, ...]
    done: tuple[str, ...]
    backchannel: tuple[str, ...] = ()
    dangling: tuple[str, ...] = ()  # 未压缩：英文要按整词比较（“band” 不算以 “and” 结尾）
    add_more: tuple[str, ...] = ()  # 同上，英文按整词比较（C59）

    @classmethod
    def load(cls, path: Path) -> TurnKeywords:
        raw = cast(dict[str, Any], yaml.safe_load(path.read_text(encoding="utf-8")) or {})

        def phrases(group: str, *, required: bool = True) -> tuple[str, ...]:
            by_language = cast(dict[str, list[str]], raw.get(group) or {})
            items = [_squash(str(p)) for words in by_language.values() for p in words or []]
            if not items and required:
                raise ValueError(f"{path}：{group} 词表为空")
            return tuple(sorted(set(items), key=len, reverse=True))

        def word_phrases(group: str) -> tuple[str, ...]:
            by_language = cast(dict[str, list[str]], raw.get(group) or {})
            return tuple(
                " ".join(_words(str(p))) for words in by_language.values() for p in words or []
            )

        return cls(
            think=phrases("think"),
            done=phrases("done"),
            backchannel=phrases("backchannel", required=False),
            dangling=word_phrases("dangling"),
            add_more=tuple(sorted(word_phrases("add_more"), key=len, reverse=True)),
        )


@lru_cache(maxsize=4)
def load_keywords(path: Path) -> TurnKeywords:
    """按路径缓存：每场面试都要用，文件只读一次。"""
    return TurnKeywords.load(path)


def default_keywords() -> TurnKeywords:
    return load_keywords(DEFAULT_TURN_KEYWORDS_FILE)


def is_think_request(text: str, keywords: TurnKeywords | None = None) -> bool:
    """候选人这一轮是不是在要思考时间（短句里含词表里的说法）。"""
    stripped = text.strip()
    if not stripped or not _short(stripped):
        return False
    squashed = _squash(stripped)
    return any(phrase in squashed for phrase in (keywords or default_keywords()).think)


# 请求补充的说法前后只能是这些词（“Sorry, can I add one more thing about that?”），
# 跟着实际内容的（“One more thing, we used Redis locks”）是在回答，照常评估（C59）
_ADD_MORE_FILLER = frozenset(
    (  # noqa: SIM905 一行一个词太长
        "sorry um uh er ah oh hmm hey wait excuse me actually so and also okay ok well yeah yes "
        "sure hold on just quickly quick please if possible before we move about that this it to "
        "the my last previous answer question point a bit more one thing something else here too "
        "first i can may really "
        "comma"  # 识别有时把句首停顿转成 “Comma”（C59 那场评测里出现两次）
    ).split()
)
MAX_ADD_MORE_CJK_EXTRA = 6  # 中文说法前后最多再有几个字（“一下吗”“刚才那个”）


def is_add_more_request(text: str, keywords: TurnKeywords | None = None) -> bool:
    """候选人这一轮是不是只在请求补充（“can I add one more thing?”“我补充一下”）。"""
    stripped = text.strip()
    if not stripped or not _short(stripped):
        return False
    words = _words(stripped)
    squashed = "".join(words)
    for phrase in (keywords or default_keywords()).add_more:  # 已按长度从长到短排好
        if _CJK.search(phrase):
            compact = phrase.replace(" ", "")
            if compact in squashed and len(squashed) - len(compact) <= MAX_ADD_MORE_CJK_EXTRA:
                return True
            continue
        target = phrase.split()
        for at in range(len(words) - len(target) + 1):
            if words[at : at + len(target)] == target:
                rest = words[:at] + words[at + len(target) :]
                if all(word in _ADD_MORE_FILLER for word in rest):
                    return True
    return False


def ends_with_done(text: str, keywords: TurnKeywords | None = None) -> bool:
    """这段转写是不是以“我说完了 / that's all”这类话收尾（忽略句尾标点）。"""
    squashed = _squash(text)
    return bool(squashed) and any(
        squashed.endswith(phrase) for phrase in (keywords or default_keywords()).done
    )


def is_backchannel(text: str, keywords: TurnKeywords | None = None) -> bool:
    """整句只有应答词（“嗯”“对对”“uh-huh, yeah”），不算回答（PR-31）。"""
    rest = _squash(text)
    if not rest:
        return False
    for phrase in (keywords or default_keywords()).backchannel:  # 已按长度从长到短排好
        rest = rest.replace(phrase, "")
    return not rest


# 英文面试的转写清理（C55）：候选人夹杂的中文语气词被自动语种识别成“嗯ん うん。”“呃，天”这类字符，
# 面试官和评估模型会把它们当成内容去理解。只去掉日文假名和单独的语气字，其余中文保留（可能是真内容）
_KANA = re.compile(r"[぀-ヿㇰ-ㇿｦ-ﾟ]+")
# 连着的几个语气字也算（“Uh-huh” 被识别成“啊哈”，C56）
_ZH_FILLER = re.compile(r"(?<![一-鿿])[嗯呃诶欸啊哦噢唉额哎哈]+(?![一-鿿])")
_ZH_PUNCT = str.maketrans(
    {"，": ", ", "。": ". ", "？": "? ", "！": "! ", "、": ", ", "；": "; ", "：": ": "}
)
_SPACES = re.compile(r"\s+")
_ORPHAN_PUNCT = re.compile(r"(^|(?<=[.?!,;:]))\s*[,.;:]+")


def clean_english_transcript(text: str) -> str:
    """去掉英文面试转写里的假名和单独的中文语气字，中文标点换成英文标点；全是语气字时返回空串。"""
    cleaned = _ZH_FILLER.sub(" ", _KANA.sub(" ", text)).translate(_ZH_PUNCT)
    cleaned = _ORPHAN_PUNCT.sub(r"\1", _SPACES.sub(" ", cleaned)).strip()
    cleaned = re.sub(r"\s+([,.?!;:])", r"\1", cleaned)
    return cleaned if any(char.isalnum() for char in cleaned) else ""
