"""语音层评测的纯逻辑：行为安排、判定、汇总。"""

from __future__ import annotations

from evals.voice_metrics import (
    BehaviorCheck,
    VoiceSessionResult,
    behavior_for,
    check_backchannel,
    check_barge_in,
    check_quiet,
    percentile,
    render_markdown,
    summarize,
)


def test_schedule_puts_each_behavior_after_the_opening() -> None:
    assert [behavior_for(i) for i in range(1, 8)] == [
        "normal",
        "normal",
        "pause",
        "think",
        "backchannel",
        "barge_in",
        "normal",
    ]


def test_checks() -> None:
    assert not check_quiet("pause", 1.2, 3.0).passed  # 停顿里插进来
    assert check_quiet("pause", None, 3.0).passed
    assert check_quiet("think", 12.0, 10.0).passed
    assert not check_backchannel(0.8).passed  # 一句“嗯”就停了：误打断
    assert check_backchannel(None).passed
    assert check_barge_in(0.9).passed
    assert not check_barge_in(None).passed
    assert not check_barge_in(3.0).passed


def test_summary_and_markdown() -> None:
    done = VoiceSessionResult("en_backend", "average", "a", ended=True, report_ready=True)
    done.e2e_ms = [2000, 3000, 4000]
    done.overlaps = 1
    done.checks = [BehaviorCheck("backchannel", False, "x"), BehaviorCheck("barge_in", True, "y")]
    broken = VoiceSessionResult("en_backend", "non_native", "b", error="worker 没进房间")
    summary = summarize([done, broken])
    assert summary.completion_rate == 0.5
    assert (summary.overlaps, summary.false_interruptions) == (1, 1)
    assert summary.e2e_p50_ms == 3000
    assert (summary.checks_passed, summary.checks_total) == (1, 2)
    assert percentile([], 50) is None and percentile([5], 95) == 5
    md = render_markdown("run", [done, broken], "¥1.00")
    assert "完成率 50%" in md and "误打断 1 次" in md and "worker 没进房间" in md


def test_pause_goes_into_the_quietest_gap_near_the_middle() -> None:
    import numpy as np

    from evals.voice_run import quiet_split

    frame = 480  # 10 毫秒 @ 24 kHz、16 位
    loud = (np.ones(240, dtype="<i2") * 3000).tobytes()
    quiet = bytes(frame)
    pcm = loud * 45 + quiet + loud * 54  # 第 45 帧（45%）是词间空隙
    assert quiet_split(pcm, frame) == 45 * frame
    assert quiet_split(b"", frame) == 0


def test_cap_answer_cuts_at_a_sentence_end() -> None:
    from evals.voice_run import cap_answer

    text = "First point about the queue. " * 20
    capped = cap_answer(text, 100)
    assert len(capped) <= 100 and capped.endswith(".")
    assert cap_answer("short answer.", 100) == "short answer."
