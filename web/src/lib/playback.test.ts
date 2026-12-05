import { describe, expect, it } from "vitest";
import {
  activeTurnId,
  answerDurations,
  formatDuration,
  needsRefresh,
  reportMarkdown,
  seekTarget,
  sessionMs,
} from "./playback";

const SEGMENTS = [
  { start_ms: 500, duration_ms: 60_000, url: "a" },
  { start_ms: 120_000, duration_ms: 30_000, url: "b" }, // 断线续面后的第二段
];

const TURNS = [
  { id: "t1", seq: 1, role: "interviewer" as const, start_ms: 500, end_ms: 500, question_id: null, text: "Hi" },
  { id: "t2", seq: 2, role: "candidate" as const, start_ms: 3_000, end_ms: 9_000, question_id: "q1", text: "I built it" },
  { id: "t3", seq: 3, role: "interviewer" as const, start_ms: 9_000, end_ms: 9_000, question_id: "q1", text: "More?" },
  { id: "t4", seq: 4, role: "candidate" as const, start_ms: 12_000, end_ms: 20_500, question_id: "q1", text: "Yes" },
  { id: "t5", seq: 5, role: "candidate" as const, start_ms: 122_000, end_ms: 125_000, question_id: "q2", text: "No" },
];

describe("seekTarget", () => {
  it("落在录音里就从对应位置播", () => {
    expect(seekTarget(SEGMENTS, 3_000)).toEqual({ index: 0, offsetS: 2.5 });
    expect(seekTarget(SEGMENTS, 125_000)).toEqual({ index: 1, offsetS: 5 });
  });
  it("落在录音开始之前或两段之间，从下一段开头播", () => {
    expect(seekTarget(SEGMENTS, 0)).toEqual({ index: 0, offsetS: 0 });
    expect(seekTarget(SEGMENTS, 90_000)).toEqual({ index: 1, offsetS: 0 });
  });
  it("在所有录音之后返回 null", () => {
    expect(seekTarget(SEGMENTS, 150_000)).toBeNull();
    expect(seekTarget([], 0)).toBeNull();
  });
});

it("播放位置换算成面试时间", () => {
  expect(sessionMs(SEGMENTS, 0, 2.5)).toBe(3_000);
  expect(sessionMs(SEGMENTS, 1, 5)).toBe(125_000);
  expect(sessionMs(SEGMENTS, 5, 1)).toBe(0);
});

it("高亮开始时间不晚于当前时刻的最后一轮，第一轮之前不高亮", () => {
  expect(activeTurnId(TURNS, 100)).toBeNull();
  expect(activeTurnId(TURNS, 3_000)).toBe("t2");
  expect(activeTurnId(TURNS, 10_000)).toBe("t3");
  expect(activeTurnId([...TURNS].reverse(), 13_000)).toBe("t4"); // 不依赖输入顺序
});

it("每道题的回答时长只算候选人", () => {
  const durations = answerDurations(TURNS);
  expect(durations.get("q1")).toBe(14_500);
  expect(durations.get("q2")).toBe(3_000);
  expect(formatDuration(14_500)).toBe("15 秒");
  expect(formatDuration(65_000)).toBe("1 分 05 秒");
});

it("签名链接快过期时重新获取", () => {
  const now = Date.parse("2026-12-05T10:00:00Z");
  expect(needsRefresh("2026-12-05T10:05:00Z", now)).toBe(false);
  expect(needsRefresh("2026-12-05T10:00:30Z", now)).toBe(true);
  expect(needsRefresh("not a date", now)).toBe(true);
});

it("导出 Markdown 包含得分、逐题反馈、原话时间和对话记录", () => {
  const md = reportMarkdown(
    "abc",
    {
      overall_score: 3.5,
      overall: "Good.",
      top_improvements: ["Give numbers"],
      competencies: [{ name: "Backend", weight: 1, score: 3.5, conclusion: "Solid.", evidence: [] }],
      questions: [
        {
          question_id: "q1",
          question: "How?",
          competency: "Backend",
          asked: true,
          score: 4,
          summary: "Built it.",
          strengths: ["Clear"],
          missing_points: ["Metrics"],
          improved_answer: "I built it.\nIt cut latency.",
          evidence: [{ turn_id: "t2", quote: "I built it", start_ms: 3_000, end_ms: 9_000 }],
        },
        { question_id: "q9", question: "Later?", competency: "Backend", asked: false, summary: "", improved_answer: "" },
      ],
      degraded: [],
      disclaimer: "",
    } as never,
    TURNS,
  );
  expect(md).toContain("**综合得分**：3.5 / 5");
  expect(md).toContain("### 1. How?");
  expect(md).toContain("回答 15 秒");
  expect(md).toContain("> I built it.\n> It cut latency.");
  expect(md).toContain("- [00:03] “I built it”");
  expect(md).toContain("## 没来得及问的题");
  expect(md).toContain("**我** [00:03]：I built it");
});
