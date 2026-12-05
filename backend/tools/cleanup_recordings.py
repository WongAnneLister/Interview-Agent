"""删除超过留存期的面试录音（PR-34）：先删对象存储里的文件，再删 recordings 记录。

用法（需要隧道）：
  make recordings-cleanup            # 按 RECORDING_RETENTION_DAYS（默认 30 天）删除
  make recordings-cleanup args=--dry-run   # 只列出数量，不删除
逐个用户处理（每个用户一个会话，按 user_id 隔离）。对象删除失败的那条记录保留，下次再试；
对象已经不存在也算删除成功。可重复执行。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from interview.config import DEFAULT_ENV_FILE, DatabaseSettings, RecordingSettings, S3Settings
from interview.db.models import Recording, User
from interview.db.scope import bind_user
from interview.db.session import create_engine, make_sessionmaker
from interview.storage.base import ObjectStore, StorageError
from interview.storage.s3 import S3ObjectStore


@dataclass(frozen=True, slots=True)
class PurgeResult:
    expired: int
    deleted: int
    failed: int
    bytes_freed: int


async def purge(
    sessionmaker: async_sessionmaker[AsyncSession],
    store: ObjectStore,
    bucket: str,
    *,
    cutoff: datetime,
    dry_run: bool = False,
) -> PurgeResult:
    """删除 created_at 早于 cutoff 的录音。"""
    expired = deleted = failed = freed = 0
    async with sessionmaker() as session:
        user_ids = list(await session.scalars(select(User.id)))
    for user_id in user_ids:
        async with sessionmaker() as session:
            bind_user(session.sync_session, user_id)
            rows = list(
                await session.scalars(
                    select(Recording).where(
                        Recording.user_id == user_id, Recording.created_at < cutoff
                    )
                )
            )
            expired += len(rows)
            if dry_run:
                continue
            for row in rows:
                try:
                    await store.delete(bucket, row.key)
                except StorageError:
                    failed += 1
                    continue
                await session.delete(row)
                deleted += 1
                freed += row.size_bytes
            await session.commit()
    return PurgeResult(expired=expired, deleted=deleted, failed=failed, bytes_freed=freed)


def cutoff_for(retention_days: int, now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)) - timedelta(days=retention_days)


async def run(dry_run: bool) -> int:
    db = DatabaseSettings(_env_file=DEFAULT_ENV_FILE)  # pyright: ignore[reportCallIssue]
    s3 = S3Settings(_env_file=DEFAULT_ENV_FILE)  # pyright: ignore[reportCallIssue]
    days = RecordingSettings(_env_file=DEFAULT_ENV_FILE).retention_days  # pyright: ignore[reportCallIssue]
    engine = create_engine(db.url.get_secret_value(), db=db)
    try:
        result = await purge(
            make_sessionmaker(engine),
            S3ObjectStore(s3),
            s3.bucket_recordings,
            cutoff=cutoff_for(days),
            dry_run=dry_run,
        )
    finally:
        await engine.dispose()
    if dry_run:
        print(f"超过 {days} 天的录音：{result.expired} 段（未删除）")
        return 0
    print(
        f"超过 {days} 天的录音 {result.expired} 段：删除 {result.deleted} 段，"
        f"释放 {result.bytes_freed / 1_000_000:.1f} MB；失败 {result.failed} 段（下次再试）"
    )
    return 1 if result.failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不删除")
    return asyncio.run(run(parser.parse_args().dry_run))


if __name__ == "__main__":
    sys.exit(main())
