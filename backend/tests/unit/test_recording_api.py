"""录音接口：按时间排序的分段、短时效签名链接、只能看自己的面试。"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlite_helpers import create_tables
from test_api import error_of, make_settings, open_client
from test_orchestrator import INTERVIEW_ID, RESUME_ID, USER, make_plan, seed

from interview.api.app import create_app
from interview.api.resources import Resources
from interview.db.models import (
    Interview,
    InterviewStyle,
    InterviewType,
    Language,
    Plan,
    Recording,
    Resume,
    User,
)
from interview.db.scope import bind_user
from interview.db.session import make_sessionmaker
from interview.providers.registry import ProviderRegistry
from interview.storage.memory import MemoryObjectStore
from interview.voice.recording import recording_key

OTHER_USER = uuid.UUID("00000000-0000-4000-8000-000000000091")
OTHER_INTERVIEW = uuid.UUID("00000000-0000-4000-8000-000000000092")


def url(interview_id: uuid.UUID) -> str:
    return f"/api/interviews/{interview_id}/recording"


async def add_recording(
    sm: async_sessionmaker[AsyncSession], user_id: uuid.UUID, interview_id: uuid.UUID, start_ms: int
) -> None:
    async with sm() as session:
        bind_user(session.sync_session, user_id)
        session.add(
            Recording(
                interview_id=interview_id,
                user_id=user_id,
                key=recording_key(user_id, interview_id, start_ms),
                start_ms=start_ms,
                duration_ms=60_000,
                size_bytes=360_000,
            )
        )
        await session.commit()


@pytest.fixture
async def setup() -> AsyncIterator[tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]]]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await create_tables(conn, User, Resume, Interview, Plan, Recording)
    sm = make_sessionmaker(engine)
    await seed(sm, make_plan())
    async with sm() as session:  # 另一个用户的面试
        session.add(User(id=OTHER_USER, email="other@example.com"))
        await session.flush()
        bind_user(session.sync_session, OTHER_USER)
        session.add(
            Interview(
                id=OTHER_INTERVIEW,
                user_id=OTHER_USER,
                resume_id=RESUME_ID,
                jd_text="x",
                type=InterviewType.TECHNICAL,
                style=InterviewStyle.GENTLE,
                language=Language.ZH,
                duration_min=20,
            )
        )
        await session.commit()
    settings = make_settings(user=USER)
    resources = Resources(
        settings=settings,
        sessionmaker=sm,
        providers=ProviderRegistry(settings.providers),
        storage=MemoryObjectStore(),
    )
    app = create_app(settings, resource_factory=lambda _s: resources, init_observability=False)
    async with open_client(app) as client:
        yield client, sm
    await engine.dispose()


async def test_segments_come_sorted_with_short_lived_links(
    setup: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, sm = setup
    await add_recording(sm, USER, INTERVIEW_ID, 600_000)  # 续面的第二段
    await add_recording(sm, USER, INTERVIEW_ID, 120)
    before = time.time()
    response = await client.get(url(INTERVIEW_ID))
    assert response.status_code == 200
    body = response.json()
    assert [s["start_ms"] for s in body["segments"]] == [120, 600_000]
    first = urlparse(body["segments"][0]["url"])
    assert first.path.lstrip("/") == recording_key(USER, INTERVIEW_ID, 120)
    expires = int(parse_qs(first.query)["exp"][0])
    assert before + 900 - 5 <= expires <= time.time() + 900  # RECORDING_URL_TTL_S 默认 15 分钟


async def test_no_recording_is_404(
    setup: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, _ = setup
    response = await client.get(url(INTERVIEW_ID))
    assert response.status_code == 404
    assert error_of(response)["code"] == "recording_not_found"


async def test_cannot_get_another_users_recording(
    setup: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, sm = setup
    await add_recording(sm, OTHER_USER, OTHER_INTERVIEW, 0)
    response = await client.get(url(OTHER_INTERVIEW))
    assert response.status_code == 404
    assert "url" not in response.text
