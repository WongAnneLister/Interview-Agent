"""语音指标汇总：成本、比例和输出格式（数据库查询部分靠手动 make metrics 验证）。"""

from __future__ import annotations

from decimal import Decimal

from metrics_summary import Usage, build_summary, render

from interview.voice.turn_metrics import TurnSample

SAMPLES = [
    TurnSample(e2e_ms=1800, eou_ms=1200, stt_ms=300, barge_in=True, overlap=True),
    TurnSample(e2e_ms=2400, eou_ms=1300, stt_ms=200),
    TurnSample(e2e_ms=3000, llm_ttft_ms=700, tts_ttfb_ms=250),
    TurnSample(),
]
USAGE = Usage(
    cost_by_role={"front": Decimal("0.30"), "eval": Decimal("0.60"), "tts": Decimal("0.10")},
    llm_calls=20,
    retried_calls=1,
    fallback_calls=2,
)


def test_build_summary_divides_cost_and_counts_reliability() -> None:
    s = build_summary(SAMPLES, USAGE, interviews=1, minutes=12.5)
    assert s.total_cost_cny == Decimal("1.00")
    assert s.cost_per_turn_cny == Decimal("0.2500")
    assert s.cost_per_min_cny == Decimal("0.0800")
    assert list(s.role_share) == ["eval", "front", "tts"]  # 按成本从高到低
    assert s.role_share["eval"] == 0.6
    assert (s.retry_rate, s.fallback_calls) == (0.05, 2)
    assert s.stats.stages["e2e"].p50_ms == 2400


def test_build_summary_without_data() -> None:
    empty = Usage(cost_by_role={}, llm_calls=0, retried_calls=0, fallback_calls=0)
    s = build_summary([], empty, interviews=0, minutes=None)
    assert (s.cost_per_turn_cny, s.cost_per_min_cny, s.retry_rate) == (None, None, None)
    assert s.role_share == {}
    assert "没有每轮指标记录" in render("面试 x", s)


def test_render_lists_stages_rates_and_costs() -> None:
    text = render("面试 x", build_summary(SAMPLES, USAGE, interviews=1, minutes=12.5))
    assert "（1 场语音面试，4 轮）" in text
    assert "端到端" in text and "2.40s" in text and "3.00s" in text
    assert "打断率    25.0%" in text and "抢话率    25.0%" in text
    assert "每轮      ¥0.2500" in text
    assert "eval 60%" in text
    assert "结构化输出重试率  5.0%" in text and "备用模型切换      2 次" in text
