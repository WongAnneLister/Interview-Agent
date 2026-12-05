"use client";

import {
  ConnectionState,
  type DisconnectReason,
  Room,
  RoomEvent,
  Track,
  createLocalAudioTrack,
  type LocalAudioTrack,
  type RemoteTrack,
} from "livekit-client";
import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { createVoiceSession } from "../api/client";
import {
  COMMAND_METHOD,
  EVENTS_TOPIC,
  FINAL_ATTRIBUTE,
  SEGMENT_ATTRIBUTE,
  TRANSCRIPTION_TOPIC,
  captionSpeaker,
  initialVoiceSession,
  parseVoiceEvent,
  reduceVoice,
  type VoiceCommandName,
} from "./events";
import { classifyVoiceError, concreteInputId, failure, type VoiceFailure } from "./media";
import { canRetry, interviewOver, rejoinDelayMs, shouldRejoin } from "./reconnect";

export type VoicePhase =
  | "idle" // 还没开始
  | "checking" // 麦克风自检中（未入房）
  | "joining" // 申请麦克风、取 token、连接房间
  | "connected"
  | "reconnecting" // livekit-client 自己在重连（网络短暂抖动）
  | "rejoining" // 连接已断，按退避重新取 token 入房（PR-39）
  | "left" // 主动离开或被服务端断开
  | "failed";

// 浏览器自带的回声消除、降噪、自动增益（外放时尤其需要回声消除）
const CAPTURE = {
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: true,
} as const;

// 麦克风用具体设备而不是“default”：livekit-client 在系统默认输入变化时会把 default 上的音轨
// 切到新设备（macOS 连续互通会在面试中途把 iPhone 设成默认，PR-30 实测）。发布时它记下的是
// 音轨实际用的设备，所以在发布之前就用具体设备建音轨，之后不会跟着切，也不用重启已发布的音轨
// （上一版发布后再 switchActiveDevice，重启音轨后识别几乎收不到声音，PR-30 实测）。
async function openMicrophone(): Promise<LocalAudioTrack> {
  const track = await createLocalAudioTrack(CAPTURE); // 先拿到权限，设备列表才有名称和分组
  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    const deviceId = concreteInputId(devices);
    if (!deviceId || track.mediaStreamTrack.getSettings().deviceId === deviceId) return track;
    const pinned = await createLocalAudioTrack({ ...CAPTURE, deviceId: { exact: deviceId } });
    track.stop();
    return pinned;
  } catch {
    return track; // 固定失败时继续用默认设备
  }
}

// 断开超过时限还没回来：后台已按提前结束处理，点“重新连接”时接口返回 409 会直接打开报告
const LOST: VoiceFailure = {
  kind: "network",
  message: "网络一直没有恢复，已经断开 60 秒",
  hint: "面试会按提前结束处理，用已有的回答生成报告。网络恢复后点“重新连接”，面试已结束时会直接打开报告。",
  apiError: null,
};

function mediaAvailable(): boolean {
  return typeof navigator !== "undefined" && !!navigator.mediaDevices?.getUserMedia;
}

