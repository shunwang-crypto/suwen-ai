"use client";

// 今日（UI 重构阶段 4 加厚）：主推卡（next-actions 唯一决策源，保留）+ 今日计划任务卡
// （复用 PlanTodayCard，无活跃计划整块隐藏）+ 主推不是复习时的到期计数条 +
// 最近报告摘要（30 天快照，标明截止日期，拿不到不渲染）。
// 次要推荐 <details> 与页脚「真实学习证据」说明保留。

import Link from "next/link";
import { useEffect, useState } from "react";

import { ErrorBanner } from "@/components/common";
import { TodayPlanSection } from "@/components/plans/today-plan-section";
import { apiJson } from "@/lib/api";
import { MathText } from "@/lib/katex";
import { reasonTextOf } from "@/lib/reason-text";
import type {
  LearningReportResponse,
  NextActionItem,
  NextActionsResponse,
  ReviewTodayResponse,
} from "@/lib/types";

type TodayState =
  | { status: "loading" }
  | { status: "ready"; items: NextActionItem[] }
  | { status: "empty" }
  | { status: "error"; message: string };

const ACTION_LABELS: Record<string, string> = {
  review: "到期复习",
  resume_insight: "继续卡点",
  weak_practice: "薄弱点练习",
  plan_task: "计划任务",
  cold_start: "建立起点",
};

function todayActionHref(item: NextActionItem): string {
  const [path, query] = item.href.split("?", 2);
  const params = new URLSearchParams(query);
  if (item.type === "plan_task") {
    const planId = params.get("plan_id");
    const taskId = params.get("task_id");
    const kbId = params.get("kb");
    if (planId && taskId) {
      const target = new URLSearchParams({ task_id: taskId, from: "/today" });
      if (kbId) {
        target.set("tab", "plan");
        target.set("plan_id", planId);
        return `/courses/${encodeURIComponent(kbId)}?${target}`;
      }
      target.set("id", planId);
      return `/plans?${target}`;
    }
  }
  if (path === "/quiz" || path === "/reviews") {
    params.set("mode", path === "/quiz" ? "quiz" : "review");
    params.set("from", "/today");
    return `/practice/session?${params}`;
  }
  if (path === "/tutor" || path === "/chat") {
    params.set("from", "/today");
    return `${path}?${params}`;
  }
  return item.href;
}

function ArrowIcon() {
  return (
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.6" className="h-4 w-4" aria-hidden>
      <path d="M4 10h12m-4-4 4 4-4 4" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

/** 到期复习计数条：今日到期 N 题 → 专注复习（from=/today）；0 题=复习清零。 */
function ReviewCountStrip() {
  const [dueCount, setDueCount] = useState<number | null>(null);

  useEffect(() => {
    let alive = true;
    void apiJson<ReviewTodayResponse>("/api/reviews/today")
      .then((data) => {
        if (alive) setDueCount(Math.max(data.total_due ?? data.items.length, data.items.length));
      })
      .catch(() => {
        if (alive) setDueCount(null);
      });
    return () => {
      alive = false;
    };
  }, []);

  if (dueCount === null) return null;
  if (dueCount === 0) {
    return (
      <p className="flex items-center gap-2 text-body-sm text-ink-muted">
        <span className="flex h-5 w-5 items-center justify-center rounded-full bg-success-50 text-caption font-bold text-success-600">✓</span>
        复习清零：今天没有到期错题。
      </p>
    );
  }
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-overlay border border-line bg-white px-4 py-3">
      <p className="text-body-sm text-ink-secondary">
        <strong className="text-ink">今日到期 {dueCount} 题</strong>
        <span className="ml-2 text-caption text-ink-muted">优先完成到期内容，帮助巩固记忆</span>
      </p>
      <Link
        href="/practice/session?mode=review&from=%2Ftoday"
        className="inline-flex h-9 items-center gap-1.5 rounded-control bg-ink px-4 text-[13px] font-semibold text-white transition-colors hover:bg-black"
      >
        开始复习
        <ArrowIcon />
      </Link>
    </div>
  );
}

/** 最近学习报告的 30 天摘要：快照不是实时计数，明确标示统计截止日期。 */
function ReportActivitySummary() {
  const [summary, setSummary] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    void apiJson<LearningReportResponse>("/api/reports/learning")
      .then((report) => {
        if (!alive) return;
        const metrics = report.metrics;
        if (!metrics) {
          setSummary(null);
          return;
        }
        const delta =
          metrics.attempt_count_delta > 0
            ? `（较前 30 天 +${metrics.attempt_count_delta}）`
            : metrics.attempt_count_delta < 0
              ? `（较前 30 天 ${metrics.attempt_count_delta}）`
              : "";
        const accuracy =
          metrics.accuracy != null ? ` · 正确率 ${Math.round(metrics.accuracy * 100)}%` : "";
        const through = report.trend.at(-1)?.date;
        const label = through ? `报告截至 ${through}` : "最近学习报告";
        setSummary(`${label} · 30 天作答 ${metrics.attempt_count} 次${delta} · 活跃 ${metrics.active_days}/30 天${accuracy}`);
      })
      .catch(() => {
        if (alive) setSummary(null);
      });
    return () => {
      alive = false;
    };
  }, []);

  if (!summary) return null;
  return <p className="text-center text-caption text-ink-muted">{summary}</p>;
}

