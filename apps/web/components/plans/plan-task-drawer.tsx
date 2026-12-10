"use client";

import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { KcExplanationPanel } from "@/components/kb/kc-explanation-panel";
import { ApiError, apiJson } from "@/lib/api";
import { MathText } from "@/lib/katex";
import type { KbKcGraphResponse } from "@/lib/kc-graph-layout";
import { safeInternalPath } from "@/lib/safe-internal-path";
import type { ChunkContextOut, PlanResource, PlanTask, PlanToggleResult } from "@/lib/types";
import { useApiResource } from "@/lib/use-api-resource";

export interface PlanTaskLocation {
  task: PlanTask;
  stageName: string;
  day: number;
  planId?: string;
  planKbId?: string | null;
  readOnly?: boolean;
}

function resourceHref(resource: PlanResource, from: string): string | null {
  if (resource.url) return resource.url;
  if (resource.kb_id) return `/courses/${encodeURIComponent(resource.kb_id)}?tab=materials&from=${from}`;
  return null;
}

function TaskMaterial({ kbId, chunkId, href }: { kbId: string; chunkId: string; href: string }) {
  const { data, loading } = useApiResource<ChunkContextOut>(`/api/kb/${kbId}/chunks/${chunkId}/context?window=0`);
  if (loading) return <p className="mt-2">正在读取资料…</p>;
  if (!data) return <div className="mt-2 space-y-2"><p>这段原文暂时无法打开。</p><ActionLink href={href}>打开课程资料</ActionLink></div>;
  return <div className="mt-2 whitespace-pre-wrap leading-6"><MathText text={data.chunk.text} /></div>;
}

function normalizeTopic(label: string): string {
  return label.normalize("NFKC").trim().toLowerCase();
}

function TaskExplanation({ kbId, topic, sourceHeading, from }: {
  kbId: string;
  topic: string;
  sourceHeading?: string;
  from: string;
}) {
  const { data, loading, error } = useApiResource<KbKcGraphResponse>(`/api/kb/${kbId}/kc-graph`);
  if (loading) return <p>正在查找讲解…</p>;
  const topicKey = normalizeTopic(topic);
  const keys = new Set([topicKey, topicKey.split(":", 1)[0].trim(), normalizeTopic(sourceHeading ?? "")]);
  for (const key of keys) {
    const matches = data?.nodes.filter((node) => normalizeTopic(node.kc_name) === key) ?? [];
    if (matches.length === 1) return <KcExplanationPanel kbId={kbId} kcId={matches[0].kc_id} />;
  }

  const question = `请根据这门课的资料讲解「${topic}」，给一个例子和一道自测题，并标出原文出处。`;
  return (
    <div className="space-y-2">
      <p>{error ? "暂时无法读取知识点讲解。" : "这个主题没有单独的知识点讲解。"}</p>
      <ActionLink href={`/chat?kb=${encodeURIComponent(kbId)}&q=${encodeURIComponent(question)}&from=${from}`}>在课程对话中讲解</ActionLink>
    </div>
  );
}

const ACTION_CLASS = "inline-flex min-h-9 items-center justify-center rounded-control border border-brand-200 bg-brand-50 px-3 text-body-sm font-medium text-brand-700 transition-colors hover:bg-brand-100";

function ActionLink({ href, children, external = false }: { href: string; children: ReactNode; external?: boolean }) {
  return external ? (
    <a href={href} target="_blank" rel="noreferrer" className={ACTION_CLASS}>{children}</a>
  ) : (
    <Link href={href} className={ACTION_CLASS}>{children}</Link>
  );
}

