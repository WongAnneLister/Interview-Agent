"""给语音识别的上下文：简历名字在前、计划名词其次，面试官的话在后，总长不超过 400 字符。"""

from __future__ import annotations

from test_orchestrator import make_plan

from interview.db.models import Language
from interview.domain.asr_context import MAX_CHARS, build_asr_context, resume_terms
from interview.domain.resume import ResumeParsed
from interview.providers.bailian_asr import context_input

RESUME = ResumeParsed.model_validate(
    {
        "name": "Chen Yu",
        "work": [
            {
                "company": "GigaCloud Technology",
                "title": "Backend Engineer",
                "highlights": ["Integrated OTTO and Walmart via RabbitMQ; fixed bugs in LiteLLM"],
            }
        ],
        "skills": ["Python", "PostgreSQL"],
    }
)


def test_resume_terms_pick_names_and_name_like_words() -> None:
    terms = resume_terms(RESUME)
    assert terms[:2] == ["Chen Yu", "GigaCloud Technology"]
    assert {"OTTO", "RabbitMQ", "LiteLLM", "Python"} <= set(terms)
    assert "Walmart" not in terms  # 普通首字母大写的词不算（不然句首词都会被塞进去）


def test_context_puts_resume_names_first_and_interviewer_last() -> None:
    plan = make_plan()
    text = build_asr_context(plan, "Which broker did you use?", Language.EN, resume_terms(RESUME))
    assert text is not None
    assert text.startswith("Names and terms: Chen Yu, GigaCloud Technology")
    assert text.endswith("Interviewer: Which broker did you use?")
    long = build_asr_context(plan, "x" * 1000, Language.EN, resume_terms(RESUME))
    assert long is not None and len(long) <= MAX_CHARS
    chinese = build_asr_context(plan, "说说消息队列？", Language.ZH, ["支付宝"])
    assert chinese is not None
    assert chinese.startswith("专有名词：支付宝") and chinese.endswith("面试官：说说消息队列？")


def test_bailian_context_input_format() -> None:
    assert context_input(None) == {}
    assert context_input("  ") == {}
    assert context_input("Names: GigaCloud") == {
        "context": [
            {"role": "user", "content": [{"type": "input_text", "text": "Names: GigaCloud"}]}
        ]
    }
    assert len(context_input("x" * 500)["context"][0]["content"][0]["text"]) == 400
