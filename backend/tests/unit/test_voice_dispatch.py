"""判断房间里面试官在不在（PR-39，C29）。"""

from __future__ import annotations

from livekit.protocol.agent import Job, JobState, JobStatus
from livekit.protocol.agent_dispatch import AgentDispatch, AgentDispatchState
from livekit.protocol.models import ParticipantInfo

from interview.voice.dispatch import AgentPresence, presence_in_room

CANDIDATE = ParticipantInfo(identity="candidate-x", kind=ParticipantInfo.Kind.STANDARD)
AGENT = ParticipantInfo(identity="agent-x", kind=ParticipantInfo.Kind.AGENT)


def dispatch(*statuses: JobStatus) -> AgentDispatch:
    jobs = [Job(state=JobState(status=s)) for s in statuses]
    return AgentDispatch(state=AgentDispatchState(jobs=jobs))


def test_agent_participant_means_present() -> None:
    assert presence_in_room([CANDIDATE, AGENT], []) is AgentPresence.PRESENT


def test_pending_or_running_dispatch_means_present() -> None:
    # 刷新页面时面试官可能还在路上：不重复派发
    assert presence_in_room([CANDIDATE], [dispatch()]) is AgentPresence.PRESENT
    assert presence_in_room([], [dispatch(JobStatus.JS_PENDING)]) is AgentPresence.PRESENT
    assert presence_in_room([], [dispatch(JobStatus.JS_RUNNING)]) is AgentPresence.PRESENT


def test_finished_or_failed_jobs_mean_missing() -> None:
    finished = [dispatch(JobStatus.JS_FAILED), dispatch(JobStatus.JS_SUCCESS)]
    assert presence_in_room([CANDIDATE], finished) is AgentPresence.MISSING
    assert presence_in_room([CANDIDATE], []) is AgentPresence.MISSING
