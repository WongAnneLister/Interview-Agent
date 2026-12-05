"use client";

import { useEffect, useRef, useState } from "react";
import { phaseLabels } from "@/lib/labels";
import { buttonDanger, buttonSecondary } from "@/lib/styles";
import { voiceControls, type VoiceActivity, type VoiceCommandName, type VoiceSession } from "@/lib/voice/events";

const activityLabels: Record<VoiceActivity, string> = {
  listening: "在听你说",
  thinking: "面试官正在思考",
  speaking: "面试官正在说话",
  waiting: "慢慢想，想好了直接说",
  paused: "面试已暂停",
};

const link =
  "text-sm text-muted underline-offset-4 hover:text-ink hover:underline cursor-pointer disabled:cursor-not-allowed disabled:text-faint disabled:no-underline";

// 类名写全，Tailwind 才扫描得到
const waves = [
  "motion-safe:animate-sound-wave-1",
  "motion-safe:animate-sound-wave-2",
  "motion-safe:animate-sound-wave-3",
  "motion-safe:animate-sound-wave-4",
];

function time(seconds: number | null) {
  if (seconds === null) return "--:--";
  return `${Math.floor(seconds / 60).toString().padStart(2, "0")}:${(seconds % 60).toString().padStart(2, "0")}`;
}

function Orb({ activity }: { activity: VoiceActivity | null }) {
  if (activity === "speaking") {
    return (
      <div className="flex h-32 items-center justify-center gap-1.5" aria-hidden="true">
        {waves.map((wave) => (
          <span key={wave} className={`h-1.5 w-2 rounded-full bg-accent ${wave}`} />
        ))}
      </div>
    );
  }
  const ring =
    activity === "thinking"
      ? "border-warn motion-safe:animate-pulse-ring"
      : activity === "listening"
        ? "border-accent/40 motion-safe:animate-pulse-ring"
        : "border-line";
  const core =
    activity === "thinking"
      ? "bg-warn"
      : activity === "paused" || activity === null
        ? "bg-faint"
        : "bg-accent";
  return (
    <div className="relative flex size-32 items-center justify-center" aria-hidden="true">
      <span className={`absolute inset-0 rounded-full border ${ring}`} />
      <span className={`size-20 rounded-full ${core} transition-colors`} />
    </div>
  );
}

// 可以直接说出口的口令，跟随面试语言（界面其余文字仍是中文，PR-37）
const spokenHints = {
  zh: "没听清可以直接说“请再说一遍”；想一想时说“我想一下”，说完了可以说“我说完了”。",
  en: "没听清可以直接说 “Could you repeat that?”，没听懂说 “Could you say it more simply?”；想一想时说 “Let me think”，说完了说 “That's all”。",
} as const;

type Props = {
  session: VoiceSession;
  language?: "zh" | "en";
  connected: boolean;
  level: React.ReactNode;
  muted: boolean;
  pending: boolean;
  commandError: string | null;
  onCommand: (name: VoiceCommandName) => void;
  onToggleMute: () => void;
  onLeave: () => void;
};

