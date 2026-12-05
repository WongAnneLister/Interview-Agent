// 首页的面试历史（PR-36）：每条记录去哪、按钮叫什么、日期怎么显示、加载更多时怎么合并。纯函数。
import type { components } from "./api/schema";

export type InterviewSummary = components["schemas"]["InterviewSummaryOut"];

/** 面完（含提前结束、报告失败）去报告页；还没面完的去计划页，从那里开始或继续。 */
export function interviewHref(item: Pick<InterviewSummary, "id" | "status">): string {
  const id = encodeURIComponent(item.id);
  const finished = item.status === "completed" || item.status === "aborted" || item.status === "failed";
  return finished ? `/interviews/${id}/report` : `/interviews/${id}/plan`;
}

export function actionLabel(status: InterviewSummary["status"]): string {
  switch (status) {
    case "completed":
    case "aborted":
    case "failed":
      return "看报告";
    case "in_progress":
      return "继续面试";
    default:
      return "开始面试";
  }
}

/** 本地时间的“12月5日 18:30”；不是今年时带上年份。 */
export function formatWhen(iso: string, now: Date = new Date()): string {
  const date = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  const day = `${date.getMonth() + 1}月${date.getDate()}日 ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  return date.getFullYear() === now.getFullYear() ? day : `${date.getFullYear()}年${day}`;
}

/** 加载更多：按 id 去重后接在后面（删除后再翻页，偏移量会让同一条出现两次）。 */
export function mergePage(existing: InterviewSummary[], page: InterviewSummary[]): InterviewSummary[] {
  const seen = new Set(existing.map(item => item.id));
  return [...existing, ...page.filter(item => !seen.has(item.id))];
}
