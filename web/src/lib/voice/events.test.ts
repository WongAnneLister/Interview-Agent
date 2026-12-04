import { describe, expect, it } from "vitest";
import {
  captionSpeaker,
  initialVoiceSession,
  parseVoiceEvent,
  reduceVoice,
  voiceControls,
  type VoiceAction,
  type VoiceSession,
} from "./events";

function run(...actions: VoiceAction[]): VoiceSession {
  return actions.reduce(reduceVoice, initialVoiceSession);
}

const stage: VoiceAction = {
  type: "event",
  event: { type: "stage", phase: "technical", remaining_s: 120, total_remaining_s: 600 },
};
const listening: VoiceAction = { type: "event", event: { type: "state", value: "listening" } };
const tick: VoiceAction = { type: "tick" };

describe("reduceVoice", () => {
  it("tracks stage, state and question", () => {
    const state = run(stage, listening, {
      type: "event",
      event: { type: "question", question_id: "q2", text: "讲讲缓存。" },
    });
    expect(state).toMatchObject({
      phase: "technical",
      stageRemainingS: 120,
      totalRemainingS: 600,
      activity: "listening",
      question: { id: "q2", text: "讲讲缓存。" },
    });
    const cleared = reduceVoice(state, {
      type: "event",
      event: { type: "question", question_id: null, text: null },
    });
    expect(cleared.question).toBeNull();
  });

  it("counts down locally but not while paused or before the first state", () => {
    expect(run(stage, tick).stageRemainingS).toBe(120);
    expect(run(stage, listening, tick, tick)).toMatchObject({
      stageRemainingS: 118,
      totalRemainingS: 598,
    });
    const paused = run(stage, { type: "event", event: { type: "state", value: "paused" } }, tick);
    expect(paused.stageRemainingS).toBe(120);
  });

  it("replaces captions of the same segment and keeps the latest ones", () => {
    const interim: VoiceAction = {
      type: "caption",
      caption: { id: "s1", speaker: "candidate", text: "我做过", final: false },
    };
    const final: VoiceAction = {
      type: "caption",
      caption: { id: "s1", speaker: "candidate", text: "我做过支付系统。", final: true },
    };
    expect(run(interim, final).captions).toEqual([
      { id: "s1", speaker: "candidate", text: "我做过支付系统。", final: true },
    ]);
    const many = Array.from({ length: 45 }, (_, i): VoiceAction => ({
      type: "caption",
      caption: { id: `s${i}`, speaker: "interviewer", text: `第 ${i} 句`, final: true },
    }));
    const captions = run(...many).captions;
    expect(captions).toHaveLength(40);
    expect(captions[0]?.id).toBe("s5");
    // 空白的新分段不占位置
    expect(run({ ...interim, caption: { ...interim.caption, text: " " } }).captions).toEqual([]);
  });

  it("marks the interview ended and resets on rejoin", () => {
    const ended = run(stage, listening, { type: "event", event: { type: "ended" } });
    expect(ended.ended).toBe(true);
    expect(reduceVoice(ended, tick).stageRemainingS).toBe(120);
    expect(reduceVoice(ended, { type: "reset" })).toEqual(initialVoiceSession);
  });
});

describe("parseVoiceEvent", () => {
  it("accepts well-formed events", () => {
    expect(parseVoiceEvent('{"type":"state","value":"waiting"}')).toEqual({
      type: "state",
      value: "waiting",
    });
    expect(
      parseVoiceEvent('{"type":"stage","phase":"closing","remaining_s":0,"total_remaining_s":30}'),
    ).not.toBeNull();
    expect(parseVoiceEvent('{"type":"question","question_id":null,"text":null}')).not.toBeNull();
    expect(parseVoiceEvent('{"type":"ended"}')).toEqual({ type: "ended" });
  });

  it("rejects anything else", () => {
    for (const raw of [
      "not json",
      "[]",
      '{"type":"state","value":"dancing"}',
      '{"type":"stage","phase":"technical","remaining_s":-1,"total_remaining_s":3}',
      '{"type":"question","question_id":2,"text":"x"}',
      '{"type":"interviewer_delta","text":"x"}',
    ]) {
      expect(parseVoiceEvent(raw)).toBeNull();
    }
  });
});

describe("captionSpeaker", () => {
  const local = { identity: "candidate-1", micTrackSid: "TR_mic" };
  it("tells the candidate from the interviewer", () => {
    expect(captionSpeaker("candidate-1", undefined, local)).toBe("candidate");
    // 框架代候选人发的转写：发送者是面试官，但转写的是候选人的麦克风
    expect(captionSpeaker("agent-1", { "lk.transcribed_track_id": "TR_mic" }, local)).toBe("candidate");
    expect(captionSpeaker("agent-1", { "lk.transcribed_track_id": "TR_tts" }, local)).toBe("interviewer");
    expect(captionSpeaker("agent-1", undefined, { ...local, micTrackSid: undefined })).toBe("interviewer");
  });
});

describe("voiceControls", () => {
  it("enables commands by activity and phase", () => {
    const asking = run(stage, listening, {
      type: "event",
      event: { type: "question", question_id: "q1", text: "题目" },
    });
    expect(voiceControls(asking, true)).toEqual({
      repeat: true,
      skip: true,
      pause: true,
      resume: false,
      end: true,
    });
    expect(voiceControls(asking, false).end).toBe(false); // 网络重连中
    const paused = reduceVoice(asking, { type: "event", event: { type: "state", value: "paused" } });
    expect(voiceControls(paused, true)).toMatchObject({ pause: false, resume: true, skip: false, end: true });
    const closing = reduceVoice(asking, {
      type: "event",
      event: { type: "stage", phase: "closing", remaining_s: 30, total_remaining_s: 30 },
    });
    expect(Object.values(voiceControls(closing, true)).some(Boolean)).toBe(false);
    expect(Object.values(voiceControls(initialVoiceSession, true)).some(Boolean)).toBe(false);
  });
});
