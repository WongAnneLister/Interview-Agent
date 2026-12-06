"""按说话时长打断面试官（C56）。

LiveKit 的打断要同时满足“说了 min_duration 秒”和“识别出 min_words 个词”。词数取自识别的
中间结果，而 Fun-ASR 的中间结果比实际说话晚 1–2 秒，所以候选人插话后面试官要 2–3 秒才停。

这里在候选人连续说话 after_s 秒后，把会话的 min_words 临时降到 0，候选人停下时恢复。
livekit-agents 1.8.11 的 AgentActivity._interrupt_by_audio_activity 每次 VAD 推理都重读
session.options.interruption，所以降门槛后下一帧就走框架自己的打断路径：先暂停播放，
没说成句约 2 秒后接着说（resume_false_interruption）；开场声明这类不可打断的话不受影响。

应答词（“uh-huh”“嗯嗯”）连同 VAD 判定说完要等的约 0.55 秒静音，一般 1 秒左右就结束，
到不了 after_s。升级 livekit-agents 时要复核上面这个读取方式。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import structlog
from livekit.agents import InterruptionOptions

log = structlog.get_logger(__name__)


class LongSpeechBargeIn:
    def __init__(
        self,
        after_s: float,
        interruption: InterruptionOptions,
        agent_speaking: Callable[[], bool],
    ) -> None:
        self._after_s = after_s
        self._options = interruption
        self._min_words = interruption.get("min_words", 0)
        self._agent_speaking = agent_speaking
        self._timer: asyncio.TimerHandle | None = None

    @property
    def enabled(self) -> bool:
        return self._after_s > 0 and self._min_words > 0

    def user_started(self) -> None:
        """候选人开口（VAD 判定开始说话）。"""
        if not self.enabled or self._timer is not None:
            return
        self._timer = asyncio.get_running_loop().call_later(self._after_s, self._lower)

    def user_stopped(self) -> None:
        """候选人停下（VAD 判定说完）或断线：恢复词数门槛。"""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self.enabled:
            self._options["min_words"] = self._min_words

    def _lower(self) -> None:
        # 面试官这时没在说话也降：候选人还在长段回答时面试官才开口，同样应该马上停
        self._options["min_words"] = 0
        if self._agent_speaking():
            log.info("voice_long_speech_barge_in", after_s=self._after_s)
