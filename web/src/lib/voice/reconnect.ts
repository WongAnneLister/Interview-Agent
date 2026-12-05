// 断线后自动重新入房的纯逻辑（PR-39）：要不要重连、多久后再试、还剩几秒。
import { DisconnectReason } from "livekit-client";
import { ApiError } from "../api/errors";

// 与后端 LIVEKIT_RECONNECT_GRACE_S 的默认值一致：断开这么久还没回来，面试官按提前结束处理
export const RECONNECT_GRACE_MS = 60_000;
const FIRST_DELAY_MS = 1_000;
const MAX_DELAY_MS = 8_000;

// 这些断开不是网络问题，重连也没用：
// 自己点了离开、房间已删除（面试结束）、被移出房间、同一身份在别处入房（另开了一个页面）
const FINAL_REASONS = new Set<DisconnectReason>([
  DisconnectReason.CLIENT_INITIATED,
  DisconnectReason.ROOM_DELETED,
  DisconnectReason.PARTICIPANT_REMOVED,
  DisconnectReason.DUPLICATE_IDENTITY,
]);

export function shouldRejoin(reason: DisconnectReason | undefined): boolean {
  return reason === undefined || !FINAL_REASONS.has(reason);
}

// 第 attempt 次（从 0 开始）重试前等多久：1、2、4、8 秒，之后每 8 秒一次
export function rejoinDelayMs(attempt: number): number {
  return Math.min(FIRST_DELAY_MS * 2 ** Math.max(0, attempt), MAX_DELAY_MS);
}

// 从断开那一刻算起还剩几秒（向上取整，不小于 0）
export function secondsLeft(awaySince: number, now: number, graceMs = RECONNECT_GRACE_MS): number {
  return Math.max(0, Math.ceil((graceMs - (now - awaySince)) / 1000));
}

// 下一次重试还来得及吗：等完之后仍在时限内才排下一次
export function canRetry(
  awaySince: number,
  now: number,
  attempt: number,
  graceMs = RECONNECT_GRACE_MS,
): boolean {
  return now - awaySince + rejoinDelayMs(attempt) < graceMs;
}

// 入房接口返回 409：面试已经结束（超时被后台结束），直接去看报告
export function interviewOver(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409;
}
