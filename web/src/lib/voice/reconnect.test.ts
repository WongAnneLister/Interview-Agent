import { DisconnectReason } from "livekit-client";
import { describe, expect, it } from "vitest";
import { ApiError } from "../api/errors";
import {
  RECONNECT_GRACE_MS,
  canRetry,
  interviewOver,
  rejoinDelayMs,
  secondsLeft,
  shouldRejoin,
} from "./reconnect";

describe("shouldRejoin", () => {
  it("rejoins after network drops", () => {
    expect(shouldRejoin(undefined)).toBe(true);
    expect(shouldRejoin(DisconnectReason.UNKNOWN_REASON)).toBe(true);
    expect(shouldRejoin(DisconnectReason.SIGNAL_CLOSE)).toBe(true);
    expect(shouldRejoin(DisconnectReason.JOIN_FAILURE)).toBe(true);
    expect(shouldRejoin(DisconnectReason.SERVER_SHUTDOWN)).toBe(true);
  });

  it("does not rejoin after leaving, room deletion, removal or a second tab", () => {
    expect(shouldRejoin(DisconnectReason.CLIENT_INITIATED)).toBe(false);
    expect(shouldRejoin(DisconnectReason.ROOM_DELETED)).toBe(false);
    expect(shouldRejoin(DisconnectReason.PARTICIPANT_REMOVED)).toBe(false);
    expect(shouldRejoin(DisconnectReason.DUPLICATE_IDENTITY)).toBe(false);
  });
});

describe("rejoin schedule", () => {
  it("backs off 1, 2, 4, 8 seconds and then stays at 8", () => {
    expect([0, 1, 2, 3, 4, 9].map(rejoinDelayMs)).toEqual([1000, 2000, 4000, 8000, 8000, 8000]);
  });

  it("stops retrying once the next attempt would land after the grace period", () => {
    expect(canRetry(0, 0, 0)).toBe(true);
    expect(canRetry(0, 51_000, 5)).toBe(true); // 51 + 8 = 59 秒
    expect(canRetry(0, 52_000, 5)).toBe(false); // 52 + 8 = 60 秒
  });

  it("counts down whole seconds from the moment of disconnect", () => {
    expect(secondsLeft(1000, 1000)).toBe(RECONNECT_GRACE_MS / 1000);
    expect(secondsLeft(0, 59_100)).toBe(1);
    expect(secondsLeft(0, 75_000)).toBe(0);
  });
});

describe("interviewOver", () => {
  it("treats 409 from the join endpoint as an ended interview", () => {
    expect(interviewOver(new ApiError("ended", 409, "conflict"))).toBe(true);
    expect(interviewOver(new ApiError("down", 503, "unavailable"))).toBe(false);
    expect(interviewOver(new Error("network"))).toBe(false);
  });
});
