"""面试历史与删除（PR-36）：分页、只看自己的、删除的完整性、越权删除被拒绝、删文件失败可由清理脚本补删。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cleanup_recordings import purge_orphans
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlite_helpers import create_tables
from test_api import make_settings, open_client
from test_orchestrator import INTERVIEW_ID, RESUME_ID, USER, make_plan, seed

from interview.api.app import create_app
from interview.api.resources import Resources
from interview.db.models import (
    Evaluation,
    EvaluationPhase,
    Interview,
    InterviewStyle,
    InterviewType,
    Language,
    Plan,
    Recording,
    Report,
    ReportStatus,
    Resume,
    Turn,
    TurnMetric,
    TurnRole,
    User,
)
from interview.db.scope import bind_user
from interview.db.session import make_sessionmaker
from interview.providers.registry import ProviderRegistry
from interview.storage.base import StorageError
from interview.storage.memory import MemoryObjectStore
from interview.voice.recording import recording_key

OTHER_USER = uuid.UUID("00000000-0000-4000-8000-000000000091")
OTHER_INTERVIEW = uuid.UUID("00000000-0000-4000-8000-000000000092")
BUCKET = "recordings"
TABLES = (User, Resume, Interview, Plan, Turn, Evaluation, Report, TurnMetric, Recording)


def interview(id_: uuid.UUID, user: uuid.UUID, created: datetime, title: str) -> Interview:
    return Interview(
        id=id_,
        user_id=user,
        resume_id=RESUME_ID,
        jd_text="x",
        jd_title=title,
        type=InterviewType.TECHNICAL,
        style=InterviewStyle.GENTLE,
        language=Language.EN,
        duration_min=15,
        created_at=created,
    )


@pytest.fixture
async def setup() -> AsyncIterator[
    tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession], MemoryObjectStore]
]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await create_tables(conn, *TABLES)
    sm = make_sessionmaker(engine)
    await seed(sm, make_plan())  # INTERVIEW_ID：USER 的面试
    store = MemoryObjectStore()
    base = datetime(2026, 12, 1, tzinfo=UTC)
    async with sm() as session:
        bind_user(session.sync_session, USER)
        for day, title in [(2, "Backend"), (3, "AI Engineer")]:
            session.add(interview(uuid.uuid4(), USER, base + timedelta(days=day), title))
        turn = Turn(
            interview_id=INTERVIEW_ID,
            user_id=USER,
            seq=1,
            role=TurnRole.CANDIDATE,
            text="hi",
            start_ms=0,
            end_ms=10,
            question_id="q1",
        )
        session.add(turn)
        await session.flush()
        session.add_all(
            [
                Evaluation(
                    interview_id=INTERVIEW_ID,
                    user_id=USER,
                    phase=EvaluationPhase.FINAL,
                    turn_id=turn.id,
                    question_id="q1",
                    competency="后端开发",
                    score=4,
                    evidence_json=[],
                    detail_json={},
                    model="m",
                    prompt_version="p@1",
                ),
                Report(
                    interview_id=INTERVIEW_ID,
                    user_id=USER,
                    status=ReportStatus.READY,
                    summary_json={"overall_score": 3.7},
                ),
                TurnMetric(interview_id=INTERVIEW_ID, user_id=USER, turn_id=turn.id, e2e_ms=2000),
                Recording(
                    interview_id=INTERVIEW_ID,
                    user_id=USER,
                    key=recording_key(USER, INTERVIEW_ID, 0),
                    start_ms=0,
                    duration_ms=1000,
                    size_bytes=3,
                ),
            ]
        )
        await session.commit()
    store.objects[(BUCKET, recording_key(USER, INTERVIEW_ID, 0))] = b"mp3"
    async with sm() as session:  # 另一个用户的面试
        session.add(User(id=OTHER_USER, email="other@example.com"))
        await session.flush()
        bind_user(session.sync_session, OTHER_USER)
        session.add(interview(OTHER_INTERVIEW, OTHER_USER, base, "Other"))
        await session.commit()
    settings = make_settings(user=USER)
    resources = Resources(
        settings=settings,
        sessionmaker=sm,
        providers=ProviderRegistry(settings.providers),
        storage=store,
    )
    app = create_app(settings, resource_factory=lambda _s: resources, init_observability=False)
    async with open_client(app) as client:
        yield client, sm, store
    await engine.dispose()


async def count(sm: async_sessionmaker[AsyncSession], model: Any, user: uuid.UUID = USER) -> int:
    async with sm() as session:
        bind_user(session.sync_session, user)
        value = await session.scalar(
            select(func.count()).select_from(model).where(model.user_id == user)
        )
        return int(value or 0)


async def test_list_is_newest_first_paginated_and_only_mine(setup: Any) -> None:
    client, _, _ = setup
    first = (await client.get("/api/interviews", params={"limit": 2})).json()
    assert first["total"] == 3 and first["next_offset"] == 2
    seeded, newer = first["items"]  # 预置的那场是现在创建的，排最前
    assert seeded["id"] == str(INTERVIEW_ID) and seeded["overall_score"] == 3.7
    assert newer["job_title"] == "AI Engineer" and newer["overall_score"] is None
    rest = (await client.get("/api/interviews", params={"limit": 2, "offset": 2})).json()
    assert rest["next_offset"] is None
    assert [item["job_title"] for item in rest["items"]] == ["Backend"]
    assert all(item["job_title"] != "Other" for item in [*first["items"], *rest["items"]])


async def test_delete_removes_every_row_and_the_recording_file(setup: Any) -> None:
    client, sm, store = setup
    response = await client.delete(f"/api/interviews/{INTERVIEW_ID}")
    assert response.status_code == 204
    for model in (Interview, Plan, Turn, Evaluation, Report, TurnMetric, Recording):
        remaining = await count(sm, model)
        assert remaining == (2 if model is Interview else 0), model.__name__
    assert not store.objects
    assert (await client.get(f"/api/interviews/{INTERVIEW_ID}/report")).status_code == 404


async def test_cannot_delete_another_users_interview(setup: Any) -> None:
    client, sm, _ = setup
    response = await client.delete(f"/api/interviews/{OTHER_INTERVIEW}")
    assert response.status_code == 404
    assert await count(sm, Interview, OTHER_USER) == 1


async def test_failed_file_delete_is_left_for_the_orphan_cleanup(setup: Any) -> None:
    client, sm, store = setup

    async def broken(bucket: str, key: str) -> None:
        raise StorageError("对象存储调用失败")

    original = store.delete
    store.delete = broken  # type: ignore[method-assign]
    assert (await client.delete(f"/api/interviews/{INTERVIEW_ID}")).status_code == 204
    assert await count(sm, Recording) == 0 and len(store.objects) == 1  # 记录删了，文件成了孤儿
    store.delete = original  # type: ignore[method-assign]
    key = (BUCKET, recording_key(USER, INTERVIEW_ID, 0))
    just_now = await purge_orphans(sm, store, BUCKET)
    assert just_now.expired == 0  # 刚上传的不动（可能正在保存）
    store.modified[key] = datetime.now(UTC) - timedelta(hours=2)
    result = await purge_orphans(sm, store, BUCKET)
    assert (result.expired, result.deleted) == (1, 1) and not store.objects
