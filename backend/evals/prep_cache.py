"""评测准备结果的缓存：简历解析、JD 解析、面试计划。

评测材料每次都一样，原来每次评测、甚至每一场都重新解析 JD、重新出题：2026-12-05 的英文评测里
这三步占了费用的 38%（findings.md）。现在：

- 存在本机磁盘 evals/cache/（不提交），键是输入的哈希：材料原文、面试设置、相关提示词的
  内容指纹（prompts/loader.py 的 content_hash）、评估模型（厂商、型号、额外参数）。
  改了提示词或换了模型，键自然变了，不会用到旧结果。
- 同一次评测里，同一份材料、同样设置的几场共用一份计划（并发的场次等第一场生成完）。
  各人设面对同一套题，分数之间更好比较。
- `--fresh` 不读磁盘缓存、重新生成（生成后照样写入，同一次评测里仍然共用）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel

from evals.data import EVALS_DIR
from interview.prompts.loader import get_prompt_library

CACHE_DIR = EVALS_DIR / "cache"

log = structlog.get_logger(__name__)


def prompt_fingerprint(*prompt_ids: str) -> list[str]:
    library = get_prompt_library()
    return [f"{i}@{library.get(i).content_hash}" for i in prompt_ids]


def cache_key(*parts: Any) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@dataclass
class PrepCache:
    directory: Path = CACHE_DIR
    read: bool = True  # False = --fresh：不读磁盘，只写
    hits: int = 0
    misses: int = 0
    _memory: dict[str, Any] = field(default_factory=dict[str, Any])
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict[str, asyncio.Lock])

    async def get_or_create[M: BaseModel](
        self, kind: str, key: str, model: type[M], create: Callable[[], Awaitable[M]]
    ) -> M:
        """同一个键只生成一次：先看本次评测的内存，再看磁盘，都没有才调用 create()。"""
        name = f"{kind}-{key}"
        async with self._locks.setdefault(name, asyncio.Lock()):
            if name in self._memory:
                self.hits += 1
                return self._memory[name]
            path = self.directory / f"{name}.json"
            value = self._load(path, model) if self.read else None
            if value is None:
                self.misses += 1
                value = await create()
                self._save(path, value)
            else:
                self.hits += 1
            self._memory[name] = value
            return value

    @staticmethod
    def _load[M: BaseModel](path: Path, model: type[M]) -> M | None:
        if not path.exists():
            return None
        try:
            return model.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError:  # 结构变了（模型字段改过）：当作没有缓存
            log.warning("eval_prep_cache_invalid", file=path.name)
            return None

    def _save(self, path: Path, value: BaseModel) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path.write_text(value.model_dump_json(indent=2), encoding="utf-8")