export function PlanTaskDrawer({
  location,
  onClose,
  onCompleted,
}: {
  location: PlanTaskLocation;
  onClose: () => void;
  onCompleted?: (result: PlanToggleResult) => void;
}) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const { task, stageName, day, planId, planKbId, readOnly = false } = location;
  const [completing, setCompleting] = useState(false);
  const [completionError, setCompletionError] = useState<string | null>(null);
  const [locallyDone, setLocallyDone] = useState(task.status === "done");
  const [explanationTaskId, setExplanationTaskId] = useState<string | null>(null);
  const [materialTaskId, setMaterialTaskId] = useState<string | null>(null);
  /* eslint-disable react-hooks/set-state-in-effect -- task status is an external parent-owned snapshot. */
  useEffect(() => {
    setLocallyDone(task.status === "done");
  }, [task.status, task.task_id]);
  /* eslint-enable react-hooks/set-state-in-effect */
  const resource = task.resource ?? null;
  const kbId = resource?.kb_id ?? planKbId ?? null;
  const topic = task.kc_names?.[0] ?? task.title;
  const count = task.practice_count && task.practice_count >= 1 && task.practice_count <= 20 ? task.practice_count : 3;
  const difficulty = task.difficulty && ["easy", "mid", "hard"].includes(task.difficulty) ? task.difficulty : "mid";
  const attribution = !readOnly && planId && task.task_id
    ? `&plan_id=${encodeURIComponent(planId)}&task_id=${encodeURIComponent(task.task_id)}`
    : "";
  const pathname = safeInternalPath(usePathname(), "/plans");
  const searchParams = useSearchParams();
  const originParams = new URLSearchParams(searchParams?.toString());
  if (planId && pathname.startsWith("/courses/") && originParams.get("tab") === "plan") {
    originParams.set("plan_id", planId);
    originParams.set("task_id", task.task_id);
  } else if (planId && pathname === "/plans") {
    originParams.set("id", planId);
    originParams.set("task_id", task.task_id);
  }
  const originQuery = originParams.toString();
  const focusFrom = encodeURIComponent(originQuery ? `${pathname}?${originQuery}` : pathname);
  const quizHref = `/practice/session?mode=quiz&from=${focusFrom}&topic=${encodeURIComponent(topic)}${kbId ? `&kb=${encodeURIComponent(kbId)}` : ""}&count=${count}&difficulty=${encodeURIComponent(difficulty)}${attribution}`;
  const tutorHref = `/tutor?from=${focusFrom}${kbId ? `&kb=${encodeURIComponent(kbId)}` : ""}${attribution}`;
  const reviewHref = `/practice/session?mode=review&from=${focusFrom}${attribution}`;
  const resourceUrl = resource ? resourceHref(resource, focusFrom) : null;
  const materialChunkId = kbId && resource?.source_type === "kb_chunk" ? resource.chunk_id : null;
  const materialOpen = materialTaskId === task.task_id;
  const action = task.action_type ?? "tutor";
  const explanationOpen = explanationTaskId === task.task_id;
  const calibrationOnly = task.evidence_policy === "calibration_only";

  useEffect(() => {
    openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key !== "Tab" || !dialogRef.current) return;
      const focusable = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(
        "button:not([disabled]), a[href], input:not([disabled]), [tabindex]:not([tabindex='-1'])",
      ));
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      openerRef.current?.focus();
    };
  }, [onClose]);

  const showPractice = action === "practice" || action === "mixed";
  const showTutor = action === "tutor" || action === "mixed" || (!resource && action === "read");
  const showReview = action === "review_errors" || action === "mixed";
  const showRead = Boolean(resourceUrl) && (action === "read" || action === "mixed");

  const completeReading = async () => {
    if (!planId || !task.task_id || completing) return;
    setCompleting(true);
    setCompletionError(null);
    try {
      const result = await apiJson<PlanToggleResult>(
        `/api/plans/${encodeURIComponent(planId)}/tasks/${encodeURIComponent(task.task_id)}/complete`,
        { method: "POST", body: {} },
      );
      setLocallyDone(true);
      onCompleted?.(result);
    } catch (error) {
      setCompletionError(error instanceof ApiError ? error.message : "任务完成状态保存失败，请重试");
    } finally {
      setCompleting(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-end justify-center p-0 before:pointer-events-none before:absolute before:inset-0 before:bg-black/35 motion-safe:before:animate-overlay-fade-in sm:items-center sm:p-5" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div ref={dialogRef} role="dialog" aria-modal="true" aria-labelledby="plan-task-title" className="relative max-h-[92vh] w-full overflow-y-auto rounded-t-[18px] bg-white p-5 shadow-2xl [--drawer-from-y:18px] motion-safe:animate-drawer-in sm:max-w-[620px] sm:rounded-card sm:motion-safe:animate-dialog-in">
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0">
            <p className="text-caption font-medium text-brand-700">{stageName} · 第 {day} 天</p>
            <h2 id="plan-task-title" className="mt-1 text-[18px] font-semibold text-ink"><MathText text={task.title} /></h2>
          </div>
          <button ref={closeRef} type="button" onClick={onClose} className="shrink-0 rounded-control border border-line-strong px-2.5 py-1.5 text-body-sm text-ink-secondary hover:bg-surface-muted" aria-label="关闭任务详情">关闭</button>
        </div>

        <div className="mt-5 grid gap-4 text-body-sm text-ink-secondary">
          {calibrationOnly && <p className="rounded-control border border-warning-200 bg-warning-50 px-3 py-2 leading-5 text-warning-800">这是校准练习：会记录本次活动和任务完成情况，但不会更新任何课程的正式掌握度。</p>}
          <section><h3 className="font-semibold text-ink">学习目标</h3><div className="mt-1 leading-5"><MathText text={task.objective || "完成本任务并能独立应用相关知识。"} /></div></section>
          <section><h3 className="font-semibold text-ink">建议步骤</h3><ol className="mt-1 list-decimal space-y-1 pl-5 leading-5">{(task.instructions?.length ? task.instructions : ["梳理关键概念", "完成练习并检查理解"]).map((item, index) => <li key={`${item}-${index}`}><MathText text={item} /></li>)}</ol></section>
          <section><h3 className="font-semibold text-ink">完成标准</h3><div className="mt-1 leading-5"><MathText text={task.completion_criteria || "能够独立完成任务并解释关键步骤。"} /></div></section>
          <div className="flex flex-wrap gap-2 text-caption text-ink-muted"><span className="rounded-full bg-surface-muted px-2 py-1">预计 {task.minutes} 分钟</span>{task.kc_names?.map((name) => <span key={name} className="rounded-full bg-brand-50 px-2 py-1 text-brand-700">{name}</span>)}<span className={`rounded-full px-2 py-1 ${task.status === "skipped" && !locallyDone ? "bg-surface-muted text-ink-secondary" : locallyDone ? "bg-success-50 text-success-700" : "bg-warning-50 text-warning-700"}`}>{task.status === "skipped" && !locallyDone ? "已跳过" : locallyDone ? "已完成" : "未完成"}</span></div>
          <section>
            <h3 className="font-semibold text-ink">关联资料</h3>
            {resource && resourceUrl ? (
              <div className="mt-1 rounded-control border border-line bg-surface-muted/50 p-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="min-w-0 text-ink">{resource.title}</p>
                  {materialChunkId ? (
                    <button type="button" aria-expanded={materialOpen} className={ACTION_CLASS}
                      onClick={() => setMaterialTaskId(materialOpen ? null : task.task_id)}>
                      {materialOpen ? "收起资料" : showRead ? "阅读资料" : "查看资料"}
                    </button>
                  ) : <ActionLink href={resourceUrl} external={Boolean(resource.url)}>打开资料</ActionLink>}
                </div>
                {materialOpen && materialChunkId && kbId && <TaskMaterial key={materialChunkId} kbId={kbId} chunkId={materialChunkId} href={resourceUrl} />}
              </div>
            ) : <p className="mt-1 text-ink-muted">这项任务没有关联资料。</p>}
          </section>
          {kbId && (
            <section>
              <button
                type="button"
                aria-expanded={explanationOpen}
                className="rounded-control border border-brand-200 bg-brand-50 px-3 py-2 font-medium text-brand-700 hover:bg-brand-100"
                onClick={() => setExplanationTaskId(explanationOpen ? null : task.task_id)}
              >
                {explanationOpen ? "收起 AI 讲解" : "查看 AI 讲解"}
              </button>
              {explanationOpen && (
                <div className="mt-3">
                  <TaskExplanation key={task.task_id} kbId={kbId} topic={topic} from={focusFrom}
                    sourceHeading={materialChunkId ? resource?.title.split(" > ").at(-1) : undefined} />
                </div>
              )}
            </section>
          )}
        </div>

        <div className="mt-5 flex flex-wrap gap-2 border-t border-line pt-4">
          {task.locked && (task.lock_blockers?.length ?? 0) > 0 && (
            <p className="w-full rounded-control border border-warning-200 bg-warning-50 px-3 py-2 text-body-sm leading-5 text-warning-700">
              先修知识点尚未掌握：
              {task.lock_blockers!.map((b) => `${b.kc_name}（${b.zone}）`).join("、")}。
              建议先补齐再做本任务；仍可继续，由你决定。
            </p>
          )}
          {!readOnly && showPractice && <ActionLink href={quizHref}>{calibrationOnly ? "开始校准练习" : "开始针对性练习"}</ActionLink>}
          {!readOnly && showTutor && <ActionLink href={tutorHref}>进入分级辅导</ActionLink>}
          {!readOnly && showReview && <ActionLink href={reviewHref}>复习相关错题</ActionLink>}
          {!readOnly && showRead && planId && task.task_id && !locallyDone && <button type="button" disabled={completing} onClick={() => void completeReading()} className="inline-flex min-h-9 items-center justify-center rounded-control bg-brand-600 px-3 text-body-sm font-medium text-white transition-colors hover:bg-brand-800 disabled:cursor-not-allowed disabled:opacity-60">{completing ? "保存中…" : "我已阅读，标记完成"}</button>}
          {readOnly && <p className="w-full text-body-sm text-ink-muted">这是历史计划，只保留查看，不再产生任务归因或完成记录。</p>}
        </div>
        {completionError && <p role="alert" className="mt-3 text-body-sm text-danger-700">{completionError}</p>}
      </div>
    </div>
  );
}
