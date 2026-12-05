"""给语音识别的上下文（C55）：专有名词的准确写法 + 面试官刚说的话。

Fun-ASR 实时识别把它当背景，认对公司名、项目名、技术名词（首场真人英文面试里 GigaCloud 被识别成
GigaCore / Giga Crow，LiteLLM 成了 Light LLM，OTTO 成了 auto）。一轮最多 400 字符、超出从末尾截掉，
所以名词放前面、面试官的话放后面；名词里简历的放最前（只在简历里出现的名字，计划里没有）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from interview.db.models import Language
from interview.domain.plan import InterviewPlan
from interview.domain.resume import ResumeParsed

MAX_CHARS = 400
MAX_TERMS_CHARS = 240
# 句子里“像专有名词”的词：大小写混写（LiteLLM、RabbitMQ、GigaCloud）
# 或两个以上大写字母（OTTO、SKU、B2B）
_NAMEY = re.compile(r"\b(?:[A-Za-z][a-z0-9]*[A-Z][A-Za-z0-9]*|[A-Z][A-Z0-9]{1,})\b")


def _unique(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        name = item.strip()
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            result.append(name)
    return result


def resume_terms(resume: ResumeParsed) -> list[str]:
    """简历里的名字：姓名、公司、项目名、经历描述里像专有名词的词、技能、技术栈。"""
    sentences = [
        *(h for w in resume.work for h in w.highlights),
        *(h for p in resume.projects for h in p.highlights),
    ]
    return _unique(
        [
            resume.name,
            *(w.company for w in resume.work),
            *(p.name for p in resume.projects),
            *(word for s in sentences for word in _NAMEY.findall(s)),
            *resume.skills,
            *(t for p in resume.projects for t in p.tech_stack),
        ]
    )


def build_asr_context(
    plan: InterviewPlan,
    last_interviewer: str,
    language: Language,
    resume: Iterable[str] = (),
) -> str | None:
    """简历里的名字在前，计划里深挖题的项目名其次，JD 的技术名词最后，再接面试官刚说的话。"""
    terms: list[str] = []
    length = 0
    for term in _unique([*resume, *(q.project for q in plan.questions), *plan.tech_terms]):
        if length + len(term) + 2 > MAX_TERMS_CHARS:
            break
        terms.append(term)
        length += len(term) + 2
    english = language == Language.EN
    parts: list[str] = []
    if terms:
        joined = ", ".join(terms) if english else "、".join(terms)
        parts.append(f"Names and terms: {joined}." if english else f"专有名词：{joined}。")
    if said := last_interviewer.strip():
        parts.append(f"Interviewer: {said}" if english else f"面试官：{said}")
    text = " ".join(parts)[:MAX_CHARS]
    return text or None
