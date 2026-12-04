"""语音每轮指标（PR-33，纯逻辑）：收集、判定抢话、导出 Prometheus、统计分位数。

一轮 = 候选人的一轮回答交给编排器，到下一轮开始（或会话结束）。五个耗时都取本轮第一次出现的值：
- eou_ms：候选人停下 → 判定这一轮说完（停顿等待 + 轮次检测），取自框架给用户消息的 metrics。
- stt_ms：候选人停下 → 拿到最终转写。
- llm_ttft_ms：前台模型首 token（不含等评估的时间）。
- tts_ttfb_ms：合成首包（这一轮第一段话，通常是过渡语）。
- e2e_ms：候选人停下 → 面试官第一帧音频播出。
另外两个标记：
- barge_in：面试官这一轮的回应被候选人打断。
- overlap（抢话）：被打断，且候选人是在面试官开口后 overlap_window_s 内开始说的——
  说明候选人还没说完，面试官就接话了。

开场、思考超时后的询问等不由候选人发起的话不算一轮。
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from interview.observability.prometheus import counter, histogram

STAGES = ("eou_ms", "stt_ms", "llm_ttft_ms", "tts_ttfb_ms", "e2e_ms")

_LATENCY = histogram(
    "voice_turn_latency_seconds",
    "语音每轮各环节耗时（秒）",
    ["stage"],
    buckets=(0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0, 12.0),
)
_TURNS = counter("voice_turns", "语音面试的轮数")
_BARGE_IN = counter("voice_barge_in", "面试官回应被候选人打断的轮数")
_OVERLAP = counter("voice_overlap", "抢话的轮数（候选人没说完面试官就开口，随即被打断）")


@dataclass(slots=True)
class TurnSample:
    eou_ms: int | None = None
    stt_ms: int | None = None
    llm_ttft_ms: int | None = None
    tts_ttfb_ms: int | None = None
    e2e_ms: int | None = None
    barge_in: bool = False
    overlap: bool = False
    turn_id: uuid.UUID | None = None  # 面试官这一轮回应的 turn（没有回应时为空）


def _ms(seconds: float | None) -> int | None:
    return None if seconds is None else max(0, round(seconds * 1000))


@dataclass(slots=True)
class _Round:
    sample: TurnSample
    reply_at: float | None = None  # 面试官开口的墙钟时间
    spoke_over_at: float | None = None  # 面试官说话时候选人开口的墙钟时间


@dataclass
class TurnRecorder:
    """按事件到达的顺序拼出每一轮；新一轮开始或 flush() 时把上一轮交给 emit。"""

    emit: Callable[[TurnSample], None]
    overlap_window_s: float = 2.0
    _round: _Round | None = field(default=None, init=False)

    def begin(self, *, eou_s: float | None, stt_s: float | None) -> None:
        self.flush()
        self._round = _Round(TurnSample(eou_ms=_ms(eou_s), stt_ms=_ms(stt_s)))

    def first_token(self, ms: float) -> None:
        if self._round is not None and self._round.sample.llm_ttft_ms is None:
            self._round.sample.llm_ttft_ms = max(0, round(ms))

    def tts_ttfb(self, seconds: float) -> None:
        if self._round is not None and self._round.sample.tts_ttfb_ms is None:
            self._round.sample.tts_ttfb_ms = _ms(seconds)

    def reply_started(self, *, at: float, since_user_stopped_s: float | None) -> None:
        current = self._round
        if current is None or current.reply_at is not None:
            return
        current.reply_at = at
        current.sample.e2e_ms = _ms(since_user_stopped_s)

    def interviewer_turn(self, turn_id: uuid.UUID) -> None:
        if self._round is not None and self._round.sample.turn_id is None:
            self._round.sample.turn_id = turn_id

    def spoke_over(self, at: float) -> None:
        """面试官说话时候选人开口（可能只是“嗯”，是否打断看 interrupted）。"""
        current = self._round
        if current is not None and current.spoke_over_at is None:
            current.spoke_over_at = at

    def interrupted(self) -> None:
        current = self._round
        if current is None or current.sample.barge_in:
            return
        current.sample.barge_in = True
        current.sample.overlap = is_overlap(
            current.reply_at, current.spoke_over_at, self.overlap_window_s
        )

    def flush(self) -> None:
        current, self._round = self._round, None
        if current is not None:
            self.emit(current.sample)


def is_overlap(reply_at: float | None, spoke_over_at: float | None, window_s: float) -> bool:
    if reply_at is None or spoke_over_at is None:
        return False
    return spoke_over_at - reply_at <= window_s


def observe(sample: TurnSample) -> None:
    """把一轮写进 Prometheus。"""
    _TURNS.inc()
    for stage in STAGES:
        value = getattr(sample, stage)
        if value is not None:
            _LATENCY.labels(stage=stage.removesuffix("_ms")).observe(value / 1000)
    if sample.barge_in:
        _BARGE_IN.inc()
    if sample.overlap:
        _OVERLAP.inc()


def percentile(values: Sequence[int], q: float) -> int | None:
    """最近秩法分位数（q 取 0–100）；没有数据时为空。"""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


@dataclass(frozen=True, slots=True)
class StageStats:
    count: int
    p50_ms: int | None
    p95_ms: int | None


@dataclass(frozen=True, slots=True)
class TurnStats:
    turns: int
    stages: dict[str, StageStats]
    barge_in_rate: float | None
    overlap_rate: float | None


def summarize(samples: Iterable[TurnSample]) -> TurnStats:
    rows = list(samples)
    stages: dict[str, StageStats] = {}
    for stage in STAGES:
        values = [v for row in rows if (v := getattr(row, stage)) is not None]
        stages[stage.removesuffix("_ms")] = StageStats(
            len(values), percentile(values, 50), percentile(values, 95)
        )
    total = len(rows)
    return TurnStats(
        turns=total,
        stages=stages,
        barge_in_rate=sum(r.barge_in for r in rows) / total if total else None,
        overlap_rate=sum(r.overlap for r in rows) / total if total else None,
    )
