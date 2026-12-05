"""重新入房时补派发面试官（PR-39，C29）。

入房 token 里的 RoomAgentDispatch 只在房间由这个 token 新建时生效。房间还在、但面试官
进程已经退出（崩溃、重启 worker）时，候选人重新入房就等不到面试官。签发 token 前先看一眼：

- 房间不存在：什么都不做，token 建房时自然派发；
- 房间里有面试官，或已有派发还在排队 / 运行：什么都不做（避免刷新页面时派出两个面试官）；
- 否则用 AgentDispatchService 显式派发一次，agent_name 和 metadata 与 token 里的相同。

这一步失败（LiveKit 不可达、超时）只记警告，仍返回 token：最坏情况与没有这一步时相同。
"""

from __future__ import annotations

import asyncio
import enum
from typing import Protocol

import aiohttp
import structlog
from livekit.api import LiveKitAPI
from livekit.protocol.agent import JobStatus
from livekit.protocol.agent_dispatch import AgentDispatch, CreateAgentDispatchRequest
from livekit.protocol.models import ParticipantInfo
from livekit.protocol.room import ListParticipantsRequest, ListRoomsRequest

from interview.config import LiveKitSettings

log = structlog.get_logger(__name__)

# 查询加派发的总时限：入房按钮不能因为它卡太久
ENSURE_TIMEOUT_S = 3.0
LIVE_JOB_STATUSES = frozenset({JobStatus.JS_PENDING, JobStatus.JS_RUNNING})


class AgentPresence(enum.StrEnum):
    NO_ROOM = "no_room"
    PRESENT = "present"
    MISSING = "missing"


def presence_in_room(
    participants: list[ParticipantInfo], dispatches: list[AgentDispatch]
) -> AgentPresence:
    """房间存在时：有 agent 参与者，或有还没分配 / 还在排队 / 正在运行的派发，都算面试官在。"""
    if any(p.kind == ParticipantInfo.Kind.AGENT for p in participants):
        return AgentPresence.PRESENT
    for item in dispatches:
        jobs = item.state.jobs
        if not jobs or any(job.state.status in LIVE_JOB_STATUSES for job in jobs):
            return AgentPresence.PRESENT
    return AgentPresence.MISSING


class VoiceRooms(Protocol):
    async def agent_presence(self, room: str) -> AgentPresence: ...

    async def dispatch(self, room: str, *, agent_name: str, metadata: str) -> None: ...


class LiveKitRooms:
    """用 LiveKit 服务端接口查询房间和派发；每次调用新建一个短连接。"""

    def __init__(self, settings: LiveKitSettings) -> None:
        self._settings = settings

    def _api(self) -> LiveKitAPI:
        return LiveKitAPI(
            self._settings.url,
            self._settings.api_key.get_secret_value(),
            self._settings.api_secret.get_secret_value(),
            timeout=aiohttp.ClientTimeout(total=ENSURE_TIMEOUT_S),
            failover=False,
        )

    async def agent_presence(self, room: str) -> AgentPresence:
        async with self._api() as api:
            rooms = await api.room.list_rooms(ListRoomsRequest(names=[room]))
            if not rooms.rooms:
                return AgentPresence.NO_ROOM
            people = await api.room.list_participants(ListParticipantsRequest(room=room))
            dispatches = await api.agent_dispatch.list_dispatch(room)
            return presence_in_room(list(people.participants), dispatches)

    async def dispatch(self, room: str, *, agent_name: str, metadata: str) -> None:
        async with self._api() as api:
            await api.agent_dispatch.create_dispatch(
                CreateAgentDispatchRequest(agent_name=agent_name, room=room, metadata=metadata)
            )


async def ensure_agent(
    rooms: VoiceRooms, *, room: str, agent_name: str, metadata: str, interview_id: str
) -> AgentPresence | None:
    """房间在但没有面试官时补派发；返回查到的状态，出错时返回 None。"""
    try:
        async with asyncio.timeout(ENSURE_TIMEOUT_S):
            presence = await rooms.agent_presence(room)
            if presence is AgentPresence.MISSING:
                await rooms.dispatch(room, agent_name=agent_name, metadata=metadata)
                log.info("voice_agent_redispatched", interview_id=interview_id, room=room)
            return presence
    except Exception as exc:
        log.warning(
            "voice_agent_check_failed",
            interview_id=interview_id,
            room=room,
            error=type(exc).__name__,
        )
        return None
