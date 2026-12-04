"""语音每轮指标汇总：各环节 P50 / P95、打断率、抢话率、成本和可靠性（PR-33）。

用法（需要隧道；按 .env 的 DEFAULT_USER_ID 查询）：
  make metrics id=<面试ID>
  make metrics since=2026-12-01 [until=2026-12-04]   # 北京时间日期，含首尾两天
加 --json 输出机器可读格式。

口径：
- 一轮 = 候选人的一轮回答到面试官回应（见 voice/turn_metrics.py），只统计语音面试。
- 成本只算这些面试的用量（不含离线评测）；每轮成本 = 总成本 / 轮数。语音识别和合成是连续的流，
  没法按 turn_id 拆到每一轮，所以不按 turn_id 汇总。每分钟成本按面试时长（结束 - 开始）算。
- 结构化输出重试率 = 标记重试的大模型调用 / 全部大模型调用（每次调用按一条 output_tokens 用量计）。
- 评估降级只有 Prometheus 计数器，看 Grafana 语音看板。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from interview.config import DEFAULT_ENV_FILE, AppSettings, DatabaseSettings
from interview.db.models import Interview, TurnMetric, UsageEvent, UsageUnit
from interview.db.scope import bind_user
from interview.db.session import create_engine, make_sessionmaker
from interview.observability.pricing import BEIJING_TZ
from interview.voice.turn_metrics import TurnSample, TurnStats, summarize

STAGE_LABELS = {
    "eou": "轮次判定",
    "stt": "识别最终结果",
    "llm_ttft": "前台模型首 token",
    "tts_ttfb": "合成首包",
    "e2e": "端到端",
}


@dataclass(frozen=True, slots=True)
class Usage:
    cost_by_role: dict[str, Decimal]
    llm_calls: int
    retried_calls: int
    fallback_calls: int


@dataclass(frozen=True, slots=True)
class Summary:
    interviews: int
    stats: TurnStats
    total_cost_cny: Decimal
    cost_per_turn_cny: Decimal | None
    cost_per_min_cny: Decimal | None
    role_share: dict[str, float]
    retry_rate: float | None
    fallback_calls: int


def build_summary(
    samples: list[TurnSample], usage: Usage, *, interviews: int, minutes: float | None
) -> Summary:
    stats = summarize(samples)
    total = sum(usage.cost_by_role.values(), Decimal(0))
    quantum = Decimal("0.0001")
    return Summary(
        interviews=interviews,
        stats=stats,
        total_cost_cny=total,
        cost_per_turn_cny=(total / stats.turns).quantize(quantum) if stats.turns else None,
        cost_per_min_cny=(
            (total / Decimal(str(minutes))).quantize(quantum) if minutes and minutes > 0 else None
        ),
        role_share={
            role: float(cost / total)
            for role, cost in sorted(usage.cost_by_role.items(), key=lambda kv: -kv[1])
        }
        if total > 0
        else {},
        retry_rate=usage.retried_calls / usage.llm_calls if usage.llm_calls else None,
        fallback_calls=usage.fallback_calls,
    )


def _ms(value: int | None) -> str:
    return "-" if value is None else f"{value / 1000:.2f}s"


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value:.1%}"


def _money(value: Decimal | None) -> str:
    return "-" if value is None else f"¥{value:.4f}"


def render(scope: str, s: Summary) -> str:
    out = [f"{scope}（{s.interviews} 场语音面试，{s.stats.turns} 轮）", ""]
    if not s.stats.turns:
        return "\n".join([*out, "没有每轮指标记录（只有语音面试会记录）。"])
    out.append(f"  {'环节':<14}{'次数':>6}{'P50':>10}{'P95':>10}")
    for key, label in STAGE_LABELS.items():
        stage = s.stats.stages[key]
        out.append(f"  {label:<14}{stage.count:>6}{_ms(stage.p50_ms):>10}{_ms(stage.p95_ms):>10}")
    out += [
        "",
        f"打断率    {_pct(s.stats.barge_in_rate)}",
        f"抢话率    {_pct(s.stats.overlap_rate)}",
        "",
        f"总成本    {_money(s.total_cost_cny)}",
        f"每轮      {_money(s.cost_per_turn_cny)}",
        f"每分钟    {_money(s.cost_per_min_cny)}",
    ]
    if s.role_share:
        out.append("各角色占比  " + "  ".join(f"{r} {v:.0%}" for r, v in s.role_share.items()))
    out += [
        "",
        f"结构化输出重试率  {_pct(s.retry_rate)}",
        f"备用模型切换      {s.fallback_calls} 次",
        "评估降级次数见 Grafana 语音看板（只记在 Prometheus）",
    ]
    return "\n".join(out)


async def load(
    user_id: uuid.UUID, *, interview_id: uuid.UUID | None, since: date | None, until: date | None
) -> tuple[list[TurnSample], Usage, int, float | None]:
    where: list[Any] = []
    if interview_id is not None:
        where.append(TurnMetric.interview_id == interview_id)
    if since is not None:
        where.append(
            TurnMetric.created_at >= datetime.combine(since, datetime.min.time(), BEIJING_TZ)
        )
    if until is not None:
        end = datetime.combine(until + timedelta(days=1), datetime.min.time(), BEIJING_TZ)
        where.append(TurnMetric.created_at < end)
    url = DatabaseSettings(_env_file=DEFAULT_ENV_FILE).url.get_secret_value()  # pyright: ignore[reportCallIssue]
    engine = create_engine(url)
    try:
        async with make_sessionmaker(engine)() as session:
            bind_user(session.sync_session, user_id)
            rows = (await session.scalars(select(TurnMetric).where(*where))).all()
            ids = {row.interview_id for row in rows}
            usage_rows = (
                await session.execute(
                    select(
                        UsageEvent.role,
                        func.coalesce(func.sum(UsageEvent.est_cost_cny), 0),
                    )
                    .where(UsageEvent.interview_id.in_(ids), UsageEvent.is_eval.is_(False))
                    .group_by(UsageEvent.role)
                )
            ).all()
            calls = (
                await session.execute(
                    select(
                        func.count(),
                        func.count().filter(UsageEvent.is_retry),
                        func.count().filter(UsageEvent.is_fallback),
                    ).where(
                        UsageEvent.interview_id.in_(ids),
                        UsageEvent.is_eval.is_(False),
                        UsageEvent.unit == UsageUnit.OUTPUT_TOKENS,
                    )
                )
            ).one()
            times = (
                await session.execute(
                    select(Interview.started_at, Interview.ended_at).where(Interview.id.in_(ids))
                )
            ).all()
    finally:
        await engine.dispose()
    samples = [
        TurnSample(
            eou_ms=r.eou_ms,
            stt_ms=r.stt_ms,
            llm_ttft_ms=r.llm_ttft_ms,
            tts_ttfb_ms=r.tts_ttfb_ms,
            e2e_ms=r.e2e_ms,
            barge_in=r.barge_in,
            overlap=r.overlap,
            turn_id=r.turn_id,
        )
        for r in rows
    ]
    usage = Usage(
        cost_by_role={role.value: Decimal(cost) for role, cost in usage_rows},
        llm_calls=calls[0],
        retried_calls=calls[1],
        fallback_calls=calls[2],
    )
    seconds = [(end - start).total_seconds() for start, end in times if start and end]
    minutes = sum(seconds) / 60 if seconds else None
    return samples, usage, len(ids), minutes


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    raise TypeError(type(value).__name__)


async def run(args: argparse.Namespace) -> int:
    user_id = AppSettings(_env_file=DEFAULT_ENV_FILE).default_user_id  # pyright: ignore[reportCallIssue]
    if user_id is None:
        print("DEFAULT_USER_ID 未配置：先运行 make seed", file=sys.stderr)
        return 1
    samples, usage, interviews, minutes = await load(
        user_id, interview_id=args.id, since=args.since, until=args.until
    )
    summary = build_summary(samples, usage, interviews=interviews, minutes=minutes)
    if args.json:
        print(json.dumps(asdict(summary), ensure_ascii=False, indent=2, default=_json_default))
        return 0
    if args.id is not None:
        scope = f"面试 {args.id}"
    else:
        scope = f"{args.since or '最早'} 至 {args.until or '今天'}"
    print(render(scope, summary))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--id", type=uuid.UUID, help="面试 ID")
    parser.add_argument("--since", type=date.fromisoformat, help="开始日期（北京时间，含）")
    parser.add_argument("--until", type=date.fromisoformat, help="结束日期（北京时间，含）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    if args.id is None and args.since is None:
        parser.error("需要 --id 或 --since")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
