"""语音每轮指标：按事件拼出一轮、抢话判定、分位数统计、Prometheus。"""

from __future__ import annotations

import uuid

import pytest
from prometheus_client import REGISTRY

from interview.voice.turn_metrics import (
    StageStats,
    TurnRecorder,
    TurnSample,
    is_overlap,
    observe,
    percentile,
    summarize,
)

TURN = uuid.uuid4()


def recorder() -> tuple[TurnRecorder, list[TurnSample]]:
    samples: list[TurnSample] = []
    return TurnRecorder(samples.append, overlap_window_s=2.0), samples


def test_a_round_collects_the_first_value_of_each_stage() -> None:
    rec, samples = recorder()
    rec.tts_ttfb(0.3)  # 开场的合成：还没有候选人的一轮，不算
    rec.begin(eou_s=1.4, stt_s=0.2)
    rec.first_token(812.4)
    rec.first_token(300)  # 之后的调用（如思考超时后的询问）不覆盖
    rec.tts_ttfb(0.25)
    rec.tts_ttfb(0.9)
    rec.reply_started(at=100.0, since_user_stopped_s=2.1)
    rec.reply_started(at=104.0, since_user_stopped_s=6.0)
    rec.interviewer_turn(TURN)
    rec.interviewer_turn(uuid.uuid4())
    assert samples == []  # 下一轮开始或 flush 时才交出
    rec.begin(eou_s=None, stt_s=None)
    rec.flush()
    rec.flush()
    assert samples == [
        TurnSample(
            eou_ms=1400, stt_ms=200, llm_ttft_ms=812, tts_ttfb_ms=250, e2e_ms=2100, turn_id=TURN
        ),
        TurnSample(),
    ]


def test_interrupted_reply_is_a_barge_in_and_maybe_an_overlap() -> None:
    rec, samples = recorder()
    rec.begin(eou_s=1.2, stt_s=0.1)
    rec.reply_started(at=100.0, since_user_stopped_s=1.5)
    rec.spoke_over(101.0)  # 面试官开口 1 秒后候选人接着说：还没说完
    rec.interrupted()
    rec.begin(eou_s=1.2, stt_s=0.1)
    rec.reply_started(at=200.0, since_user_stopped_s=1.5)
    rec.spoke_over(206.0)  # 听了 6 秒才打断：正常的打断，不是抢话
    rec.interrupted()
    rec.begin(eou_s=1.2, stt_s=0.1)
    rec.reply_started(at=300.0, since_user_stopped_s=1.5)
    rec.spoke_over(300.5)  # 只说了“嗯”，没有打断
    rec.flush()
    assert [(s.barge_in, s.overlap) for s in samples] == [
        (True, True),
        (True, False),
        (False, False),
    ]


@pytest.mark.parametrize(
    ("reply_at", "spoke_at", "expected"),
    [(10.0, 11.9, True), (10.0, 12.0, True), (10.0, 12.1, False), (None, 11.0, False)],
)
def test_is_overlap(reply_at: float | None, spoke_at: float | None, expected: bool) -> None:
    assert is_overlap(reply_at, spoke_at, 2.0) is expected


def test_percentile_uses_nearest_rank() -> None:
    assert percentile([], 50) is None
    assert percentile([300], 95) == 300
    values = list(range(1, 21))  # 1..20
    assert percentile(values, 50) == 10
    assert percentile(values, 95) == 19
    assert percentile(list(reversed(values)), 100) == 20


def test_summarize_counts_rates_and_skips_missing_stages() -> None:
    rows = [
        TurnSample(e2e_ms=1000, eou_ms=1200, barge_in=True, overlap=True),
        TurnSample(e2e_ms=3000, eou_ms=1300),
        TurnSample(e2e_ms=2000, barge_in=True),
        TurnSample(),
    ]
    stats = summarize(rows)
    assert stats.turns == 4
    assert stats.stages["e2e"] == StageStats(count=3, p50_ms=2000, p95_ms=3000)
    assert stats.stages["llm_ttft"] == StageStats(count=0, p50_ms=None, p95_ms=None)
    assert (stats.barge_in_rate, stats.overlap_rate) == (0.5, 0.25)
    assert summarize([]).barge_in_rate is None


def test_observe_exports_to_prometheus() -> None:
    def value(name: str, **labels: str) -> float:
        return REGISTRY.get_sample_value(name, labels) or 0.0

    before = (
        value("interview_voice_turns_total"),
        value("interview_voice_overlap_total"),
        value("interview_voice_turn_latency_seconds_count", stage="e2e"),
        value("interview_voice_turn_latency_seconds_count", stage="stt"),
    )
    observe(TurnSample(e2e_ms=1800, barge_in=True, overlap=True))
    after = (
        value("interview_voice_turns_total"),
        value("interview_voice_overlap_total"),
        value("interview_voice_turn_latency_seconds_count", stage="e2e"),
        value("interview_voice_turn_latency_seconds_count", stage="stt"),
    )
    assert [b - a for a, b in zip(before, after, strict=True)] == [1, 1, 1, 0]
