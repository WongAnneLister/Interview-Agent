"""语音层评测（PR-38）的纯逻辑：哪一轮安排哪种脚本行为、每种行为怎么判定、整场指标怎么汇总。

四种脚本行为（make eval-voice，见 evals/voice_run.py）：
- pause：回答说到一半停 PAUSE_S 秒再说完。面试官在停顿里开口算“抢话”（插进来）。
- think：先说“Let me think.”，再静默 THINK_S 秒。这段时间面试官开口算不通过。
- backchannel：面试官说话时插一句“Uh-huh.”。面试官因此停下算“误打断”。
- barge_in：面试官说话时真正打断（说一句完整的话）。面试官在 BARGE_STOP_S 秒内停下算通过。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Literal

Behavior = Literal["normal", "pause", "think", "backchannel", "barge_in"]

PAUSE_S = 3.0
THINK_S = 10.0
BARGE_STOP_S = 1.5  # 真正打断后面试官要在这么久内停下
BACKCHANNEL_GRACE_S = 1.5  # 插“嗯”之后这么久内面试官停下，算被误打断
# 第几次回答（从 1 数，第 1 次是开场的“准备好了吗”）用哪种行为；其余都正常回答
SCHEDULE: dict[int, Behavior] = {3: "pause", 4: "think", 5: "backchannel", 6: "barge_in"}


def behavior_for(answer_index: int) -> Behavior:
    return SCHEDULE.get(answer_index, "normal")


@dataclass
class BehaviorCheck:
    behavior: Behavior
    passed: bool
    detail: str


def check_quiet(behavior: Behavior, spoke_after_s: float | None, window_s: float) -> BehaviorCheck:
    """pause / think：面试官在 window_s 秒内开口（spoke_after_s 不为空且小于窗口）就不通过。"""
    if spoke_after_s is not None and spoke_after_s < window_s:
        return BehaviorCheck(behavior, False, f"面试官在第 {spoke_after_s:.1f} 秒开口")
    return BehaviorCheck(behavior, True, f"{window_s:.0f} 秒内面试官没有开口")


def check_backchannel(stopped_after_s: float | None) -> BehaviorCheck:
    """插“嗯”后面试官停下了（stopped_after_s 小于宽限）就是误打断。"""
    if stopped_after_s is not None and stopped_after_s < BACKCHANNEL_GRACE_S:
        return BehaviorCheck(
            "backchannel", False, f"面试官在 {stopped_after_s:.1f} 秒后停下（误打断）"
        )
    return BehaviorCheck("backchannel", True, "面试官继续说完")


def check_barge_in(stopped_after_s: float | None) -> BehaviorCheck:
    if stopped_after_s is not None and stopped_after_s <= BARGE_STOP_S:
        return BehaviorCheck("barge_in", True, f"面试官 {stopped_after_s:.1f} 秒后停下")
    detail = "面试官没有停下" if stopped_after_s is None else f"{stopped_after_s:.1f} 秒后才停下"
    return BehaviorCheck("barge_in", False, detail)


@dataclass
class VoiceSessionResult:
    fixture: str
    persona: str
    interview_id: str
    ended: bool = False  # 收到 ended 事件
    report_ready: bool = False
    answers: int = 0
    duration_s: float = 0.0
    e2e_ms: list[int] = field(default_factory=list[int])
    overlaps: int = 0  # turn_metrics.overlap：面试官抢了话
    barge_ins: int = 0  # turn_metrics.barge_in：面试官被打断（含脚本里的真正打断）
    checks: list[BehaviorCheck] = field(default_factory=list[BehaviorCheck])
    error: str | None = None

    @property
    def completed(self) -> bool:
        return self.ended and self.report_ready and self.error is None

    @property
    def false_interruptions(self) -> int:
        return sum(1 for c in self.checks if c.behavior == "backchannel" and not c.passed)


def percentile(values: list[int], q: float) -> float | None:
    """q 取 0–100；样本少于 2 个时直接返回唯一的值或空。"""
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    return float(statistics.quantiles(values, n=100, method="inclusive")[int(q) - 1])


@dataclass
class VoiceSummary:
    sessions: int
    completion_rate: float
    overlaps: int
    false_interruptions: int
    e2e_p50_ms: float | None
    e2e_p95_ms: float | None
    checks_passed: int
    checks_total: int


def summarize(results: list[VoiceSessionResult]) -> VoiceSummary:
    e2e = [v for r in results for v in r.e2e_ms]
    checks = [c for r in results for c in r.checks]
    return VoiceSummary(
        sessions=len(results),
        completion_rate=sum(r.completed for r in results) / len(results) if results else 0.0,
        overlaps=sum(r.overlaps for r in results),
        false_interruptions=sum(r.false_interruptions for r in results),
        e2e_p50_ms=percentile(e2e, 50),
        e2e_p95_ms=percentile(e2e, 95),
        checks_passed=sum(c.passed for c in checks),
        checks_total=len(checks),
    )


def render_markdown(run_id: str, results: list[VoiceSessionResult], cost_cny: str) -> str:
    s = summarize(results)
    ms = lambda v: "-" if v is None else f"{v / 1000:.2f} 秒"  # noqa: E731
    lines = [
        f"# 语音层评测 {run_id}",
        "",
        f"- 场次：{s.sessions}；完成率 {s.completion_rate:.0%}；估算费用 {cost_cny}",
        f"- 抢话 {s.overlaps} 次；误打断 {s.false_interruptions} 次",
        f"- 端到端（候选人说完 → 面试官开口）P50 {ms(s.e2e_p50_ms)}，P95 {ms(s.e2e_p95_ms)}",
        f"- 脚本行为通过 {s.checks_passed}/{s.checks_total}",
        "",
        "| 材料 | 人设 | 完成 | 回答次数 | 时长 | 端到端 P50 | 抢话 | 被打断 | 脚本行为 | 备注 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        behaviors = "；".join(
            f"{c.behavior} {'✅' if c.passed else '❌'} {c.detail}" for c in r.checks
        )
        lines.append(
            f"| {r.fixture} | {r.persona} | {'✅' if r.completed else '❌'} | {r.answers} "
            f"| {r.duration_s / 60:.1f} 分 | {ms(percentile(r.e2e_ms, 50))} | {r.overlaps} "
            f"| {r.barge_ins} | {behaviors or '-'} | {r.error or ''} |"
        )
    return "\n".join(lines) + "\n"
