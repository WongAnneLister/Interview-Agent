"""候选人一句话里的明确意图：请重复（正则）、我想一下 / 我说完了（词表）；短句才算。"""

from __future__ import annotations

from pathlib import Path

import pytest

from interview.domain.turn_intents import (
    TurnKeywords,
    answer_units,
    clean_english_transcript,
    ends_dangling,
    ends_with_done,
    is_add_more_request,
    is_backchannel,
    is_clarify_request,
    is_repeat_request,
    is_think_request,
)


@pytest.mark.parametrize(
    "text",
    [
        "Uh, what's your question? Please say it again.",  # PR-29 实测原话
        "Sorry, could you repeat the question?",
        "Can you say that again?",
        "I didn't catch that.",
        "Pardon?",
        "Padden",  # 首场英文实测里 “Pardon” 的识别结果
        "Come again?",
        "What was the question?",
        "我没听清，能再说一遍吗？",
        "请重复一下题目",
        "刚才问的是什么？",
        "题目是什么",
        "嗯，再问一次",
        "不好意思没听懂",
        "Sorry?",
        "Sorry.",
        "ah sorry?",
        "What?",
        "啊？什么？",
    ],
)
def test_repeat_requests(text: str) -> None:
    assert is_repeat_request(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Hello, can you hear me?",
        "I built an idempotent API so repeat orders are not charged twice.",
        "We had to repeat the deployment three times before it stabilized.",
        "我们做了幂等，避免重复下单。",
        "我重新设计了一遍缓存结构。",
        # 长回答里顺带一句也不算：已经是在答题了
        "I didn't catch that bug at first because the logs were sampled, "
        "so we added tracing and found the race between the two writers.",
        "我一开始没听清需求，后来和产品一起把订单状态机重新梳理了一遍，"
        "补上了超时取消和重复回调的处理。",
    ],
)
def test_not_repeat_requests(text: str) -> None:
    assert not is_repeat_request(text)


# ---- 我想一下 / 我说完了（PR-30，词表在 config/turn_keywords.yaml）----


@pytest.mark.parametrize(
    "text",
    [
        "我想一下。",
        "嗯，让我想想",
        "Let me think.",
        "Hmm, give me a moment.",
        "Um, let me see.",
        "Just a moment, please.",
        "稍等一下，我考虑一下",
    ],
)
def test_think_requests(text: str) -> None:
    assert is_think_request(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "我想一下当时的情况，我们的订单量在大促时是平时的十倍，所以先扩了消息队列的分区。",
        "Let me think about how we partitioned the queue: we used the order id as the key "
        "so every order stays in one partition.",
        "我做过支付系统。",
    ],
)
def test_not_think_requests(text: str) -> None:
    assert not is_think_request(text)


# ---- 请求补充（C59）----


@pytest.mark.parametrize(
    "text",
    [
        "Sorry, can I add one more thing about that?",  # 语音层评测的插话原话
        "Comma can I add one more thing?",  # 识别把句首停顿转成 “Comma”
        "Wait, one more thing.",
        "Can I add to my previous answer?",
        "I'd like to add something, if possible.",
        "我补充一下。",
        "嗯，我还想补充一点",
        "可以补充一下吗？",
    ],
)
def test_add_more_requests(text: str) -> None:
    assert is_add_more_request(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "One more thing, we used Redis locks.",  # 说法后面跟着实际内容：是在回答
        "Let me add that we used Redis locks.",
        "我补充一下，我们用了 Redis 分布式锁。",
        "I want to add a cache layer in front of the database because reads dominate "
        "and the hit rate would be high.",  # 长句
        "Can I have a minute?",
    ],
)
def test_not_add_more_requests(text: str) -> None:
    assert not is_add_more_request(text)


@pytest.mark.parametrize(
    "text",
    ["……所以吞吐提升了三倍。就这些。", "我说完了", "And that's all.", "That's it!", "I'm done"],
)
def test_done_phrases_at_the_end(text: str) -> None:
    assert ends_with_done(text)


@pytest.mark.parametrize(
    "text",
    ["", "就这些问题我们当时讨论了很久，最后选了 Kafka", "That's all I knew at first, but then"],
)
def test_done_phrase_not_at_the_end(text: str) -> None:
    assert not ends_with_done(text)


def test_keywords_file_is_configurable(tmp_path: Path) -> None:
    custom = tmp_path / "turn_keywords.yaml"
    custom.write_text("think:\n  zh: [容我想想]\ndone:\n  en: [over to you]\n", encoding="utf-8")
    keywords = TurnKeywords.load(custom)
    assert is_think_request("容我想想", keywords) and not is_think_request("我想一下", keywords)
    assert ends_with_done("Done with the design. Over to you!", keywords)


