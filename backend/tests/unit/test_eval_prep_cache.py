"""评测准备结果缓存：同键只生成一次（含并发），跨评测从磁盘复用，--fresh 时重新生成。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import BaseModel

from evals.prep_cache import PrepCache, cache_key, prompt_fingerprint


class Value(BaseModel):
    n: int


def counter() -> tuple[list[int], Callable[[], Awaitable[Value]]]:
    calls: list[int] = []

    async def create() -> Value:
        calls.append(1)
        await asyncio.sleep(0.01)
        return Value(n=len(calls))

    return calls, create


async def test_concurrent_callers_share_one_generation(tmp_path: Path) -> None:
    cache = PrepCache(tmp_path)
    calls, create = counter()
    first, second = await asyncio.gather(
        cache.get_or_create("plan", "k", Value, create),
        cache.get_or_create("plan", "k", Value, create),
    )
    assert first == second == Value(n=1)
    assert (len(calls), cache.hits, cache.misses) == (1, 1, 1)


async def test_next_run_reads_from_disk_and_fresh_regenerates(tmp_path: Path) -> None:
    calls, create = counter()
    await PrepCache(tmp_path).get_or_create("jd", "k", Value, create)
    again = PrepCache(tmp_path)
    assert await again.get_or_create("jd", "k", Value, create) == Value(n=1)
    assert again.hits == 1 and len(calls) == 1
    fresh = PrepCache(tmp_path, read=False)
    assert await fresh.get_or_create("jd", "k", Value, create) == Value(n=2)
    # 重新生成的结果写回磁盘，下次评测用新的
    assert await PrepCache(tmp_path).get_or_create("jd", "k", Value, create) == Value(n=2)


async def test_unreadable_cache_file_is_regenerated(tmp_path: Path) -> None:
    (tmp_path / "plan-k.json").write_text('{"other": 1}', encoding="utf-8")
    calls, create = counter()
    assert await PrepCache(tmp_path).get_or_create("plan", "k", Value, create) == Value(n=1)
    assert len(calls) == 1


def test_key_changes_with_inputs_and_prompt_content() -> None:
    base = cache_key("jd text", prompt_fingerprint("jd_parse"), "bailian/qwen3.8-max {}")
    assert base == cache_key("jd text", prompt_fingerprint("jd_parse"), "bailian/qwen3.8-max {}")
    assert base != cache_key("jd text!", prompt_fingerprint("jd_parse"), "bailian/qwen3.8-max {}")
    assert base != cache_key("jd text", prompt_fingerprint("jd_parse"), "bailian/qwen3.8-flash {}")
    assert prompt_fingerprint("jd_parse")[0].startswith("jd_parse@")