export default function TodayPage() {
  const [reloadKey, setReloadKey] = useState(0);
  const [state, setState] = useState<TodayState>({ status: "loading" });

  useEffect(() => {
    let active = true;
    void apiJson<NextActionsResponse>("/api/next-actions")
      .then((data) => {
        if (!active) return;
        setState(data.items.length > 0 ? { status: "ready", items: data.items } : { status: "empty" });
      })
      .catch((reason: unknown) => {
        if (!active) return;
        setState({
          status: "error",
          message: reason instanceof Error ? reason.message : "下一步行动加载失败",
        });
      });
    return () => {
      active = false;
    };
  }, [reloadKey]);

  if (state.status === "loading") {
    return (
      <div className="mx-auto w-full max-w-[1040px] space-y-5 px-5 py-8 sm:px-8 lg:py-12" aria-busy="true">
        <div className="h-[300px] animate-pulse rounded-card border border-line bg-white" />
        <span className="sr-only">正在决定下一步…</span>
      </div>
    );
  }

  if (state.status === "error") {
    return (
      <div className="mx-auto w-full max-w-[1040px] space-y-4 px-5 py-8 sm:px-8 lg:py-12">
        <ErrorBanner message={state.message} onRetry={() => { setState({ status: "loading" }); setReloadKey((key) => key + 1); }} />
        <Link href="/courses" className="inline-flex rounded-control border border-line-strong bg-white px-4 py-2 text-body-sm font-medium text-ink-secondary">先创建一门课程</Link>
      </div>
    );
  }

  if (state.status === "empty") {
    return (
      <div className="mx-auto w-full max-w-[1040px] px-5 py-8 sm:px-8 lg:py-12">
        <section className="rounded-card border border-line bg-white px-7 py-14 text-center">
          <p className="text-caption font-semibold uppercase tracking-[0.12em] text-ink-muted">从你的目标或资料开始</p>
          <h2 className="mt-3 text-[24px] font-semibold tracking-[-0.035em] text-ink">先建立一个学习空间</h2>
          <p className="mx-auto mt-2 max-w-lg text-[13px] leading-6 text-ink-secondary">上传教材、讲义、试卷或作业，围绕资料安排学习；也可以先写下目标，制定起步计划。</p>
          <div className="mt-6 flex flex-wrap items-center justify-center gap-2">
            <Link href="/courses" className="inline-flex h-10 items-center rounded-control bg-ink px-5 text-[13px] font-semibold text-white">上传资料开始</Link>
            <Link href="/plans?create=1&mode=goal_only" className="inline-flex h-10 items-center rounded-control border border-line-strong bg-white px-5 text-[13px] font-semibold text-ink-secondary">暂时没有资料，先制定计划</Link>
          </div>
        </section>
      </div>
    );
  }

  const [primary, ...secondary] = state.items;
  return (
    <div className="mx-auto w-full max-w-[1040px] space-y-6 px-5 py-8 sm:px-8 lg:py-12">
      <header>
        <p className="text-caption font-semibold uppercase tracking-[0.12em] text-ink-muted">基于你的资料与真实学习证据</p>
        <h2 className="mt-2 text-[26px] font-semibold tracking-[-0.04em] text-ink">现在只做这一件事</h2>
      </header>

      <section className="overflow-hidden rounded-card border border-line bg-white shadow-card">
        <div className="p-6 sm:p-8">
          <span className="inline-flex rounded-full bg-brand-50 px-2.5 py-1 text-caption font-semibold text-brand-700">
            {ACTION_LABELS[primary.type] ?? "下一步"}
          </span>
          <h3 className="mt-5 text-[24px] font-semibold leading-9 tracking-[-0.03em] text-ink">
            <MathText text={primary.title} />
          </h3>
          <div className="mt-2 max-w-2xl text-[13px] leading-6 text-ink-secondary">
            <MathText text={reasonTextOf(primary)} />
          </div>
          <Link href={todayActionHref(primary)} className="mt-7 inline-flex h-11 items-center gap-2 rounded-control bg-ink px-5 text-[13px] font-semibold text-white transition-colors hover:bg-black">
            {primary.type === "plan_task" ? "打开学习任务" : "开始这一项"}
            <ArrowIcon />
          </Link>
          {primary.type === "cold_start" && !primary.href.includes("mode=goal_only") && (
            <Link href="/plans?create=1&mode=goal_only" className="mt-4 block w-fit text-body-sm text-ink-secondary underline underline-offset-4">
              暂时没有资料，先制定起步计划
            </Link>
          )}
        </div>

        {secondary.length > 0 && (
          <details className="border-t border-line">
            <summary className="cursor-pointer px-6 py-4 text-body-sm font-medium text-ink-secondary hover:bg-surface-muted sm:px-8">
              其他可做 · {secondary.length} 项
            </summary>
            <ul className="divide-y divide-line border-t border-line">
              {secondary.map((item) => (
                <li key={`${item.type}-${item.href}`}>
                  <Link href={todayActionHref(item)} className="flex items-center gap-4 px-6 py-4 transition-colors hover:bg-surface-muted sm:px-8">
                    <span className="min-w-0 flex-1">
                      <span className="block text-[13px] font-medium text-ink"><MathText text={item.title} singleLine /></span>
                      <span className="mt-1 block truncate text-body-sm text-ink-muted"><MathText text={reasonTextOf(item)} singleLine /></span>
                    </span>
                    <span className="shrink-0 text-body-sm text-brand-700">开始 →</span>
                  </Link>
                </li>
              ))}
            </ul>
          </details>
        )}
      </section>

      {/* The primary next-action owns the current plan task. Rendering the full
          task list here as well would create a duplicate CTA for plan_task. */}
      {primary.type !== "plan_task" && <TodayPlanSection />}

      {primary.type !== "review" && <ReviewCountStrip />}

      <p className="text-center text-caption text-ink-muted">阅读、普通对话、反讲反馈和完成任务不会自动改变掌握度；练习、复习与核验后的真实作答才会形成掌握度证据。</p>
      <ReportActivitySummary />
    </div>
  );
}
