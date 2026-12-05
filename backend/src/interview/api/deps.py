"""路由依赖。

所有业务路由都必须通过 get_current_user_id() 拿当前用户，并用它绑定会话
（db/scope.py 的 user_id 拦截）。
v0 只有一个本地用户，直接返回配置里的 DEFAULT_USER_ID；以后接登录只改这个函数。
routes_without_user() 列出漏掉这个依赖的路由，单元测试会检查它为空。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from interview.api.errors import ServiceUnavailableError
from interview.api.resources import Resources
from interview.config import Settings
from interview.db.models import UsageRole
from interview.providers.base import LLMProvider
from interview.providers.observed import CallContext
from interview.providers.registry import ProviderNotConfigured, ProviderRegistry
from interview.storage.base import ObjectStore

# 不需要用户的路由（健康检查、指标）
PUBLIC_PATHS = frozenset({"/healthz", "/readyz", "/metrics"})


def get_resources(connection: HTTPConnection) -> Resources:
    """HTTPConnection 同时覆盖 HTTP 和 WebSocket：写成 Request 时 WebSocket 路由拿不到它。"""
    resources: Resources = connection.app.state.resources
    return resources


def get_settings(resources: Annotated[Resources, Depends(get_resources)]) -> Settings:
    return resources.settings


def get_current_user_id(settings: Annotated[Settings, Depends(get_settings)]) -> uuid.UUID:
    """当前请求的用户。v0：配置里的 DEFAULT_USER_ID。"""
    user_id = settings.app.default_user_id
    if user_id is None:
        raise ServiceUnavailableError(
            "服务还没有初始化本地用户，请先运行 make seed", code="user_not_configured"
        )
    return user_id


async def get_session(
    resources: Annotated[Resources, Depends(get_resources)],
) -> AsyncIterator[AsyncSession]:
    """每个请求一个会话，由调用方显式 commit；请求结束时关闭（未提交的事务回滚）。"""
    async with resources.sessionmaker() as session:
        yield session


def get_providers(resources: Annotated[Resources, Depends(get_resources)]) -> ProviderRegistry:
    return resources.providers


CurrentUserId = Annotated[uuid.UUID, Depends(get_current_user_id)]
DbSession = Annotated[AsyncSession, Depends(get_session)]
Providers = Annotated[ProviderRegistry, Depends(get_providers)]


def get_storage(resources: Annotated[Resources, Depends(get_resources)]) -> ObjectStore:
    if resources.storage is None:
        raise ServiceUnavailableError("对象存储未配置")
    return resources.storage


def eval_llm(
    providers: ProviderRegistry,
    ctx: CallContext,
    *,
    message: str = "评估模型未配置",
) -> LLMProvider:
    """按调用上下文取评估模型；同一场面试的不同用途用 CallContext.usage_role 区分。"""
    try:
        return providers.llm("llm_eval", ctx)
    except ProviderNotConfigured as exc:
        raise ServiceUnavailableError(message) from exc


def plan_llm(providers: ProviderRegistry, ctx: CallContext) -> LLMProvider:
    """出题计划的模型：配置了 LLM_PLAN_* 用它，否则用评估模型。"""
    try:
        return providers.plan_llm(ctx)
    except ProviderNotConfigured as exc:
        raise ServiceUnavailableError("评估模型未配置，无法生成面试计划") from exc


def get_resume_llm(user_id: CurrentUserId, providers: Providers) -> LLMProvider:
    """简历解析走评估模型，用量记在 resume_parse。"""
    return eval_llm(
        providers,
        CallContext(user_id=user_id, usage_role=UsageRole.RESUME_PARSE),
        message="评估模型未配置，无法解析简历",
    )


def get_jd_llm(user_id: CurrentUserId, providers: Providers) -> LLMProvider:
    """JD 解析走评估模型，按当前用户记录 jd_parse 用量。"""
    return eval_llm(
        providers,
        CallContext(user_id=user_id, usage_role=UsageRole.JD_PARSE),
        message="评估模型未配置，无法解析职位描述",
    )


def _uses(dependant: Dependant, target: object) -> bool:
    return dependant.call is target or any(_uses(d, target) for d in dependant.dependencies)


def routes_without_user(app: FastAPI) -> list[str]:
    """没有（直接或间接）依赖 get_current_user_id 的非公开路由。"""
    missing: list[str] = []
    # include_router 的路由在 FastAPI 0.143 中是惰性挂载；使用有效上下文才能
    # 同时看到完整前缀和 include_router(..., dependencies=...) 继承的依赖。
    for route in iter_route_contexts(app.routes):
        original = route.original_route
        if not isinstance(original, APIRoute | APIWebSocketRoute) or route.path in PUBLIC_PATHS:
            continue
        # WebSocket 路由的有效上下文不带 dependant（0.143），用原路由的
        dependant: Dependant = route.dependant or original.dependant
        if not _uses(dependant, get_current_user_id):
            missing.append(f"{sorted(route.methods or ['WS'])} {route.path}")
    return missing