def test_empty_keyword_group_is_rejected(tmp_path: Path) -> None:
    broken = tmp_path / "turn_keywords.yaml"
    broken.write_text("think:\n  zh: []\ndone:\n  zh: [说完了]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="think"):
        TurnKeywords.load(broken)


# ---- 反问题目的意思（C44）----


@pytest.mark.parametrize(
    "text",
    [
        "What is the real case?",
        "What do you mean? I don't understand.",
        "Could you explain that?",
        "I don't get the question.",
        "Sorry, I didn't understand.",
        "I don't quite understand.",
        "I can't understand the question.",
        "Can you say it more simply?",
        "Could you use simpler words?",
        "这个是什么意思",
        "没懂你的意思",
        "指的是哪个项目？",
        "能举个例子吗",
        "About what?",
        "Which project?",
        "什么方面？",
        "Can you say it in a simpler way?",
        # 先复述没听懂的地方再请对方解释，超过短句长度也算（C64 实测原话）
        "Sorry, I don't understand. Millions of events? You mean the tracking service? "
        "Can you say it again in a simpler way?",
        "Sorry, I am not sure what you mean. The order service or the tracking service? "
        "Could you explain the question?",
        "不好意思，我没太懂你的意思。你说的每天几百万条事件，是指追踪服务那边的吗？能不能解释一下？",
    ],
)
def test_clarify_requests(text: str) -> None:
    assert is_clarify_request(text)


def test_longer_request_that_also_asks_for_meaning_is_a_clarify() -> None:
    # 编排器先判“请重复”：长句里既说没懂又请再说一遍，要按反问处理（先解释再问）
    text = (
        "Sorry, I don't understand. Millions of events? You mean the tracking service? "
        "Can you say it again in a simpler way?"
    )
    assert not is_repeat_request(text)


@pytest.mark.parametrize(
    "text",
    [
        # 复述了几句、最后请对方再说一遍：长一点也算（C64）
        "Sorry, the tracking service? The one with millions of events? Could you repeat the "
        "question please?",
        "Sorry, which part? The retry part or the outbox part? Can you say that again?",
    ],
)
def test_longer_repeat_requests(text: str) -> None:
    assert is_repeat_request(text)
    assert not is_clarify_request(text)


@pytest.mark.parametrize(
    "text",
    [
        # 夹着陈述句：已经在答题
        "We used Kafka with three partitions for the order events. Can you repeat the question?",
        "Do you mean scaling? We sharded the database by user id and added read replicas. "
        "Is that what you mean?",
        # 最后一句不是请求：在反问细节后自己接着答
        "Sorry, I don't understand. Do you mean the tracking service? "
        "The tracking service handles millions of events every day?",
        # 太长：不再当请求
        "Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? "
        "Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? "
        "Sorry? Sorry? Sorry? Sorry? Sorry? Sorry? Could you explain?",
    ],
)
def test_long_turns_that_are_not_requests(text: str) -> None:
    assert not is_repeat_request(text)
    assert not is_clarify_request(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "I don't know.",
        "我不懂",
        "这个我不会",
        "what we did was add a cache",
        "Which one do you prefer, Redis or Kafka? I chose Kafka.",
        "Sorry, I am not sure what the root cause was, but we rolled back the release "
        "and then added an alert on the queue depth so it would not happen again.",
    ],
)
def test_not_clarify_requests(text: str) -> None:
    assert not is_clarify_request(text)


# ---- 应答词（PR-31，词表 config/turn_keywords.yaml 的 backchannel）----


@pytest.mark.parametrize(
    "text",
    ["嗯", "嗯嗯，对对。", "好的", "啊哈。", "Uh-huh.", "yeah, right", "OK", "Mm-hmm, got it."],
)
def test_backchannels(text: str) -> None:
    assert is_backchannel(text)


@pytest.mark.parametrize(
    "text", ["", "对，我们用了 Redis", "yes I built it", "是吗？", "好的，我想补充一点"]
)
def test_not_backchannels(text: str) -> None:
    assert not is_backchannel(text)


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ("嗯ん うん。", ""),
        ("啊？", ""),
        ("啊哈.", ""),  # “Uh-huh.” 的识别结果（C56）
        ("嗯嗯，OK", "OK"),
        ("我们用哈希分片", "我们用哈希分片"),  # 词里的“哈”不动
        ("嗯，hi，I'm Wang. I have four years。", "hi, I'm Wang. I have four years."),
        ("嗯 Actually that is a silent error", "Actually that is a silent error"),
        ("That is a.  诶，30 people team", "That is a. 30 people team"),
        ("我们用了 Redis", "我们用了 Redis"),  # 真内容的中文保留
        ("In our B to B system, I use RabbitMQ", "In our B to B system, I use RabbitMQ"),
    ],
)
def test_clean_english_transcript(raw: str, cleaned: str) -> None:
    assert clean_english_transcript(raw) == cleaned


@pytest.mark.parametrize(
    ("text", "units"),
    [
        ("Yes.", 1),
        ("I'm ready, let's start.", 4),
        ("我准备好了", 5),
        ("我用 Redis 做了缓存", 7),  # 中英混说：汉字按字、英文按词
        ("", 0),
    ],
)
def test_answer_units(text: str, units: int) -> None:
    assert answer_units(text) == units


@pytest.mark.parametrize(
    "text",
    [
        "I worked on the order service and",
        "We chose Kafka because,",
        "It was, um",
        "I used it for logging and then",
        "我先做了压测，然后",
        "因为。",
    ],
)
def test_dangling_endings(text: str) -> None:
    assert ends_dangling(text)


@pytest.mark.parametrize(
    "text",
    [
        "I played in a band",  # 整词比较，band 不算 and
        "We shipped it on time.",
        "然后我们上线了。",
        "",
    ],
)
def test_complete_endings(text: str) -> None:
    assert not ends_dangling(text)
