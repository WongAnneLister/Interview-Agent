"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { ErrorNotice } from "@/components/ErrorNotice";
import { LoadingNotice } from "@/components/LoadingNotice";
import { deleteInterview, listInterviews } from "@/lib/api/client";
import { ApiError, toTransportError } from "@/lib/api/errors";
import { actionLabel, formatWhen, interviewHref, mergePage, type InterviewSummary } from "@/lib/interviews";
import { interviewStatusLabels, languageLabels, typeLabels } from "@/lib/labels";
import { formatScore } from "@/lib/report";
import { buttonPrimary, buttonSecondary } from "@/lib/styles";

const PAGE = 20;

/** 首页：面试历史（PR-36）。最新的在前，可以加载更多、删除。 */
export default function HistoryPage() {
  const [items, setItems] = useState<InterviewSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [status, setStatus] = useState<"loading" | "ready" | "more">("loading");
  const [error, setError] = useState<ApiError | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    async function load() {
      try {
        const page = await listInterviews(0, PAGE, controller.signal);
        if (!active) return;
        setItems(page.items);
        setTotal(page.total);
        setNextOffset(page.next_offset ?? null);
        setError(null);
      } catch (cause) {
        if (active) setError(toTransportError(cause, controller.signal));
      } finally {
        if (active) setStatus("ready");
      }
    }
    void load();
    return () => {
      active = false;
      controller.abort();
    };
  }, [revision]);

  const loadMore = useCallback(async () => {
    if (nextOffset === null) return;
    setStatus("more");
    try {
      const page = await listInterviews(nextOffset, PAGE);
      setItems((current) => mergePage(current, page.items));
      setTotal(page.total);
      setNextOffset(page.next_offset ?? null);
      setError(null);
    } catch (cause) {
      setError(toTransportError(cause));
    } finally {
      setStatus("ready");
    }
  }, [nextOffset]);

  async function remove(item: InterviewSummary) {
    const name = item.job_title || "这场面试";
    const confirmed = window.confirm(
      `删除「${name}」（${formatWhen(item.created_at)}）？\n对话记录、报告和录音都会一起删除，不能恢复。`,
    );
    if (!confirmed) return;
    setDeleting(item.id);
    try {
      await deleteInterview(item.id);
      setItems((current) => current.filter((other) => other.id !== item.id));
      setTotal((value) => Math.max(0, value - 1));
      setNextOffset((value) => (value === null ? null : Math.max(0, value - 1)));
      setError(null);
    } catch (cause) {
      setError(toTransportError(cause));
    } finally {
      setDeleting(null);
    }
  }

  return (
    <div className="flex min-w-0 flex-col gap-10">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="flex flex-col gap-2">
          <h1 className="text-[32px] leading-tight text-ink sm:text-[38px]">面试记录</h1>
          <p className="text-muted">{status === "loading" ? "正在读取…" : `一共 ${total} 场`}</p>
        </div>
        <Link className={buttonPrimary} href="/new">
          新建面试
        </Link>
      </header>

      <ErrorNotice error={error} onRetry={() => setRevision((value) => value + 1)} />

      {status === "loading" ? (
        <LoadingNotice message="正在读取面试记录" />
      ) : items.length === 0 && !error ? (
        <section className="flex flex-col items-start gap-3 border-l-2 border-line pl-4">
          <h2 className="text-xl text-ink">还没有面试记录</h2>
          <p className="text-sm text-muted">上传简历、贴上目标岗位，几分钟就能开始第一场模拟面试。</p>
          <Link className={buttonPrimary} href="/new">
            开始第一场
          </Link>
        </section>
      ) : (
        <ol className="flex flex-col">
          {items.map((item) => (
            <li
              key={item.id}
              className="grid grid-cols-1 gap-3 border-t border-line py-5 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center sm:gap-6"
            >
              <div className="flex min-w-0 flex-col gap-1">
                <Link
                  href={interviewHref(item)}
                  className="truncate font-serif text-lg text-ink underline-offset-4 hover:underline"
                >
                  {item.job_title || "未命名职位"}
                </Link>
                <p className="flex flex-wrap gap-x-3 gap-y-1 text-sm text-muted">
                  <span>{formatWhen(item.created_at)}</span>
                  <span>{typeLabels[item.type]}</span>
                  <span>{languageLabels[item.language]}</span>
                  <span>{item.duration_min} 分钟</span>
                  <span className={item.status === "failed" ? "text-danger" : ""}>
                    {interviewStatusLabels[item.status]}
                  </span>
                </p>
              </div>
              <div className="flex items-center gap-4 sm:justify-end">
                <span className="font-serif text-xl text-ink">
                  {item.overall_score === null || item.overall_score === undefined ? "—" : formatScore(item.overall_score)}
                </span>
                <Link className={buttonSecondary} href={interviewHref(item)}>
                  {actionLabel(item.status)}
                </Link>
                <button
                  type="button"
                  className="cursor-pointer text-sm text-muted underline-offset-4 hover:text-danger hover:underline disabled:cursor-wait disabled:opacity-50"
                  disabled={deleting !== null}
                  onClick={() => void remove(item)}
                >
                  {deleting === item.id ? "正在删除…" : "删除"}
                </button>
              </div>
            </li>
          ))}
        </ol>
      )}

      {nextOffset !== null && status !== "loading" && (
        <button
          type="button"
          className={`${buttonSecondary} self-start`}
          disabled={status === "more"}
          onClick={() => void loadMore()}
        >
          {status === "more" ? "正在加载…" : "加载更多"}
        </button>
      )}
    </div>
  );
}
