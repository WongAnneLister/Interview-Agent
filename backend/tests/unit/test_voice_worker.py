"""语音 worker：派发 metadata、AgentServer 配置、面试 agent 和会话收尾。"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from livekit import rtc
from livekit.agents import llm, metrics
from livekit.agents.inference import TurnDetector
from pydantic import ValidationError
from sqlalchemy.orm import Session
from structlog.testing import capture_logs
from test_api import make_settings

from interview.config import TurnSettings
from interview.db.models import Language, TurnMetric, UsageRole
from interview.domain.state_machine import Directive, InterviewState, Phase
from interview.domain.turn_intents import default_keywords
from interview.voice.driver import SessionClock
from interview.voice.events import VoiceStateEvent
from interview.voice.session import DispatchMetadata
from interview.voice.turn_metrics import TurnRecorder, TurnSample
from interview.voice.turn_policy import Endpointing
from interview.voice.worker import (
    PROMETHEUS_MULTIPROC_DIR,
    EventChannel,
    InterviewAgent,
    TurnMetricWriter,
    TurnTaker,
    _JobState,  # pyright: ignore[reportPrivateUsage]
    build_server,
    command_handler,
    entrypoint,
    on_session_end,
    prewarm,
    turn_handling,
)

INTERVIEW = uuid.UUID("00000000-0000-4000-8000-000000000028")
USER = uuid.UUID("00000000-0000-4000-8000-000000000001")


def test_dispatch_metadata_round_trip() -> None:
    meta = DispatchMetadata(interview_id=INTERVIEW, user_id=USER, language=Language.EN)
    assert DispatchMetadata.parse(meta.model_dump_json()) == meta


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        f'{{"interview_id": "{INTERVIEW}"}}',  # PR-26 的旧格式：缺 user_id、language
        f'{{"interview_id": "{INTERVIEW}", "user_id": "{USER}", "language": "fr"}}',
    ],
)
def test_invalid_dispatch_metadata_is_rejected(raw: str) -> None:
    with pytest.raises(ValidationError):
        DispatchMetadata.parse(raw)


def test_server_is_configured_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIVEKIT_AGENT_NAME_OVERRIDE", raising=False)
    settings = make_settings()
    settings.livekit.agent_name = "interview-test"
    settings.livekit.worker_idle_processes = 2
    settings.livekit.drain_timeout_s = 1800
    settings.livekit.load_threshold = 1.0
    settings.report.total_timeout_s = 90
    server: Any = build_server(settings)
    assert server._agent_name == "interview-test"
    assert server._entrypoint_fnc is entrypoint
    assert server._setup_fnc is prewarm
    assert server._session_end_fnc is on_session_end
    assert server._session_end_timeout == 180  # max(报告 90 秒, 录音保存 120 秒) + 60 秒余量
    assert (server._num_idle_processes, server._drain_timeout) == (2, 1800)
    assert server._load_threshold == 1.0
    assert (server._ws_url, server._api_key, server._api_secret) == ("ws://x", "k", "s")
    assert (server._host, server._prometheus_port) == ("127.0.0.1", None)  # 可观测性关闭时不暴露


def test_worker_exports_prometheus_across_job_processes() -> None:
    settings = make_settings(observability=True)
    server: Any = build_server(settings)
    assert server._prometheus_port == settings.metrics.worker_metrics_port
    assert server._prometheus_multiproc_dir == str(PROMETHEUS_MULTIPROC_DIR)


class FakeWall:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def message(text: str) -> llm.ChatMessage:
    return llm.ChatMessage(role="user", content=[text])


def make_agent(language: Language = Language.ZH) -> tuple[InterviewAgent, MagicMock, FakeWall]:
    wall = FakeWall()
    driver = MagicMock()
    agent = InterviewAgent(
        SessionClock(0, wall=wall),
        make_driver=lambda _speaker, _on_state: driver,
        on_ended=AsyncMock(),
        turn=TurnSettings.model_validate({}),
        keywords=default_keywords(),
        language=language,
    )
    agent._driver = driver  # pyright: ignore[reportPrivateUsage]  # on_enter 需要真实会话，这里直接装上
    return agent, driver, wall


def speaking(at: float) -> Any:
    return MagicMock(new_state="speaking", created_at=at)


async def test_final_transcript_goes_to_driver_with_speech_start() -> None:
    agent, driver, wall = make_agent()
    agent._on_user_state(speaking(101.5))  # pyright: ignore[reportPrivateUsage]
    agent._on_user_state(speaking(102.0))  # pyright: ignore[reportPrivateUsage]  # 同一轮只记第一次开口
    wall.now = 104.25
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message(" 我做过支付系统。 "))
    driver.user_turn.assert_called_once_with("我做过支付系统。", 1500, 4250)
    # 下一轮没有开口事件时，开始时刻按结束时刻算
    wall.now = 110.0
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("还有缓存。"))
    driver.user_turn.assert_called_with("还有缓存。", 10_000, 10_000)


async def test_english_turns_drop_chinese_fillers_and_kana() -> None:
    # 首场真人英文面试：“嗯ん うん。”被当成一轮回答交给评估（C55）
    agent, driver, _ = make_agent(Language.EN)
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("嗯ん うん。"))
    driver.user_turn.assert_not_called()
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("嗯，I use RabbitMQ。"))
    assert driver.user_turn.call_args.args[0] == "I use RabbitMQ."
    # 中文面试不清理
    agent, driver, _ = make_agent()
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("嗯，用了 Redis。"))
    assert driver.user_turn.call_args.args[0] == "嗯，用了 Redis。"


async def test_empty_transcript_is_ignored() -> None:
    agent, driver, _ = make_agent()
    agent._on_user_state(speaking(101.0))  # pyright: ignore[reportPrivateUsage]
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("  "))
    driver.user_turn.assert_not_called()


async def test_session_end_stops_driver_saves_recording_and_waits_for_report() -> None:
    agent = MagicMock(spec=InterviewAgent)
    agent.stop = AsyncMock()
    reports = MagicMock()
    reports.aclose = AsyncMock()
    recording = MagicMock()
    recording.save = AsyncMock()
    ctx = MagicMock()
    ctx.proc.userdata = {"job": _JobState(agent=agent, reports=reports, recording=recording)}
    await on_session_end(ctx)
    agent.stop.assert_awaited_once()
    recording.save.assert_awaited_once()
    reports.aclose.assert_awaited_once()
    assert "job" not in ctx.proc.userdata
    await on_session_end(ctx)  # 没有任务（如 metadata 不合法时）什么都不做


def test_reply_latency_is_logged_from_when_the_candidate_stopped() -> None:
    agent, _, _ = make_agent()
    stopped = MagicMock(old_state="speaking", new_state="listening", created_at=200.0)
    agent._on_user_state(stopped)  # pyright: ignore[reportPrivateUsage]
    with capture_logs() as logs:
        agent._on_agent_state(MagicMock(new_state="speaking", created_at=200.85))  # pyright: ignore[reportPrivateUsage]
        agent._on_agent_state(MagicMock(new_state="speaking", created_at=203.0))  # pyright: ignore[reportPrivateUsage]
    replies = [e for e in logs if e["event"] == "voice_reply_started"]
    assert [e["since_user_stopped_ms"] for e in replies] == [850]  # 同一轮只记第一次开口


def test_turn_handling_starts_open_with_local_turn_detector() -> None:
    settings = make_settings()
    # 默认不在 0.5 秒的停顿处抢话；没说完时最多等 4 秒
    options = turn_handling(settings)
    assert options.get("endpointing") == {"min_delay": 1.2, "max_delay": 3.0}
    detector = options.get("turn_detection")
    # 本机推理的 v1-mini：不把候选人音频发去 LiveKit Cloud
    assert isinstance(detector, TurnDetector) and detector.model == "turn-detector-v1-mini"
    settings.turn.detector_enabled = False
    assert "turn_detection" not in turn_handling(settings)


def test_english_interviews_wait_longer_before_ending_an_open_answer() -> None:
    # 英语非母语的候选人边想边说，中文的 1.2 秒在英文面试里会频繁插嘴（C55）
    settings = make_settings()
    assert turn_handling(settings, "en").get("endpointing") == {"min_delay": 2.0, "max_delay": 3.0}
    assert turn_handling(settings, "zh").get("endpointing") == {"min_delay": 1.2, "max_delay": 3.0}
    english = settings.turn.for_language("en")
    taker = TurnTaker(english, lambda _e: None)
    assert taker._current == Endpointing(2.0, 3.0)  # pyright: ignore[reportPrivateUsage]
    assert english.short_min_delay_s == settings.turn.short_min_delay_s  # 短问题不变


def test_turn_handling_enables_interruptions_with_thresholds() -> None:
    # PR-31：至少说 0.6 秒、识别出 2 个词（中文按字）才打断；没成句的插话之后接着说
    settings = make_settings()
    interruption = turn_handling(settings).get("interruption")
    assert interruption == {
        "enabled": True,
        "min_duration": 0.6,
        "min_words": 2,
        "resume_false_interruption": True,
        "mode": "vad",  # 不让 dev 模式自动启用 LiveKit Cloud 的打断检测
    }
    settings.turn.interruption_enabled = False
    assert turn_handling(settings).get("interruption", {}).get("enabled") is False


async def test_backchannel_while_interviewer_speaks_is_not_a_turn() -> None:
    agent, driver, _ = make_agent()
    agent._on_agent_state(MagicMock(new_state="speaking", created_at=100.0))  # pyright: ignore[reportPrivateUsage]
    agent._on_user_state(speaking(101.0))  # pyright: ignore[reportPrivateUsage]
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("嗯嗯，对。"))
    driver.user_turn.assert_not_called()
    driver.backchannel_ignored.assert_called_once()  # 面试官被它打断过的话由 driver 重说
    # 面试官没在说话时，同样的话照常交给编排器（可能是在回答“准备好了吗”）
    agent._on_agent_state(MagicMock(new_state="listening", created_at=102.0))  # pyright: ignore[reportPrivateUsage]
    agent._on_user_state(speaking(103.0))  # pyright: ignore[reportPrivateUsage]
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("嗯嗯，对。"))
    driver.user_turn.assert_called_once()


def turn_state(kind: str, phase: Phase) -> InterviewState:
    directive = Directive.model_validate({"kind": kind, "phase": phase})
    return InterviewState.model_construct(phase=phase, last_directive=directive)


def test_turn_taker_switches_endpointing_only_on_change() -> None:
    applied: list[Endpointing] = []
    taker = TurnTaker(TurnSettings.model_validate({}), applied.append)
    with capture_logs() as logs:
        taker.update(turn_state("ask", Phase.TECHNICAL))  # 会话本来就是开放回答的参数
        taker.update(turn_state("check_in", Phase.TECHNICAL))
        taker.update(turn_state("pause", Phase.TECHNICAL))  # 还是短问题，不重复下发
        taker.update(turn_state("follow_up", Phase.TECHNICAL))
    assert applied == [Endpointing(0.6, 2.0), Endpointing(1.2, 3.0)]
    entries = [e for e in logs if e["event"] == "turn_policy_applied"]
    assert [(e["kind"], e["directive"]) for e in entries] == [
        ("short", "check_in"),
        ("open", "follow_up"),
    ]


def test_turn_taker_adjusts_while_the_candidate_speaks_and_resets_after() -> None:
    applied: list[Endpointing] = []
    taker = TurnTaker(TurnSettings.model_validate({}).for_language("en"), applied.append)
    taker.update(turn_state("opening", Phase.OPENING))  # “Are you ready?”
    with capture_logs() as logs:
        taker.heard("Yes")
        taker.heard("Yes, I'm ready. I'm Chen Yu")  # 直接开始自我介绍
        taker.heard("Yes, I'm ready. I'm Chen Yu, a backend")  # 已经是开放回答的参数
        taker.reset()
    assert applied == [Endpointing(0.6, 2.0), Endpointing(2.0, 3.0), Endpointing(0.6, 2.0)]
    entries = [e for e in logs if e["event"] == "turn_policy_adjusted"]
    assert [(e["min_delay"], e["max_delay"]) for e in entries] == [(2.0, 3.0)]
    assert all("transcript" not in e for e in logs)  # 不记原话


async def test_agent_adjusts_turn_policy_from_finals_and_interims() -> None:
    agent, driver, _ = make_agent(Language.EN)
    heard: list[str] = []
    turns = MagicMock(heard=heard.append)
    agent._turns = turns  # pyright: ignore[reportPrivateUsage]
    for text, final in [
        ("I built the", False),
        ("I built the sync service.", True),
        ("And", False),
    ]:
        agent._on_transcript(MagicMock(transcript=text, is_final=final))  # pyright: ignore[reportPrivateUsage]
    assert heard == ["I built the", "I built the sync service.", "I built the sync service. And"]
    agent._on_user_state(speaking(1.0))  # pyright: ignore[reportPrivateUsage]
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("I built it."))
    turns.reset.assert_called_once()
    agent._on_transcript(MagicMock(transcript="Next", is_final=False))  # pyright: ignore[reportPrivateUsage]
    assert heard[-1] == "Next"  # 新的一轮从头算
    driver.user_turn.assert_called_once()


def test_transitions_are_prepared_once_the_candidate_first_speaks() -> None:
    # 开场白说完、候选人开口时合成连接才空出来（C8）
    agent, _, _ = make_agent()
    transitions = MagicMock()
    agent._transitions = transitions  # pyright: ignore[reportPrivateUsage]
    agent._on_agent_state(MagicMock(new_state="speaking", created_at=1.0))  # pyright: ignore[reportPrivateUsage]
    transitions.start.assert_not_called()
    agent._on_user_state(speaking(5.0))  # pyright: ignore[reportPrivateUsage]
    transitions.start.assert_called_once()


def test_done_phrase_commits_the_turn_once() -> None:
    agent, _, _ = make_agent()
    session = MagicMock()
    agent._session = session  # pyright: ignore[reportPrivateUsage]
    transcript = MagicMock(transcript="我做过支付系统。", is_final=False)
    agent._on_transcript(transcript)  # pyright: ignore[reportPrivateUsage]
    session.commit_user_turn.assert_not_called()
    for text in ("……吞吐提升了三倍。就这些。", "就这些。"):
        agent._on_transcript(MagicMock(transcript=text, is_final=False))  # pyright: ignore[reportPrivateUsage]
    session.commit_user_turn.assert_called_once()  # 同一轮只提前结束一次


def rpc(payload: str, caller: str = "candidate-1") -> rtc.RpcInvocationData:
    return rtc.RpcInvocationData(
        request_id="r", caller_identity=caller, payload=payload, response_timeout=5.0
    )


async def test_command_rpc_accepts_only_the_candidate() -> None:
    agent = MagicMock(spec=InterviewAgent)
    agent.command.return_value = True
    handle = command_handler(agent, "candidate-1")
    assert await handle(rpc('{"command": "pause"}')) == "ok"
    agent.command.assert_called_once_with("pause")
    for data, code in [
        (rpc('{"command": "pause"}', caller="someone"), 403),
        (rpc('{"command": "reboot"}'), 400),
    ]:
        with pytest.raises(rtc.RpcError) as error:
            await handle(data)
        assert error.value.code == code
    agent.command.return_value = False  # driver 还没起来
    with pytest.raises(rtc.RpcError):
        await handle(rpc('{"command": "end"}'))


async def test_event_channel_sends_in_order_and_survives_failures() -> None:
    sent: list[str] = []

    async def send(text: str) -> None:
        if "paused" in text:
            raise RuntimeError("participant left")
        sent.append(text)

    channel = EventChannel(send)
    for value in ("speaking", "paused", "listening"):
        channel.send(VoiceStateEvent(value=value))  # type: ignore[arg-type]
    with capture_logs() as logs:
        await channel.aclose()
    await channel.aclose()  # 可重复调用
    channel.send(VoiceStateEvent(value="thinking"))  # 关了之后不再排队
    assert [json.loads(text)["value"] for text in sent] == ["speaking", "listening"]
    assert [e["event"] for e in logs] == ["voice_event_send_failed"]


async def test_agent_reports_speaking_and_forwards_commands() -> None:
    agent, driver, _ = make_agent()
    events = MagicMock()
    agent._events = events  # pyright: ignore[reportPrivateUsage]
    agent._on_agent_state(MagicMock(new_state="speaking", created_at=100.0))  # pyright: ignore[reportPrivateUsage]
    agent._on_agent_state(MagicMock(new_state="listening", created_at=101.0))  # pyright: ignore[reportPrivateUsage]
    assert [c.args for c in events.speaking.call_args_list] == [(True,), (False,)]
    assert agent.command("repeat") is True
    driver.command.assert_called_once_with("repeat")


def tts_metrics(ttfb: float, *, cancelled: bool = False) -> Any:
    return MagicMock(
        metrics=metrics.TTSMetrics(
            label="tts",
            request_id="r",
            timestamp=0.0,
            ttfb=ttfb,
            duration=1.0,
            audio_duration=1.0,
            cancelled=cancelled,
            characters_count=4,
            streamed=True,
        )
    )


async def test_agent_feeds_the_turn_recorder() -> None:
    agent, driver, wall = make_agent()
    samples: list[TurnSample] = []
    agent._recorder = TurnRecorder(samples.append)  # pyright: ignore[reportPrivateUsage]
    stopped = MagicMock(old_state="speaking", new_state="listening", created_at=103.0)
    agent._on_user_state(speaking(101.0))  # pyright: ignore[reportPrivateUsage]
    agent._on_user_state(stopped)  # pyright: ignore[reportPrivateUsage]
    wall.now = 104.0
    answer = message("我做过支付系统。")
    answer.metrics = {"end_of_turn_delay": 1.3, "transcription_delay": 0.4}
    await agent.on_user_turn_completed(llm.ChatContext.empty(), answer)
    agent._on_first_latency(UsageRole.EVAL, 2000)  # pyright: ignore[reportPrivateUsage]  # 评估不算
    agent._on_first_latency(UsageRole.FRONT, 650)  # pyright: ignore[reportPrivateUsage]
    agent._on_metrics(tts_metrics(0.2, cancelled=True))  # pyright: ignore[reportPrivateUsage]
    agent._on_metrics(tts_metrics(0.3))  # pyright: ignore[reportPrivateUsage]
    agent._on_metrics(MagicMock(metrics=object()))  # pyright: ignore[reportPrivateUsage]
    agent._on_agent_state(MagicMock(new_state="speaking", created_at=105.0))  # pyright: ignore[reportPrivateUsage]
    agent._on_user_state(speaking(105.5))  # pyright: ignore[reportPrivateUsage]  # 面试官说话时插话
    agent._recorder.interrupted()  # pyright: ignore[reportPrivateUsage, reportOptionalMemberAccess]
    driver.user_turn.assert_called_once()
    await agent.stop()  # 会话结束交出最后一轮
    assert samples == [
        TurnSample(
            eou_ms=1300,
            stt_ms=400,
            llm_ttft_ms=650,
            tts_ttfb_ms=300,
            e2e_ms=2000,
            barge_in=True,
            overlap=True,
        )
    ]


class FakeSession:
    def __init__(self, added: list[Any], *, fail: bool = False) -> None:
        self.added = added
        self.fail = fail
        self.sync_session = Session()  # bind_user 只记在会话的 info 里

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        if self.fail:
            raise RuntimeError("db down")


async def test_turn_metric_writer_writes_in_background_and_survives_failures() -> None:
    added: list[Any] = []
    interview = uuid.uuid4()
    writer = TurnMetricWriter(
        lambda: FakeSession(added),  # type: ignore[arg-type, return-value]
        user_id=USER,
        interview_id=interview,
    )
    with capture_logs() as logs:
        writer.write(TurnSample(e2e_ms=1800, barge_in=True))
        await writer.aclose()
    [row] = added
    assert isinstance(row, TurnMetric)
    assert (row.interview_id, row.user_id, row.e2e_ms, row.barge_in) == (
        interview,
        USER,
        1800,
        True,
    )
    assert any(e["event"] == "voice_turn_metrics" and e["e2e_ms"] == 1800 for e in logs)
    failing = TurnMetricWriter(
        lambda: FakeSession([], fail=True),  # type: ignore[arg-type, return-value]
        user_id=USER,
        interview_id=interview,
    )
    with capture_logs() as logs:
        failing.write(TurnSample())
        await failing.aclose()
    assert [e["event"] for e in logs][-1] == "voice_turn_metric_write_failed"


async def test_late_recognition_corrects_before_or_after_the_turn_is_committed() -> None:
    agent, driver, _ = make_agent(Language.EN)
    # 还没提交：提交时直接用更正后的文字，面试官拿到的就是准确的话
    agent.on_stt_correction("Padden", "Pardon?")
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("Padden"))
    assert driver.user_turn.call_args.args[0] == "Pardon?"
    driver.correct_turn.assert_not_called()
    # 已经提交：交给编排器更正记录
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message("since general 2026"))
    agent.on_stt_correction("since general 2026", "since January 2026")
    driver.correct_turn.assert_called_once_with("since general 2026", "since January 2026")


async def test_candidate_away_back_and_gone_reach_the_driver() -> None:
    # PR-39：断线时作废没说完的这一轮并静默暂停；回来发 resume；超时结束
    agent, driver, _ = make_agent(Language.EN)
    agent._on_user_state(speaking(101.0))  # pyright: ignore[reportPrivateUsage]
    assert agent.user_in_turn()
    agent.candidate_away()
    assert not agent.user_in_turn()
    driver.candidate_away.assert_called_once()
    agent.candidate_back()
    driver.command.assert_called_once_with("resume")
    agent.candidate_gone()
    driver.abandon.assert_called_once()
