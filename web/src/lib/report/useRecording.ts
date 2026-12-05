"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { getRecording } from "../api/client";
import { ApiError, toTransportError } from "../api/errors";
import type { components } from "../api/schema";
import { needsRefresh } from "../playback";

type S = components["schemas"];
type Status = "loading" | "ready" | "none" | "error";

/**
 * 报告页的录音：签名链接 15 分钟过期（RECORDING_URL_TTL_S），播放前快过期就重新获取（PR-35）。
 * 文字面试和关掉录音的面试没有录音（404 recording_not_found），status 为 "none"，页面不显示播放器。
 */
export function useRecording(id: string, enabled: boolean) {
  // 报告就绪后才开始读录音；读之前也算 loading，页面只在 ready 时显示播放器
  const [status, setStatus] = useState<Status>("loading");
  const [recording, setRecording] = useState<S["RecordingOut"] | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const latest = useRef<S["RecordingOut"] | null>(null);

  const fetchRecording = useCallback(
    async (signal?: AbortSignal): Promise<{ value: S["RecordingOut"] | null; status: Status; error: ApiError | null }> => {
      try {
        const value = await getRecording(id, signal);
        latest.current = value;
        return { value, status: "ready", error: null };
      } catch (cause) {
        const failure = toTransportError(cause, signal);
        return failure.status === 404
          ? { value: null, status: "none", error: null }
          : { value: null, status: "error", error: failure };
      }
    },
    [id],
  );

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    let active = true;
    async function load() {
      const result = await fetchRecording(controller.signal);
      if (!active) return;
      setRecording(result.value);
      setStatus(result.status);
      setError(result.error);
    }
    void load();
    return () => {
      active = false;
      controller.abort();
    };
  }, [enabled, fetchRecording]);

  const reload = useCallback(async () => {
    const result = await fetchRecording();
    setRecording(result.value);
    setStatus(result.status);
    setError(result.error);
    return result.value;
  }, [fetchRecording]);

  /** 播放前调用：链接快过期就换一批新的，返回可以用的段落。 */
  const fresh = useCallback(async () => {
    const current = latest.current;
    if (current && !needsRefresh(current.expires_at, Date.now())) return current;
    return reload();
  }, [reload]);

  return { status, recording, error, fresh, reload };
}
