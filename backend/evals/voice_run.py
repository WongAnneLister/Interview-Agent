"""语音层评测入口（PR-38）：make eval-voice。

模拟候选人以普通参与者身份进真实的语音房间，走完一整场面试（LiveKit + worker + 识别 + 合成），
中间按 voice_metrics.SCHEDULE 做四种脚本行为，结束后读 turn_metrics 汇总，结果写到
evals/results/voice_<时间>.md / .json。

运行前需要：make tunnel（数据库、对象存储）、make livekit、make worker。不需要 API 和前端。
语音只能按真实时间跑。为了省钱（第一次评测两场 2.38 元，候选人这一侧的百炼合成占 57%）：
候选人默认用 macOS 的 say 发声（免费），回答截到 MAX_ANSWER_CHARS，第 MAX_ANSWERS 次回答后
像点“结束面试”一样提前结束，默认只跑“英语非母语”一场。一场约 8–10 分钟。

用法：python -m evals.voice_run [--fixtures en_backend] [--personas average,non_native]
                                [--voice Cherry]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from typing import Protocol

import numpy as np
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from evals.candidate import SimulatedCandidate
from evals.data import EVALS_DIR, Fixture, Persona, load_fixtures, load_personas
from evals.data import select as pick
from evals.prep_cache import PrepCache
from evals.session import EVAL_DURATION_MIN, EvalContext, _plan  # pyright: ignore[reportPrivateUsage]
from evals.voice_candidate import (
    FRAME_BYTES,
    StateChange,
    VoiceCandidate,
    mac_say,
    mac_say_available,
    provider_tts,
)
from evals.voice_metrics import (
    BACKCHANNEL_GRACE_S,
    BARGE_STOP_S,
    PAUSE_S,
    THINK_S,
    Behavior,
    VoiceSessionResult,
    behavior_for,
    check_backchannel,
    check_barge_in,
    check_quiet,
    render_markdown,
)
from interview.config import Settings, load_settings
from interview.db.models import Report, ReportStatus, TurnMetric, UsageEvent, UsageRole
from interview.db.scope import bind_user
from interview.db.seed import ensure_default_user
from interview.db.session import create_engine, make_sessionmaker
from interview.domain.interview_setup import InterviewSettings, persist_interview
from interview.logging import configure_logging
from interview.providers.registry import ProviderRegistry
from interview.voice.session import candidate_token

EVAL_EMAIL = "eval@localhost"
RESULTS_DIR = EVALS_DIR / "results"
DEFAULT_FIXTURES = ["en_backend"]
DEFAULT_PERSONAS = ["non_native"]
CANDIDATE_VOICE = "Cherry"  # --speech tts 时用的百炼音色，和面试官（Ryan）不同
MAX_ANSWERS = 8  # 四种脚本行为在第 3–6 次，之后再答两次就结束
MAX_ANSWER_CHARS = 320  # 模拟候选人常一说四五十秒，比真人长，也最费合成和识别
JOIN_TIMEOUT_S = 90.0  # worker 进房间、开场白说完
REPLY_TIMEOUT_S = 120.0  # 候选人说完到面试官把话轮交回
REPORT_TIMEOUT_S = 180.0
THINK_PHRASE = {"en": "Let me think.", "zh": "我想一下。"}
BACKCHANNEL = {"en": "Uh-huh.", "zh": "嗯嗯。"}
BARGE_IN = {
    "en": "Sorry, can I add one more thing about that?",
    "zh": "不好意思，我能补充一点吗？",
}
HANDED_BACK = {"listening", "waiting"}
SETTLE_S = 1.0  # 回到 listening 后稳定这么久才算面试官说完

log = structlog.get_logger(__name__)


def cap_answer(text: str, limit: int = MAX_ANSWER_CHARS) -> str:
    """截到 limit 字符以内，尽量断在句末。"""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(mark) for mark in ".!?。！？")
    return head[: cut + 1] if cut >= limit // 2 else head.rsplit(" ", 1)[0]


def quiet_split(pcm: bytes, frame_bytes: int = FRAME_BYTES) -> int:
    """整段语音中间 40%–60% 里能量最低的那一帧（多半是词间空隙）的字节位置，停顿插在这里。

    分开合成前后两半不行：前半句会被念成句末的降调，轮次模型据此判断说完了，测不到“半句里犹豫”。
    """
    frames = len(pcm) // frame_bytes
    if frames < 3:
        return (frames // 2) * frame_bytes
    samples = np.frombuffer(pcm[: frames * frame_bytes], dtype="<i2").astype(np.float32)
    energy = np.sqrt(np.mean(samples.reshape(frames, -1) ** 2, axis=1))
    low, high = int(frames * 0.4), max(int(frames * 0.6), int(frames * 0.4) + 1)
    return (low + int(np.argmin(energy[low:high]))) * frame_bytes


def recent_states(states: list[StateChange], count: int = 6) -> str:
    """最后几次状态变化，时间相对最后一次：卡住时看是停在“在想”还是“在说”。"""
    if not states:
        return "无"
    last = states[-1].at
    return " → ".join(f"{c.value}({c.at - last:+.1f}s)" for c in states[-count:])


async def wait_interviewer_turn(candidate: VoiceCandidate, timeout_s: float) -> bool:
    """等面试官说完一段并把话轮交回：先进入 speaking，再回到 listening / waiting 并稳定 SETTLE_S。

    开场的 AI 声明和开场白之间、过渡语和正文之间，状态会短暂回到 listening，不能当成说完了。
    """
    if not await candidate.wait_state(lambda s: s == "speaking", timeout_s):
        return False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if not await candidate.wait_state(lambda s: s in HANDED_BACK, remaining):
            return False
        await asyncio.sleep(SETTLE_S)
        if candidate.state in HANDED_BACK or candidate.ended.is_set():
            return True
    return False


MISSED = -1.0  # 面试官已经说完，没机会插话：顺延到下一次
MAX_SEGMENTS = 3  # 过渡语、正文……一次回复最多看几段
BODY_WAIT_S = 8.0  # 过渡语说完到正文开口最多等多久（中间是前台模型和合成）


class InterviewerState(Protocol):
    state: str | None
    states: list[StateChange]

    async def wait_state(self, accept: Callable[[str | None], bool], timeout_s: float) -> bool: ...


async def wait_sustained_speech(
    candidate: InterviewerState, delay_s: float, first_timeout_s: float
) -> bool:
    """等到面试官的某一段话已经连续说了 delay_s 秒。

    回复常以不到 1 秒的过渡语（“I see.”）开头，之后才是正文（C56 复测两次插话都落空）：
    这一段没说满就等下一段，最多看 MAX_SEGMENTS 段、段间最多等 BODY_WAIT_S。
    """
    timeout_s = first_timeout_s
    for _ in range(MAX_SEGMENTS):
        if not await candidate.wait_state(lambda s: s == "speaking", timeout_s):
            return False
        segment = len(candidate.states)
        await asyncio.sleep(delay_s)
        if candidate.state == "speaking" and len(candidate.states) == segment:
            return True
        timeout_s = BODY_WAIT_S
    return False


async def interrupt_while_speaking(
    candidate: VoiceCandidate, phrase: str, delay_s: float
) -> float | None:
    """面试官一段话说了 delay_s 秒时说 phrase；返回面试官多久后停下。

    面试官没停返回 None；整段回复都没机会插话返回 MISSED。

    插话的声音先合成好：等说满再合成要 0.5–1.5 秒，短回复（“Right. What about failed
    messages?”约 2 秒）这时已经说完，插话落在说完之后被记成“没停下”（C56）。
    """
    pcm = await candidate.synthesize(phrase)
    if not await wait_sustained_speech(candidate, delay_s, REPLY_TIMEOUT_S):
        return MISSED
    started = time.monotonic()  # 确认还在说之后不再 await，马上发出
    candidate.enqueue(pcm)
    await candidate.drained()
    await asyncio.sleep(BACKCHANNEL_GRACE_S + 0.5)
    return candidate.first_change_after(started, HANDED_BACK | {"thinking"})


async def drive(
    candidate: VoiceCandidate, sim: SimulatedCandidate, result: VoiceSessionResult, language: str
) -> None:
    deadline = time.monotonic() + EVAL_DURATION_MIN * 60 + 300
    if not await wait_interviewer_turn(candidate, JOIN_TIMEOUT_S):
        result.error = "面试官没有进房间或没有开口（worker 在运行吗？）"
        return
    carried: list[Behavior] = []
    while not candidate.ended.is_set() and time.monotonic() < deadline:
        said = candidate.take_interviewer_text()
        result.answers += 1
        behavior = behavior_for(result.answers)
        if behavior == "normal" and carried:
            behavior = carried.pop(0)  # 上次没机会插话的，这次再试
        if behavior == "think":
            await candidate.say(THINK_PHRASE[language])
            quiet_from = time.monotonic()
            candidate.enqueue_silence(THINK_S)
            await candidate.drained()
            spoke = candidate.first_change_after(quiet_from, {"speaking"})
            result.checks.append(check_quiet("think", spoke, THINK_S))
        answer = cap_answer(await sim.answer(said or "(the interviewer said nothing)"))
        sim.history[-1] = ("candidate", answer)
        if behavior == "pause":
            pcm = await candidate.synthesize(answer)
            cut = quiet_split(pcm)
            candidate.enqueue(pcm[:cut])
            await candidate.drained()
            paused_at = time.monotonic()
            candidate.enqueue_silence(PAUSE_S)
            await candidate.drained()
            spoke = candidate.first_change_after(paused_at, {"thinking", "speaking"})
            result.checks.append(check_quiet("pause", spoke, PAUSE_S))
            candidate.enqueue(pcm[cut:])
            await candidate.drained()
        else:
            await candidate.say(answer)
        missed = False
        if behavior in ("backchannel", "barge_in"):
            # 开口一会儿再插：过渡语（“Mm-hmm.”）很短，太早会插在过渡语和正文之间
            phrase = BACKCHANNEL[language] if behavior == "backchannel" else BARGE_IN[language]
            stopped = await interrupt_while_speaking(
                candidate, phrase, 1.5 if behavior == "backchannel" else 1.0
            )
            if stopped == MISSED:
                missed = True
                carried.append(behavior)
            elif behavior == "backchannel":
                result.checks.append(check_backchannel(stopped))
            else:
                result.checks.append(check_barge_in(stopped))
                if stopped is not None and stopped <= BARGE_STOP_S:
                    sim.history.append(("candidate", phrase))
        if missed and candidate.state in HANDED_BACK:
            await asyncio.sleep(SETTLE_S)  # 面试官已经说完、轮到候选人：不再等它开口
        elif not await wait_interviewer_turn(candidate, REPLY_TIMEOUT_S):
            if not candidate.ended.is_set():
                result.error = (
                    f"第 {result.answers} 次回答后面试官 {REPLY_TIMEOUT_S:.0f} 秒没有交回话轮"
                    f"（最近的状态：{recent_states(candidate.states)}）"
                )
            return
        if result.answers >= MAX_ANSWERS:
            await candidate.end_interview()  # 面试官收尾后发 ended
            await candidate.wait_state(lambda _s: False, REPLY_TIMEOUT_S)
            return


async def collect(
    maker: async_sessionmaker[AsyncSession],
    user_id: uuid.UUID,
    interview_id: uuid.UUID,
    result: VoiceSessionResult,
) -> None:
    """等报告生成，读这场的每轮指标。"""
    deadline = time.monotonic() + REPORT_TIMEOUT_S
    while time.monotonic() < deadline:
        async with maker() as session:
            bind_user(session.sync_session, user_id)
            status = await session.scalar(
                select(Report.status).where(
                    Report.interview_id == interview_id, Report.user_id == user_id
                )
            )
        if status in (ReportStatus.READY, ReportStatus.FAILED):
            result.report_ready = status is ReportStatus.READY
            break
        await asyncio.sleep(3)
    async with maker() as session:
        bind_user(session.sync_session, user_id)
        rows = (
            await session.execute(
                select(TurnMetric.e2e_ms, TurnMetric.overlap, TurnMetric.barge_in).where(
                    TurnMetric.interview_id == interview_id, TurnMetric.user_id == user_id
                )
            )
        ).all()
    result.e2e_ms = [e2e for e2e, _, _ in rows if e2e is not None]
    result.overlaps = sum(1 for _, overlap, _ in rows if overlap)
    result.barge_ins = sum(1 for _, _, barge in rows if barge)


async def run_session(
    ec: EvalContext,
    settings: Settings,
    fixture: Fixture,
    persona: Persona,
    voice: str,
    speech: str,
) -> VoiceSessionResult:
    interview_id = uuid.uuid4()
    result = VoiceSessionResult(fixture.id, persona.id, str(interview_id))
    started = time.monotonic()
    candidate: VoiceCandidate | None = None
    try:
        resume_id, resume = await ec.resume(fixture)
        setup = InterviewSettings(
            resume_id=resume_id,
            jd_text=fixture.jd,
            type=fixture.type,
            style=persona.style or fixture.style,
            language=fixture.language,
            duration_min=EVAL_DURATION_MIN,
        )
        plan = await _plan(ec, fixture, resume, setup, interview_id)
        await persist_interview(
            ec.sessionmaker,
            user_id=ec.user_id,
            interview_id=interview_id,
            settings=setup,
            plan=plan.plan,
            job_title=plan.job_title,
        )
        issued = candidate_token(
            settings.livekit,
            user_id=ec.user_id,
            interview_id=interview_id,
            language=fixture.language,
        )
        ctx = ec.ctx(UsageRole.EVAL_HARNESS, interview_id)
        language = fixture.language.value
        candidate = VoiceCandidate(
            mac_say(language)
            if speech == "say"
            else provider_tts(ec.providers.tts(ctx), voice=voice, language=language)
        )
        sim = SimulatedCandidate(
            llm=ec.providers.live_eval_llm(ctx),
            persona=persona,
            resume=fixture.resume,
            language=fixture.language,
            rng=random.Random(f"voice:{fixture.id}:{persona.id}"),
        )
        await candidate.join(issued.url, issued.token)
        await drive(candidate, sim, result, fixture.language.value)
        result.ended = candidate.ended.is_set()
    except Exception as exc:  # 一场出错只记在这一场
        result.error = f"{type(exc).__name__}: {exc}"
        log.warning("voice_eval_session_failed", error=type(exc).__name__, exc_info=True)
    finally:
        if candidate is not None:
            await candidate.leave()
    result.duration_s = time.monotonic() - started
    await collect(ec.sessionmaker, ec.user_id, interview_id, result)
    return result


async def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="语音层自动评测（make eval-voice）")
    parser.add_argument("--fixtures", default=",".join(DEFAULT_FIXTURES))
    parser.add_argument("--personas", default=",".join(DEFAULT_PERSONAS))
    parser.add_argument(
        "--speech",
        choices=["say", "tts"],
        default="say" if mac_say_available() else "tts",
        help="候选人怎么发声：say = macOS 自带（免费，默认）；tts = 百炼合成（按字符计费）",
    )
    parser.add_argument("--voice", default=CANDIDATE_VOICE, help="--speech tts 时的百炼音色")
    args = parser.parse_args(argv)
    personas_all, fixtures_all = load_personas(), load_fixtures()
    personas = [personas_all[i] for i in pick(dict(personas_all), args.personas.split(","), "人设")]
    fixtures = [fixtures_all[i] for i in pick(dict(fixtures_all), args.fixtures.split(","), "材料")]
    settings = load_settings()
    configure_logging(level=settings.app.log_level, fmt=settings.app.log_format)
    engine = create_engine(settings.db.url.get_secret_value(), db=settings.db)
    sm = make_sessionmaker(engine)
    providers = ProviderRegistry(settings.providers, sessionmaker=sm)
    run_id = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    results: list[VoiceSessionResult] = []
    try:
        try:
            user_id = await ensure_default_user(engine, EVAL_EMAIL)
        except OSError as exc:
            print(f"连不上数据库（{type(exc).__name__}）：先运行 make tunnel。")
            return 1
        async with sm() as session:
            since = await session.scalar(select(func.now()))
        ec = EvalContext(sm, providers, user_id, settings.report, prep=PrepCache())
        for fixture in fixtures:
            for persona in personas:
                if not persona.fits(fixture):
                    continue
                print(f"开始 {fixture.id}/{persona.id}（约 10 分钟）", flush=True)
                result = await run_session(ec, settings, fixture, persona, args.voice, args.speech)
                results.append(result)
                print(
                    f"完成 {fixture.id}/{persona.id}：{'完成' if result.completed else '未完成'}"
                    f"{'，' + result.error if result.error else ''}",
                    flush=True,
                )
        async with sm() as session:
            bind_user(session.sync_session, user_id)
            cost = await session.scalar(
                select(func.sum(UsageEvent.est_cost_cny)).where(
                    UsageEvent.user_id == user_id, UsageEvent.created_at >= since
                )
            )
    finally:
        await providers.aclose()
        await engine.dispose()
    cost_text = f"¥{float(cost or 0):.4f}"
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    md_path = RESULTS_DIR / f"voice_{run_id}.md"
    md_path.write_text(render_markdown(run_id, results, cost_text), encoding="utf-8")
    payload = [asdict(r) for r in results]
    (RESULTS_DIR / f"voice_{run_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"\n结果：{md_path}\n估算费用：{cost_text}")
    return 0 if results and all(r.completed for r in results) else 1


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