export function useVoiceRoom(id: string) {
  const [phase, setPhase] = useState<VoicePhase>("idle");
  const [error, setError] = useState<VoiceFailure | null>(null);
  const [mic, setMic] = useState<LocalAudioTrack | null>(null);
  const [canPlayAudio, setCanPlayAudio] = useState(true);
  const [peers, setPeers] = useState(0);
  const [session, dispatch] = useReducer(reduceVoice, initialVoiceSession);
  const [muted, setMuted] = useState(false);
  const [commandError, setCommandError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  // 面试语言（取 token 时一起返回）：英文面试的口令提示用英文
  const [language, setLanguage] = useState<"zh" | "en">("zh");
  const room = useRef<Room | null>(null);
  const micRef = useRef<LocalAudioTrack | null>(null);
  const generation = useRef(0); // 卸载或离开后，进行中的 join 不再改状态
  // 断线重连（PR-39）：断开的时刻、第几次重试、下一次重试的定时器
  const [awaySince, setAwaySince] = useState<number | null>(null);
  const [over, setOver] = useState(false); // 重新入房时发现面试已结束
  const awayRef = useRef<number | null>(null);
  const attempt = useRef(0);
  const retryTimer = useRef<number | null>(null);
  const joinedOnce = useRef(false);
  const joinRef = useRef<(resume?: boolean) => Promise<void>>(async () => {});

  const markAway = useCallback((since: number | null) => {
    awayRef.current = since;
    setAwaySince(since);
    if (since === null) attempt.current = 0;
  }, []);

  const clearRetry = useCallback(() => {
    if (retryTimer.current !== null) window.clearTimeout(retryTimer.current);
    retryTimer.current = null;
  }, []);

  const releaseMic = useCallback(() => {
    micRef.current?.stop();
    micRef.current = null;
    setMic(null);
  }, []);

  const teardown = useCallback(async () => {
    generation.current += 1;
    clearRetry();
    const current = room.current;
    room.current = null;
    micRef.current?.stop();
    micRef.current = null;
    if (current) await current.disconnect();
  }, [clearRetry]);

  useEffect(() => () => void teardown(), [teardown]);

  // 阶段倒计时在本地走，服务端只在阶段变化时校准
  const counting = phase === "connected" && !session.ended;
  useEffect(() => {
    if (!counting) return;
    const timer = window.setInterval(() => dispatch({ type: "tick" }), 1000);
    return () => window.clearInterval(timer);
  }, [counting]);

  const acquireMic = useCallback(async (): Promise<LocalAudioTrack> => {
    if (micRef.current) return micRef.current;
    if (!mediaAvailable()) throw failure("insecure");
    const track = await openMicrophone();
    micRef.current = track;
    setMic(track);
    return track;
  }, []);

  const fail = useCallback(
    (cause: unknown) => {
      const result =
        typeof cause === "object" && cause !== null && "kind" in cause
          ? (cause as VoiceFailure)
          : classifyVoiceError(cause);
      setError(result);
      setPhase("failed");
    },
    [],
  );

  // 连接断了：在时限内按 1、2、4、8 秒退避重新入房；来不及了就停下，让候选人手动重连
  const scheduleRejoin = useCallback(() => {
    clearRetry();
    const now = Date.now();
    const since = awayRef.current ?? now;
    if (!canRetry(since, now, attempt.current)) {
      markAway(null);
      releaseMic();
      setError(LOST);
      setPhase("failed");
      return;
    }
    markAway(since);
    setPhase("rejoining");
    const delay = rejoinDelayMs(attempt.current);
    attempt.current += 1;
    retryTimer.current = window.setTimeout(() => {
      retryTimer.current = null;
      void joinRef.current(true);
    }, delay);
  }, [clearRetry, markAway, releaseMic]);

  // 入房前的麦克风自检：只申请麦克风，不取 token、不建房间（建房会派发面试官）。
  const startCheck = useCallback(async () => {
    setError(null);
    setPhase("checking");
    try {
      await acquireMic();
    } catch (cause) {
      releaseMic();
      fail(cause);
    }
  }, [acquireMic, fail, releaseMic]);

  const stopCheck = useCallback(() => {
    releaseMic();
    setPhase("idle");
  }, [releaseMic]);

  // 必须在点击事件里调用：先拿麦克风，确认可用后再取 token 入房。
  // resume：断线后自动重新入房，保留字幕和阶段，失败时继续退避重试
  const join = useCallback(async (resume = false) => {
    const token = ++generation.current;
    const stale = () => token !== generation.current;
    clearRetry();
    setError(null);
    setCommandError(null);
    setMuted(false);
    if (!resume) {
      markAway(null);
      dispatch({ type: "reset" });
    }
    setPhase(resume ? "rejoining" : "joining");
    let live = false; // 连上之前的断开由下面的 catch 处理
    const next = new Room({ audioCaptureDefaults: CAPTURE });
    next.registerTextStreamHandler(EVENTS_TOPIC, (reader) => {
      void reader.readAll().then((raw) => {
        const event = parseVoiceEvent(raw);
        if (event && !stale()) dispatch({ type: "event", event });
      });
    });
    next.registerTextStreamHandler(TRANSCRIPTION_TOPIC, (reader, sender) => {
      const attributes = reader.info.attributes;
      const segment = attributes?.[SEGMENT_ATTRIBUTE] ?? reader.info.id;
      const speaker = captionSpeaker(sender.identity, attributes, {
        identity: next.localParticipant.identity,
        micTrackSid: next.localParticipant.getTrackPublication(Track.Source.Microphone)?.trackSid,
      });
      void (async () => {
        let text = "";
        try {
          for await (const chunk of reader) {
            text += chunk;
            if (!stale()) dispatch({ type: "caption", caption: { id: segment, speaker, text, final: false } });
          }
        } catch {
          return; // 发送方中途断开：保留已收到的部分
        }
        // 面试官的一段字幕流结束即说完；候选人的中间结果各自成流，看 final 标记
        const final = speaker === "interviewer" || attributes?.[FINAL_ATTRIBUTE] === "true";
        if (!stale()) dispatch({ type: "caption", caption: { id: segment, speaker, text, final } });
      })();
    });
    try {
      const track = await acquireMic();
      const issued = await createVoiceSession(id);
      if (stale()) return;
      setLanguage(issued.language);
      next
        .on(RoomEvent.ConnectionStateChanged, (state) => {
          if (stale()) return;
          if (state === ConnectionState.Connected) {
            markAway(null);
            setPhase("connected");
          } else if (
            state === ConnectionState.Reconnecting ||
            state === ConnectionState.SignalReconnecting
          ) {
            if (awayRef.current === null) markAway(Date.now());
            setPhase("reconnecting");
          }
        })
        .on(RoomEvent.Disconnected, (reason?: DisconnectReason) => {
          if (stale() || !live) return;
          room.current = null;
          releaseMic(); // 断开时 livekit-client 已停掉发布的麦克风音轨，重连时重新打开
          if (shouldRejoin(reason)) scheduleRejoin();
          else {
            markAway(null);
            setPhase("left");
          }
        })
        .on(RoomEvent.AudioPlaybackStatusChanged, () =>
          setCanPlayAudio(next.canPlaybackAudio),
        )
        .on(RoomEvent.ParticipantConnected, () => setPeers(next.remoteParticipants.size))
        .on(RoomEvent.ParticipantDisconnected, () => setPeers(next.remoteParticipants.size))
        .on(RoomEvent.TrackSubscribed, (remote: RemoteTrack) => {
          if (remote.kind !== Track.Kind.Audio) return;
          const element = remote.attach();
          element.hidden = true;
          document.body.appendChild(element);
        })
        .on(RoomEvent.TrackUnsubscribed, (remote: RemoteTrack) => {
          remote.detach().forEach((element) => element.remove());
        });
      room.current = next;
      await next.connect(issued.url, issued.token);
      if (stale()) return;
      await next.localParticipant.publishTrack(track, {
        source: Track.Source.Microphone,
      });
      if (stale()) return;
      live = true;
      joinedOnce.current = true;
      markAway(null);
      setCanPlayAudio(next.canPlaybackAudio);
      setPeers(next.remoteParticipants.size);
      setPhase("connected");
    } catch (cause) {
      if (stale()) return;
      room.current = null;
      await next.disconnect();
      if (joinedOnce.current && interviewOver(cause)) {
        // 后台已经结束这场面试（断开超过时限）：去看报告
        markAway(null);
        releaseMic();
        setOver(true);
        return;
      }
      if (resume) {
        scheduleRejoin();
        return;
      }
      releaseMic();
      fail(cause);
    }
  }, [acquireMic, clearRetry, fail, id, markAway, releaseMic, scheduleRejoin]);

  useEffect(() => {
    joinRef.current = join;
  }, [join]);

  // 控制命令经 RPC 发给面试官（agent）；面试官排队处理，回应会通过事件和语音体现
  const command = useCallback(async (name: VoiceCommandName) => {
    const current = room.current;
    const agent = current
      ? [...current.remoteParticipants.values()].find((participant) => participant.isAgent)
      : undefined;
    if (!current || !agent) {
      setCommandError("面试官还没进入房间，稍后再试。");
      return;
    }
    setPending(true);
    setCommandError(null);
    try {
      await current.localParticipant.performRpc({
        destinationIdentity: agent.identity,
        method: COMMAND_METHOD,
        payload: JSON.stringify({ command: name }),
      });
    } catch {
      setCommandError("操作没有送达，请再试一次。");
    } finally {
      setPending(false);
    }
  }, []);

  const toggleMute = useCallback(async () => {
    const track = micRef.current;
    if (!track) return;
    if (track.isMuted) await track.unmute();
    else await track.mute();
    setMuted(track.isMuted);
  }, []);

  const leave = useCallback(async () => {
    await teardown();
    markAway(null);
    setMic(null);
    setPeers(0);
    setPhase("left");
  }, [markAway, teardown]);

  // 浏览器拦截了自动播放时，由用户再点一次开启声音
  const enableAudio = useCallback(async () => {
    await room.current?.startAudio();
    setCanPlayAudio(room.current?.canPlaybackAudio ?? true);
  }, []);

  return {
    phase,
    error,
    language,
    awaySince,
    over,
    micTrack: mic?.mediaStreamTrack ?? null,
    canPlayAudio,
    peers,
    session,
    muted,
    pending,
    commandError,
    command,
    toggleMute,
    startCheck,
    stopCheck,
    join,
    leave,
    enableAudio,
  };
}
