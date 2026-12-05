"""录音留存清理：只删过期的，对象和记录一起删；对象删不掉时保留记录下次再试。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from cleanup_recordings import cutoff_for, purge
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlite_helpers import create_tables
from test_orchestrator import INTERVIEW_ID, USER, make_plan, seed

from interview.db.models import Interview, Plan, Recording, Resume, User
from interview.db.scope import bind_user
from interview.db.session import make_sessionmaker
from interview.storage.base import StorageError
from interview.storage.memory import MemoryObjectStore
from interview.voice.recording import recording_key

NOW = datetime(2026, 12, 5, 12, tzinfo=UTC)
BUCKET = "recordings"


@pytest.fixture
async def sm() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await create_tables(conn, User, Resume, Interview, Plan, Recording)
    maker = make_sessionmaker(engine)
    await seed(maker, make_plan())
    async with maker() as session:
        bind_user(session.sync_session, USER)
        for start_ms, age_days in [(0, 40), (600_000, 31), (1_200_000, 2)]:
            session.add(
                Recording(
                    interview_id=INTERVIEW_ID,
                    user_id=USER,
                    key=recording_key(USER, INTERVIEW_ID, start_ms),
                    start_ms=start_ms,
                    duration_ms=1000,
                    size_bytes=500_000,
                    created_at=NOW - timedelta(days=age_days),
                )
            )
        await session.commit()
    yield maker
    await engine.dispose()


def store_with_all_objects() -> MemoryObjectStore:
    store = MemoryObjectStore()
    for start_ms in (0, 600_000, 1_200_000):
        store.objects[(BUCKET, recording_key(USER, INTERVIEW_ID, start_ms))] = b"mp3"
    return store


async def remaining(sm: async_sessionmaker[AsyncSession]) -> list[int]:
    async with sm() as session:
        bind_user(session.sync_session, USER)
        return sorted(r.start_ms for r in await session.scalars(select(Recording)))


def test_cutoff_is_retention_days_ago() -> None:
    assert cutoff_for(30, NOW) == datetime(2026, 11, 5, 12, tzinfo=UTC)


async def test_purge_deletes_only_expired_recordings(sm: async_sessionmaker[AsyncSession]) -> None:
    store = store_with_all_objects()
    result = await purge(sm, store, BUCKET, cutoff=cutoff_for(30, NOW))
    assert (result.expired, result.deleted, result.failed) == (2, 2, 0)
    assert result.bytes_freed == 1_000_000
    assert await remaining(sm) == [1_200_000]
    assert list(store.objects) == [(BUCKET, recording_key(USER, INTERVIEW_ID, 1_200_000))]
    again = await purge(sm, store, BUCKET, cutoff=cutoff_for(30, NOW))  # 可重复执行
    assert again.expired == 0


async def test_dry_run_only_counts(sm: async_sessionmaker[AsyncSession]) -> None:
    store = store_with_all_objects()
    result = await purge(sm, store, BUCKET, cutoff=cutoff_for(30, NOW), dry_run=True)
    assert (result.expired, result.deleted) == (2, 0)
    assert len(await remaining(sm)) == 3
    assert len(store.objects) == 3


async def test_row_is_kept_when_the_object_cannot_be_deleted(
    sm: async_sessionmaker[AsyncSession],
) -> None:
    store = store_with_all_objects()
    original = store.delete

    async def flaky(bucket: str, key: str) -> None:
        if key.endswith("000000000.mp3"):
            raise StorageError("对象存储调用失败")
        await original(bucket, key)

    store.delete = flaky  # type: ignore[method-assign]
    result = await purge(sm, store, BUCKET, cutoff=cutoff_for(30, NOW))
    assert (result.deleted, result.failed) == (1, 1)
    assert await remaining(sm) == [0, 1_200_000]
