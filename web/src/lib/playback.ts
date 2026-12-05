// 报告页的录音回放（PR-35）：时间定位、同步高亮、回答时长、导出 Markdown，都是纯函数。
//
// 时间轴：turns.start_ms 和 recordings.start_ms 都是面试开始后的毫秒数（后端 SessionClock）。
// 一场面试可能有多段录音（断线续面），某一时刻在第 i 段里的位置 = ms - segments[i].start_ms。
// 面试官发言的 start_ms 记的是候选人说完的时刻，比实际开口早 2–5 秒，高亮会提前一点（已知限制）。
import type { components } from "./api/schema";
import { formatOffset, formatScore, groupQuestions } from "./report";

type S = components["schemas"];
export type Segment = Pick<S["RecordingSegmentOut"], "start_ms" | "duration_ms" | "url">;
export type SeekTarget = { index: number; offsetS: number };
type Turn = Pick<S["TranscriptTurnOut"], "id" | "seq" | "role" | "start_ms" | "end_ms" | "question_id" | "text">;

/** 跳到面试时间 ms：落在某段录音里就从那里播；落在段与段之间或第一段之前，从下一段开头播；都在之后返回 null。 */
export function seekTarget(segments: readonly Segment[], ms: number): SeekTarget | null {
  for (const [index, segment] of segments.entries()) {
    const end = segment.start_ms + segment.duration_ms;
    if (ms < segment.start_ms) return { index, offsetS: 0 };
    if (ms < end) return { index, offsetS: (ms - segment.start_ms) / 1000 };
  }
  return null;
}

/** 第 index 段播到 currentTimeS 秒时，对应的面试时间（毫秒）。 */
export function sessionMs(segments: readonly Segment[], index: number, currentTimeS: number): number {
  const segment = segments[index];
  return segment ? segment.start_ms + Math.round(currentTimeS * 1000) : 0;
}

/** 面试时间 ms 时正在说的那一轮：开始时间不晚于 ms 的最后一轮（按 seq）；在第一轮之前返回 null。 */
export function activeTurnId(turns: readonly Turn[], ms: number): string | null {
  let active: string | null = null;
  for (const turn of [...turns].sort((a, b) => a.seq - b.seq)) {
    if (turn.start_ms > ms) break;
    active = turn.id;
  }
  return active;
}

/** 每道题候选人回答的总时长（毫秒）：这道题下候选人各轮 end_ms - start_ms 之和。 */
export function answerDurations(turns: readonly Turn[]): Map<string, number> {
  const result = new Map<string, number>();
  for (const turn of turns) {
    if (turn.role !== "candidate" || !turn.question_id) continue;
    const length = Math.max(0, turn.end_ms - turn.start_ms);
    result.set(turn.question_id, (result.get(turn.question_id) ?? 0) + length);
  }
  return result;
}

export function formatDuration(ms: number): string {
  const total = Math.round(ms / 1000);
  if (total < 60) return `${total} 秒`;
  return `${Math.floor(total / 60)} 分 ${String(total % 60).padStart(2, "0")} 秒`;
}

/** 签名链接在 marginMs 之内过期（或已过期）就该重新获取。 */
export function needsRefresh(expiresAt: string, nowMs: number, marginMs = 60_000): boolean {
  const expires = Date.parse(expiresAt);
  return Number.isNaN(expires) || expires - nowMs <= marginMs;
}

const ROLE = { interviewer: "面试官", candidate: "我" } as const;

/** 报告和转写导出为 Markdown（原话、参考说法照原样输出）。 */
export function reportMarkdown(
  id: string,
  report: S["ReportBody"],
  turns: readonly Turn[] | null,
): string {
  const durations = turns ? answerDurations(turns) : new Map<string, number>();
  const lines: string[] = [`# 面试报告`, "", `编号 ${id}`, "", `**综合得分**：${formatScore(report.overall_score)}`, "", report.overall, ""];
  if (report.top_improvements.length) {
    lines.push("## 最该改进的几点", "", ...report.top_improvements.map((t, i) => `${i + 1}. ${t}`), "");
  }
  lines.push("## 分项能力", "");
  for (const item of report.competencies) {
    lines.push(`### ${item.name}（${formatScore(item.score)}）`, "", item.conclusion, "");
  }
  const { asked, unasked } = groupQuestions(report.questions);
  lines.push("## 逐题回看", "");
  asked.forEach((q, i) => {
    const duration = durations.get(q.question_id);
    lines.push(`### ${i + 1}. ${q.question}`, "", `${q.competency} · ${formatScore(q.score ?? null)}${duration ? ` · 回答 ${formatDuration(duration)}` : ""}`, "");
    lines.push(`**你答了**：${q.summary}`, "");
    const list = (title: string, items: string[] | undefined) => {
      if (items?.length) lines.push(`**${title}**`, "", ...items.map(t => `- ${t}`), "");
    };
    list("答得好的地方", q.strengths);
    list("漏掉或不足", q.missing_points);
    if (q.improved_answer) lines.push("**可以这样答**", "", ...q.improved_answer.split("\n").map(t => `> ${t}`), "");
    if (q.evidence?.length) {
      lines.push("**你的原话**", "", ...q.evidence.map(e => `- [${formatOffset(e.start_ms)}] “${e.quote}”`), "");
    }
  });
  if (unasked.length) lines.push("## 没来得及问的题", "", ...unasked.map(q => `- ${q.question}`), "");
  if (turns?.length) {
    lines.push("## 对话记录", "");
    for (const turn of [...turns].sort((a, b) => a.seq - b.seq)) {
      lines.push(`**${ROLE[turn.role]}** [${formatOffset(turn.start_ms)}]：${turn.text}`, "");
    }
  }
  return `${lines.join("\n").trimEnd()}\n`;
}
