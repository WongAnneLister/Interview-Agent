import { expect, it } from "vitest";
import { actionLabel, formatWhen, interviewHref, mergePage, type InterviewSummary } from "./interviews";

const item = (id: string, status: InterviewSummary["status"] = "completed") =>
  ({ id, status, job_title: null, type: "technical", language: "en", duration_min: 15, created_at: "2026-12-05T09:30:00Z", started_at: null, overall_score: null }) as InterviewSummary;

it("面完的去报告页，没面完的去计划页", () => {
  expect(interviewHref(item("a", "completed"))).toBe("/interviews/a/report");
  expect(interviewHref(item("a", "aborted"))).toBe("/interviews/a/report");
  expect(interviewHref(item("a", "planned"))).toBe("/interviews/a/plan");
  expect(interviewHref(item("a", "in_progress"))).toBe("/interviews/a/plan");
  expect(actionLabel("in_progress")).toBe("继续面试");
  expect(actionLabel("failed")).toBe("看报告");
  expect(actionLabel("planned")).toBe("开始面试");
});

it("今年的日期不带年份", () => {
  const local = new Date(2026, 11, 5, 18, 30);
  expect(formatWhen(local.toISOString(), new Date(2026, 11, 20))).toBe("12月5日 18:30");
  expect(formatWhen(local.toISOString(), new Date(2027, 0, 2))).toBe("2026年12月5日 18:30");
});

it("加载更多时去掉重复的记录", () => {
  expect(mergePage([item("a"), item("b")], [item("b"), item("c")]).map(i => i.id)).toEqual(["a", "b", "c"]);
});
