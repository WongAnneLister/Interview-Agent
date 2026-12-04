import type { components } from "../api/schema";

// 协议见 backend/src/interview/voice/events.py
export type VoiceServerMessage = components["schemas"]["VoiceServerMessage"];
export type VoiceActivity = components["schemas"]["VoiceStateEvent"]["value"];
export type VoiceCommandName = components["schemas"]["VoiceCommand"]["command"];
type Phase = components["schemas"]["Phase"];

export const EVENTS_TOPIC = "interview.events";
export const COMMAND_METHOD = "interview.command";
// LiveKit Agents 自带的转写文本流：候选人的识别结果和面试官的字幕（与播放同步）
export const TRANSCRIPTION_TOPIC = "lk.transcription";
export const SEGMENT_ATTRIBUTE = "lk.segment_id";
export const FINAL_ATTRIBUTE = "lk.transcription_final";
export const TRACK_ATTRIBUTE = "lk.transcribed_track_id";

const MAX_CAPTIONS = 40;

export type Caption = {
  id: string; // 转写分段 id：同一段的中间结果和最终结果互相替换
  speaker: "interviewer" | "candidate";
  text: string;
  final: boolean;
};

export type VoiceSession = {
  activity: VoiceActivity | null;
  phase: Phase | null;
  stageRemainingS: number | null;
  totalRemainingS: number | null;
  question: { id: string; text: string } | null;
  captions: Caption[];
  ended: boolean;
};

export const initialVoiceSession: VoiceSession = {
  activity: null,
  phase: null,
  stageRemainingS: null,
  totalRemainingS: null,
  question: null,
  captions: [],
  ended: false,
};

export type VoiceAction =
  | { type: "event"; event: VoiceServerMessage }
  | { type: "caption"; caption: Caption }
  | { type: "tick" }
  | { type: "reset" };

export function reduceVoice(state: VoiceSession, action: VoiceAction): VoiceSession {
  switch (action.type) {
    case "reset":
      return initialVoiceSession;
    case "caption": {
      const { caption } = action;
      const index = state.captions.findIndex((item) => item.id === caption.id);
      if (index >= 0) {
        const captions = [...state.captions];
        captions[index] = caption;
        return { ...state, captions };
      }
      if (!caption.text.trim()) return state;
      return { ...state, captions: [...state.captions, caption].slice(-MAX_CAPTIONS) };
    }
    case "tick": {
      // 和服务端一致：暂停、收尾和结束后不计时
      const frozen =
        state.ended ||
        state.activity === null ||
        state.activity === "paused" ||
        state.phase === "closing" ||
        state.phase === "ended";
      if (frozen) return state;
      const decrement = (value: number | null) => (value === null ? null : Math.max(0, value - 1));
      return {
        ...state,
        stageRemainingS: decrement(state.stageRemainingS),
        totalRemainingS: decrement(state.totalRemainingS),
      };
    }
    case "event": {
      const { event } = action;
      switch (event.type) {
        case "state":
          return { ...state, activity: event.value };
        case "stage":
          return {
            ...state,
            phase: event.phase,
            stageRemainingS: event.remaining_s,
            totalRemainingS: event.total_remaining_s,
          };
        case "question":
          return {
            ...state,
            question:
              event.question_id && event.text ? { id: event.question_id, text: event.text } : null,
          };
        case "ended":
          return { ...state, ended: true };
      }
    }
  }
}

const activities: string[] = ["listening", "thinking", "speaking", "waiting", "paused"];
const phases: string[] = [
  "opening",
  "self_intro",
  "resume_deep_dive",
  "technical",
  "behavioral",
  "candidate_questions",
  "closing",
  "ended",
];
const isText = (value: unknown) => typeof value === "string" || value === null;
const isCount = (value: unknown) => typeof value === "number" && Number.isInteger(value) && value >= 0;

export function parseVoiceEvent(raw: string): VoiceServerMessage | null {
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const message = value as Record<string, unknown>;
  switch (message.type) {
    case "state":
      return activities.includes(message.value as string) ? (message as VoiceServerMessage) : null;
    case "stage":
      return phases.includes(message.phase as string) &&
        isCount(message.remaining_s) &&
        isCount(message.total_remaining_s)
        ? (message as VoiceServerMessage)
        : null;
    case "question":
      return isText(message.question_id) && isText(message.text)
        ? (message as VoiceServerMessage)
        : null;
    case "ended":
      return { type: "ended" };
    default:
      return null;
  }
}

/** 一条转写文本流是谁说的：发送者是自己，或转写的是自己的麦克风音轨。 */
export function captionSpeaker(
  sender: string,
  attributes: Record<string, string> | undefined,
  local: { identity: string; micTrackSid: string | undefined },
): Caption["speaker"] {
  const track = attributes?.[TRACK_ATTRIBUTE];
  const own = sender === local.identity || (!!track && track === local.micTrackSid);
  return own ? "candidate" : "interviewer";
}

export function voiceControls(session: VoiceSession, connected: boolean) {
  const live = connected && !session.ended && session.activity !== null;
  const paused = live && session.activity === "paused";
  const asking =
    live && !paused && session.phase !== "closing" && session.phase !== "ended";
  return {
    repeat: asking,
    skip: asking && session.question !== null,
    pause: asking,
    resume: paused,
    end: live && session.phase !== "closing" && session.phase !== "ended",
  };
}
