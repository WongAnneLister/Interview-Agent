"""删除超过留存期的面试录音（PR-34）：先删对象存储里的文件，再删 recordings 记录。

用法（需要隧道）：
  make recordings-cleanup            # 按 RECORDING_RETENTION_DAYS（默认 30 天）删除
  make recordings-cleanup args=--dry-run   # 只列出数量，不删除
  make recordings-cleanup args=--orphans   # 删除没有 recordings 记录的录音文件（PR-36）
--orphans：删面试时记录先删、文件后删，删文件失败就成了孤儿；写记录失败也会留下孤儿。
只删上传超过 ORPHAN_MIN_AGE 的文件，避免删到正在保存的录音（先上传、后写记录）。
逐个用户处理（每个用户一个会话，按 user_id 隔离）。对象删除失败的那条记录保留，下次再试；
对象已经不存在也算删除成功。可重复执行。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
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


ORPHAN_MIN_AGE = timedelta(hours=1)


async def purge_orphans(
    sessionmaker: async_sessionmaker[AsyncSession],
    store: ObjectStore,
    bucket: str,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> PurgeResult:
    """删除没有 recordings 记录、上传超过 ORPHAN_MIN_AGE 的录音文件。

    key 形如 用户/面试/起点.mp3。
    """
    cutoff = (now or datetime.now(UTC)) - ORPHAN_MIN_AGE
    by_user: dict[uuid.UUID, list[str]] = {}
    for item in await store.list_objects(bucket):
        owner = item.key.split("/", 1)[0]
        try:
            user_id = uuid.UUID(owner)
        except ValueError:
            continue  # 不是录音的 key 格式，不动
        if item.modified < cutoff:
            by_user.setdefault(user_id, []).append(item.key)
    expired = deleted = failed = 0
    for user_id, keys in by_user.items():
        async with sessionmaker() as session:
            bind_user(session.sync_session, user_id)
            known = set(
                await session.scalars(select(Recording.key).where(Recording.user_id == user_id))
            )
        for key in keys:
            if key in known:
                continue
            expired += 1
            if dry_run:
                continue
            try:
                await store.delete(bucket, key)
                deleted += 1
            except StorageError:
                failed += 1
    return PurgeResult(expired=expired, deleted=deleted, failed=failed, bytes_freed=0)


def cutoff_for(retention_days: int, now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)) - timedelta(days=retention_days)


async def run(dry_run: bool, orphans: bool = False) -> int:
    db = DatabaseSettings(_env_file=DEFAULT_ENV_FILE)  # pyright: ignore[reportCallIssue]
    s3 = S3Settings(_env_file=DEFAULT_ENV_FILE)  # pyright: ignore[reportCallIssue]
    days = RecordingSettings(_env_file=DEFAULT_ENV_FILE).retention_days  # pyright: ignore[reportCallIssue]
    engine = create_engine(db.url.get_secret_value(), db=db)
    try:
        sessionmaker, store = make_sessionmaker(engine), S3ObjectStore(s3)
        if orphans:
            result = await purge_orphans(sessionmaker, store, s3.bucket_recordings, dry_run=dry_run)
        else:
            result = await purge(
                sessionmaker, store, s3.bucket_recordings, cutoff=cutoff_for(days), dry_run=dry_run
            )
    finally:
        await engine.dispose()
    if orphans:
        verb = "未删除" if dry_run else f"删除 {result.deleted} 个，失败 {result.failed} 个"
        print(f"没有记录的录音文件 {result.expired} 个（{verb}）")
        return 1 if result.failed else 0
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
    parser.add_argument(
        "--orphans",
        action="store_true",
        help="删除没有 recordings 记录的录音文件（删面试时没删掉的）",
    )
    args = parser.parse_args()
    return asyncio.run(run(args.dry_run, args.orphans))


if __name__ == "__main__":
    sys.exit(main())
