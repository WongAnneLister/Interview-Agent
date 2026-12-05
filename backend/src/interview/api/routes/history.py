"""面试历史与删除（PR-36）。

GET /api/interviews：按创建时间倒序分页，返回岗位名、日期、类型、语言、状态和报告的总体得分。
DELETE /api/interviews/{id}：一个事务里删掉这场面试的发言、评估、报告、每轮指标、录音记录、计划
和面试本身；提交后再删对象存储里的录音文件。删文件失败只记日志：记录已经没了，文件成了孤儿，
`make recordings-cleanup args=--orphans` 会把没有记录的录音文件删掉（可重复执行）。
用量记录（usage_events）保留：它是费用和预算的依据，不随面试删除。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel
from sqlalchemy import delete, func, select

from interview.api.deps import CurrentUserId, DbSession, get_resources, get_storage
from interview.api.errors import NotFoundError
from interview.api.resources import Resources
from interview.db.models import (
    Evaluation,
    Interview,
    InterviewStatus,
    InterviewType,
    Language,
    Plan,
    Recording,
    Report,
    ReportStatus,
    Turn,
    TurnMetric,
)
from interview.db.scope import bind_user
from interview.observability.tracing import span
from interview.storage.base import ObjectStore, StorageError

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/interviews", tags=["history"])


class InterviewSummaryOut(BaseModel):
    id: uuid.UUID
    job_title: str | None
    type: InterviewType
    language: Language
    status: InterviewStatus
    duration_min: int
    created_at: datetime
    started_at: datetime | None
    overall_score: float | None  # 报告生成好才有；没考察到任何能力项时也为空


class InterviewPageOut(BaseModel):
    items: list[InterviewSummaryOut]
    total: int
    next_offset: int | None  # 没有下一页时为空


def _score(summary: dict[str, Any] | None, status: ReportStatus | None) -> float | None:
    if status is not ReportStatus.READY or not summary:
        return None
    value = summary.get("overall_score")
    return float(value) if isinstance(value, int | float) else None


@router.get("")
async def list_interviews(
    user_id: CurrentUserId,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> InterviewPageOut:
    bind_user(session.sync_session, user_id)
    total = await session.scalar(
        select(func.count()).select_from(Interview).where(Interview.user_id == user_id)
    )
    rows = await session.execute(
        select(Interview, Report.summary_json, Report.status)
        .outerjoin(
            Report,
            (Report.interview_id == Interview.id) & (Report.user_id == Interview.user_id),
        )
        .where(Interview.user_id == user_id)
        .order_by(Interview.created_at.desc(), Interview.id)
        .limit(limit)
        .offset(offset)
    )
    items = [
        InterviewSummaryOut(
            id=interview.id,
            job_title=interview.jd_title,
            type=interview.type,
            language=interview.language,
            status=interview.status,
            duration_min=interview.duration_min,
            created_at=interview.created_at,
            started_at=interview.started_at,
            overall_score=_score(summary, status),
        )
        for interview, summary, status in rows.tuples()
    ]
    count = total or 0
    end = offset + len(items)
    return InterviewPageOut(items=items, total=count, next_offset=end if end < count else None)


@router.delete("/{interview_id}", status_code=204)
async def delete_interview(
    interview_id: uuid.UUID,
    user_id: CurrentUserId,
    session: DbSession,
    resources: Annotated[Resources, Depends(get_resources)],
    storage: Annotated[ObjectStore, Depends(get_storage)],
) -> Response:
    bind_user(session.sync_session, user_id)
    owned = await session.scalar(
        select(Interview.id).where(Interview.id == interview_id, Interview.user_id == user_id)
    )
    if owned is None:
        raise NotFoundError("面试不存在")
    with span("interview.delete", interview_id=str(interview_id), role="api"):
        keys = list(
            await session.scalars(
                select(Recording.key).where(
                    Recording.interview_id == interview_id, Recording.user_id == user_id
                )
            )
        )
        # 子表先删（外键是 CASCADE，这里显式删，不依赖数据库是否开了外键约束）
        for model in (Evaluation, TurnMetric, Report, Recording, Turn, Plan):
            await session.execute(
                delete(model).where(model.interview_id == interview_id, model.user_id == user_id)
            )
        await session.execute(
            delete(Interview).where(Interview.id == interview_id, Interview.user_id == user_id)
        )
        await session.commit()
        failed = 0
        bucket = resources.settings.s3.bucket_recordings
        for key in keys:
            try:
                await storage.delete(bucket, key)
            except StorageError:
                failed += 1
        if failed:
            # 记录已经删了，文件成了孤儿：recordings-cleanup --orphans 会删掉（只记数量，不记 key）
            log.warning("interview_recording_delete_failed", failed=failed, total=len(keys))
        log.info("interview_deleted", interview_id=str(interview_id), recordings=len(keys))
    return Response(status_code=204)