export function InterviewPanel({
  session,
  language = "zh",
  connected,
  level,
  muted,
  pending,
  commandError,
  onCommand,
  onToggleMute,
  onLeave,
}: Props) {
  const [showCaptions, setShowCaptions] = useState(true);
  const [showQuestion, setShowQuestion] = useState(false);
  const confirmation = useRef<HTMLDialogElement>(null);
  const captions = useRef<HTMLDivElement>(null);
  const enabled = voiceControls(session, connected);
  const paused = session.activity === "paused";

  useEffect(() => {
    const element = captions.current;
    if (element) element.scrollTop = element.scrollHeight;
  }, [session.captions, showCaptions]);

  return (
    <div className="flex flex-col gap-8">
      <div className="flex flex-wrap items-baseline justify-between gap-x-6 gap-y-1 border-b border-line pb-3 text-sm">
        <span className="font-serif text-lg text-ink">
          {session.phase ? phaseLabels[session.phase] : "准备中"}
        </span>
        <span className="flex flex-wrap items-baseline gap-x-4 text-muted">
          <span>
            本阶段 <span className="font-serif text-ink">{time(session.stageRemainingS)}</span>
          </span>
          <span>
            全场剩余 <span className="font-serif text-ink">{time(session.totalRemainingS)}</span>
          </span>
        </span>
      </div>

      <div className="flex flex-col items-center gap-6 text-center">
        <Orb activity={session.activity} />
        <p role="status" className={`font-serif text-2xl ${session.activity === "thinking" ? "text-warn" : "text-ink"}`}>
          {session.activity ? activityLabels[session.activity] : "面试官马上就到"}
        </p>
        <p className="text-sm text-muted">{spokenHints[language]}</p>
        <div className="flex w-full max-w-xs flex-col gap-2">
          {level}
          <span className="text-xs text-faint">{muted ? "你的麦克风已静音" : "你的麦克风"}</span>
        </div>
      </div>

      {showQuestion && session.question && (
        <p className="border-l-2 border-accent pl-3 leading-relaxed text-ink">{session.question.text}</p>
      )}

      {showCaptions && (
        <div
          ref={captions}
          role="log"
          aria-label="实时字幕"
          aria-live="polite"
          className="flex max-h-56 min-h-24 flex-col gap-2 overflow-y-auto overscroll-contain border-y border-line py-3 text-sm"
        >
          {session.captions.length === 0 ? (
            <p className="m-auto text-faint">字幕会显示在这里</p>
          ) : (
            session.captions.map((caption) => (
              <p key={caption.id} className={caption.final ? "text-ink" : "text-muted"}>
                <span className={`mr-2 font-serif ${caption.speaker === "candidate" ? "text-accent" : "text-muted"}`}>
                  {caption.speaker === "candidate" ? "你" : "面试官"}
                </span>
                {caption.text}
              </p>
            ))
          )}
        </div>
      )}

      {commandError && (
        <p role="alert" className="border-l-2 border-danger pl-3 text-sm text-danger-ink">
          {commandError}
        </p>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line pt-4">
        <div className="flex flex-wrap items-center gap-5">
          <button type="button" className={buttonSecondary} onClick={onToggleMute}>
            {muted ? "取消静音" : "静音"}
          </button>
          <button type="button" className={link} disabled={!enabled.repeat || pending} onClick={() => onCommand("repeat")}>
            再说一遍
          </button>
          <button type="button" className={link} disabled={!enabled.skip || pending} onClick={() => onCommand("skip")}>
            跳过这题
          </button>
          <button
            type="button"
            className={link}
            disabled={pending || !(paused ? enabled.resume : enabled.pause)}
            onClick={() => onCommand(paused ? "resume" : "pause")}
          >
            {paused ? "继续面试" : "暂停"}
          </button>
          <label className="flex items-center gap-1.5 text-sm text-muted">
            <input type="checkbox" checked={showCaptions} onChange={(e) => setShowCaptions(e.target.checked)} />
            字幕
          </label>
          <label className="flex items-center gap-1.5 text-sm text-muted">
            <input type="checkbox" checked={showQuestion} onChange={(e) => setShowQuestion(e.target.checked)} />
            显示题目
          </label>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <button type="button" className={link} onClick={onLeave}>
            离开
          </button>
          <button
            type="button"
            className={buttonDanger}
            disabled={!enabled.end || pending}
            onClick={() => confirmation.current?.showModal()}
          >
            结束面试
          </button>
        </div>
      </div>

      <dialog
        ref={confirmation}
        aria-labelledby="voice-end-title"
        className="fixed inset-0 m-auto max-w-md rounded-lg border border-line bg-sheet p-6 text-ink backdrop:bg-ink/30"
      >
        <h2 id="voice-end-title" className="text-xl text-ink">
          现在结束这场面试？
        </h2>
        <p className="mt-2 text-sm text-muted">
          面试官会说几句收尾的话再挂断。后面的题目不会再问，报告只根据已经答过的部分生成。
        </p>
        <div className="mt-6 flex items-center justify-end gap-3">
          <button type="button" className={buttonSecondary} onClick={() => confirmation.current?.close()}>
            再想想
          </button>
          <button
            type="button"
            className={buttonDanger}
            disabled={!enabled.end || pending}
            onClick={() => {
              confirmation.current?.close();
              onCommand("end");
            }}
          >
            结束并生成报告
          </button>
        </div>
      </dialog>
    </div>
  );
}
