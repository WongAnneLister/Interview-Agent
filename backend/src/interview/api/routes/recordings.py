"""面试录音（PR-34）。

GET /api/interviews/{id}/recording：返回这场面试各段录音的短时效签名链接。一次语音会话一段，
续面时有多段；start_ms 是这段录音第 0 秒在面试时间轴上的位置，某一轮在录音里的位置 =
turn.start_ms - start_ms（落在 [0, duration_ms) 内的那一段）。链接过期后重新请求即可。
不是自己的面试、或者还没有录音，都返回 404。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from interview.api.deps import CurrentUserId, DbSession, get_resources, get_storage
from interview.api.errors import NotFoundError
from interview.api.resources import Resources
from interview.db.models import Recording
from interview.db.repository import UserScopedRepository
from interview.domain.plan import InterviewRepository
from interview.storage.base import ObjectStore

router = APIRouter(prefix="/api/interviews", tags=["recordings"])


class RecordingRepository(UserScopedRepository[Recording]):
    model = Recording


class RecordingSegmentOut(BaseModel):
    start_ms: int
    duration_ms: int
    url: str


class RecordingOut(BaseModel):
    interview_id: uuid.UUID
    expires_at: datetime
    segments: list[RecordingSegmentOut]


@router.get("/{interview_id}/recording")
async def get_recording(
    interview_id: uuid.UUID,
    user_id: CurrentUserId,
    session: DbSession,
    storage: Annotated[ObjectStore, Depends(get_storage)],
    resources: Annotated[Resources, Depends(get_resources)],
) -> RecordingOut:
    interview = await InterviewRepository(session, user_id).get(interview_id)
    if interview is None or interview.user_id != user_id:
        raise NotFoundError("面试不存在")
    rows = await session.scalars(
        RecordingRepository(session, user_id)
        .select()
        .where(Recording.interview_id == interview_id)
        .order_by(Recording.start_ms)
    )
    recordings = list(rows)
    if not recordings:
        raise NotFoundError("这场面试没有录音", code="recording_not_found")
    ttl_s = resources.settings.recording.url_ttl_s
    bucket = resources.settings.s3.bucket_recordings
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl_s)
    return RecordingOut(
        interview_id=interview_id,
        expires_at=expires_at,
        segments=[
            RecordingSegmentOut(
                start_ms=row.start_ms,
                duration_ms=row.duration_ms,
                url=await storage.presign(bucket, row.key, expires_s=ttl_s),
            )
            for row in recordings
        ],
    )
