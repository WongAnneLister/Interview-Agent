"use client";

import { forwardRef, useImperativeHandle, useRef, useState } from "react";
import type { components } from "@/lib/api/schema";
import { formatOffset } from "@/lib/report";
import { seekTarget, sessionMs, type SeekTarget } from "@/lib/playback";

type S = components["schemas"];

export type PlayerHandle = {
  /** 跳到面试时间 ms 开始播放（点证据引用、点转写时间时调用）。 */
  play: (ms: number) => void;
};

type Props = {
  recording: S["RecordingOut"];
  /** 播放前确认链接没过期，快过期时换一批新的（签名链接 15 分钟有效）。 */
  fresh: () => Promise<S["RecordingOut"] | null>;
  /** 播放位置（面试时间，毫秒）；停下时为 null。 */
  onTime: (ms: number | null) => void;
};

/**
 * 报告页的录音播放器（PR-35）：一个 <audio> 依次播放各段录音（续面时有多段）。
 * 链接过期导致加载失败时自动换新链接，从原来的位置接着播。
 */
export const RecordingPlayer = forwardRef<PlayerHandle, Props>(function RecordingPlayer(
  { recording, fresh, onTime },
  ref,
) {
  const audio = useRef<HTMLAudioElement>(null);
  const [segments, setSegments] = useState(recording.segments);
  const [index, setIndex] = useState(0);
  const pending = useRef<SeekTarget | null>(null); // 换了段落或链接后，加载完要跳到的位置
  const retried = useRef(false);

  async function start(target: SeekTarget) {
    const latest = await fresh();
    const list = latest?.segments ?? segments;
    if (latest) setSegments(latest.segments);
    const element = audio.current;
    const segment = list[target.index];
    if (!element || !segment) return;
    if (target.index === index && element.src === segment.url && element.readyState > 0) {
      element.currentTime = target.offsetS;
      void element.play().catch(() => undefined);
      return;
    }
    pending.current = target;
    setIndex(target.index);
  }

  useImperativeHandle(ref, () => ({
    play(ms: number) {
      const target = seekTarget(segments, ms);
      if (target) void start(target);
    },
  }));

  function onLoaded() {
    const element = audio.current;
    const target = pending.current;
    retried.current = false;
    if (!element || !target) return;
    pending.current = null;
    element.currentTime = target.offsetS;
    void element.play().catch(() => undefined); // 浏览器拦下自动播放时，用户自己点播放即可
  }

  async function onError() {
    // 多半是签名链接过期（403）：换新链接，从原位置接着播；只重试一次，避免死循环
    const element = audio.current;
    if (retried.current || !element) return;
    retried.current = true;
    pending.current = { index, offsetS: element.currentTime || 0 };
    const latest = await fresh();
    if (latest) setSegments(latest.segments);
  }

  function onEnded() {
    if (index + 1 < segments.length) {
      pending.current = { index: index + 1, offsetS: 0 };
      setIndex(index + 1);
    } else {
      onTime(null);
    }
  }

  const current = segments[index];
  if (!current) return null;
  return (
    <div className="flex flex-col gap-2 print:hidden">
      <audio
        ref={audio}
        className="w-full"
        controls
        preload="metadata"
        src={current.url}
        onLoadedMetadata={onLoaded}
        onError={() => void onError()}
        onEnded={onEnded}
        onTimeUpdate={(event) => onTime(sessionMs(segments, index, event.currentTarget.currentTime))}
        onPause={(event) => {
          if (!event.currentTarget.ended) onTime(sessionMs(segments, index, event.currentTarget.currentTime));
        }}
      />
      {segments.length > 1 && (
        <p className="text-xs text-faint">
          第 {index + 1} / {segments.length} 段录音（从面试第 {formatOffset(current.start_ms)} 开始）
        </p>
      )}
    </div>
  );
});
