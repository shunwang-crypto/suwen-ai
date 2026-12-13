"use client";

// 学习计划（F3）：发起表单 → SSE 流 + interrupt 计划确认（阶段树预览）→ 确认落库；
// 计划列表 + 日历视图（stages/days/tasks 渲染为周网格卡片）。
// 「计划是活的」：任务复选框（乐观更新+失败回滚）、头部进度条、
// 「根据学情调整计划」插入补强任务并高亮、调整历史时间线。

import {
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";

import { useRouter, useSearchParams } from "next/navigation";
import Link from "next/link";

import {
  Card,
  EmptyState,
  ErrorBanner,
  PageHeader,
  SkeletonList,
  Spinner,
  fmtDateTime,
} from "@/components/common";
import { FlowTimeline, type FlowItem } from "@/components/flow-timeline";
import { PlanDetailPanel } from "@/components/plans/plan-detail-panel";
import { AgentActivity, PlanReviewCard } from "@/components/plans/agent-activity";
import { ApiError, apiJson } from "@/lib/api";
import { isRetryablePollError, pollDelay } from "@/lib/polling";
import { returnLabel, safeInternalPath } from "@/lib/safe-internal-path";
import { useAuth } from "@/lib/auth-context";
import {
  PLAN_GOAL_EXAMPLES,
  isPlanGoalReady,
  parsePlanIntent,
} from "@/lib/plan-goal";
import { streamSse } from "@/lib/sse";
import type {ErrorEventData, GraphDoneData, GraphInterruptData, GraphTraceData, KbOut, NodeUpdateData, PlanListItem, PlanMode, PlanStructure} from "@/lib/types";
import { useApiResource } from "@/lib/use-api-resource";
import * as Parts from "@/components/plans/plan-parts";

type PlanDelivery =
  | { status: "pending"; confirmation_required?: boolean }
  | { status: "saved"; plan_id: string; kb_id: string | null }
  | { status: "superseded" | "rejected" | "expired"; error_code?: string | null };

const publicationErrors: Record<string, string> = {
  PLAN_CONFIRMATION_SUPERSEDED: "已有更新确认的计划，这份旧计划不会替换当前计划。",
  PLAN_SAVE_REJECTED: "计划无法发布，请检查课程范围和计划内容后重新制定。",
  PLAN_CONFIRMATION_CONFLICT: "确认内容已经变化，请重新制定计划。",
  PLAN_DELETED: "这份计划已经删除，请重新制定计划。",
  PLAN_EXPIRED: "这份计划草案已过期，请重新制定计划。",
};

function PlansView() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { user } = useAuth();
  const userId = user?.id ?? "anonymous";
  const requestedPlanId = searchParams.get("id");
  const requestedTaskId = searchParams.get("task_id");
  const requestedMode = searchParams.get("mode");
  const requestedCreate = searchParams.get("create");
  const requestedKbId = searchParams.get("kb");
  const from = safeInternalPath(searchParams.get("from"), "");
  const backTo = from || (requestedCreate === "1" && requestedMode === "course_bound" && requestedKbId
    ? `/courses/${encodeURIComponent(requestedKbId)}?tab=plan`
    : "");
  const [plans, setPlans] = useState<PlanListItem[] | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [selected, setSelected] = useState<PlanListItem | null>(null);

  // 表单
  const [goal, setGoal] = useState("");
  const [currentLevel, setCurrentLevel] = useState("");
  const [targetOutcome, setTargetOutcome] = useState("");
  const [successCriteria, setSuccessCriteria] = useState("");
  const [planMode, setPlanMode] = useState<PlanMode>(
    requestedMode === "course_bound" ? "course_bound" : "goal_only",
  );
  const [kbId, setKbId] = useState(requestedKbId ?? "");
  const [hours, setHours] = useState<number | null>(null);
  const [totalDays, setTotalDays] = useState<number | null>(null);
  const [deadline, setDeadline] = useState("");
  const [showCreate, setShowCreate] = useState(false);

  // SSE 流
  const [phase, setPhase] = useState<Parts.Phase>("idle");
  const [timeline, setTimeline] = useState<FlowItem[]>([]);
  const [interruptData, setInterruptData] = useState<GraphInterruptData | null>(null);
  const [submittedEdits, setSubmittedEdits] = useState<PlanStructure>();
  const [flowError, setFlowError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const [activeThread, setActiveThread] = useState<string | null>(null);
  const [taskStatus, setTaskStatus] = useState<string | null>(null);
  const [confirmationRequired, setConfirmationRequired] = useState(false);

  // 计划列表只有一个请求入口；reload 会使旧响应失效（latest-wins）。
  const plansListRes = useApiResource<PlanListItem[]>("/api/plans", {
    errorMessage: "计划列表加载失败",
  });
  const reloadPlans = plansListRes.reload;
  const kbListRes = useApiResource<KbOut[]>("/api/kb");
  const kbs = kbListRes.data ?? [];
  const preferredPlanIdRef = useRef<string | null>(null);

  /* eslint-disable react-hooks/set-state-in-effect -- 外部资源到达/失败 → 选中项/错误横幅的单向同步, 无纯派生替代 */
  useEffect(() => {
    const list = plansListRes.data;
    if (!list) return;
    setPlans(list);
    // ?id= 深链解析（实施指令 5.5）：有 kb 的计划 canonical 位置是课程计划 tab，
    // 页内 client-side replace（需查列表数据，不做服务端重定向）。
    const requested = requestedPlanId
      ? (list.find((plan) => plan.id === requestedPlanId) ?? null)
      : null;
    if (requested?.kb_id && requested.plan_mode === "course_bound") {
      const params = new URLSearchParams({ tab: "plan", plan_id: requested.id });
      if (requestedTaskId) params.set("task_id", requestedTaskId);
      if (from) params.set("from", from);
      router.replace(`/courses/${requested.kb_id}?${params}`);
      return;
    }
    setSelected((current) => {
      const preferredId = preferredPlanIdRef.current;
      const preferred = preferredId
        ? (list.find((plan) => plan.id === preferredId) ?? null)
        : null;
      if (preferred) preferredPlanIdRef.current = null;
      return requested ?? preferred ?? list.find((plan) => plan.id === current?.id) ?? list[0] ?? null;
    });
  }, [from, plansListRes.data, requestedPlanId, requestedTaskId, router]);

  useEffect(() => {
    setListError(plansListRes.error);
    if (plansListRes.error) setPlans((prev) => prev ?? []);
  }, [plansListRes.error]);

  // URL entry points are explicit: Today/onboarding can open the goal-only
  // flow without requiring a hidden course selection.
  useEffect(() => {
    if (requestedMode === "course_bound" || requestedMode === "goal_only") {
      setPlanMode(requestedMode);
    }
    if (requestedMode === "course_bound" && requestedKbId) {
      setKbId(requestedKbId);
    }
    if (requestedCreate === "1") setShowCreate(true);
  }, [requestedCreate, requestedKbId, requestedMode]);
  /* eslint-enable react-hooks/set-state-in-effect */

  // 恢复本地待确认/生成中的计划草稿（含中断确认态）
  /* eslint-disable react-hooks/set-state-in-effect -- localStorage 草稿 → 表单/阶段的单向恢复, 无纯派生替代 */
  useEffect(() => {
    const pending = Parts.readPendingPlan(userId);
    if (!pending) return;
    if (requestedCreate === "1" && (
      (requestedMode && requestedMode !== (pending.form.planMode ?? "goal_only")) ||
      (requestedKbId && requestedKbId !== pending.form.kbId)
    )) return;
    setActiveThread(pending.thread_id ?? pending.interrupt?.thread_id ?? null);
    setGoal(pending.form.goal);
    setCurrentLevel(pending.form.currentLevel ?? "");
    setTargetOutcome(pending.form.targetOutcome ?? "");
    setSuccessCriteria(pending.form.successCriteria ?? "");
    setPlanMode(pending.form.planMode ?? "goal_only");
    setKbId(pending.form.kbId);
    setHours(pending.form.hours);
    setTotalDays(pending.form.totalDays);
    setSelected(null);
    setShowCreate(true);
    setInterruptData(pending.interrupt ?? null);
    setSubmittedEdits(pending.editedPlan);
    setPhase(
      pending.status === "interrupted"
        ? "idle"
        : pending.status === "generating"
        ? "streaming"
        : pending.status === "resuming"
          ? "resuming"
          : "await_confirm",
    );
  }, [requestedCreate, requestedKbId, requestedMode, userId]);
  /* eslint-enable react-hooks/set-state-in-effect */

  useEffect(() => {
    if (phase !== "streaming" && phase !== "resuming") return;
    const timer = setInterval(() => {
      const pending = Parts.readPendingPlan(userId);
      if (!pending) {
        setPhase("idle");
        reloadPlans();
        return;
      }
      if (pending.status === "await_confirm" && pending.interrupt) {
        setInterruptData(pending.interrupt);
        setSubmittedEdits(pending.editedPlan);
        setPhase("await_confirm");
      }
    }, 1000);
    return () => clearInterval(timer);
  }, [phase, reloadPlans, userId]);

  /** 切换选中计划：有 kb 的计划点击直达课程计划 tab；全局计划留在本页看详情。 */
  const selectPlan = (plan: PlanListItem | null) => {
    if (plan?.kb_id) {
      router.push(`/courses/${plan.kb_id}?tab=plan&plan_id=${plan.id}`);
      return;
    }
    setSelected(plan);
  };

  const openSavedPlan = useCallback((planId: string, courseId: string | null) => {
    Parts.clearPendingPlan(userId);
    setActiveThread(null);
    setPhase("idle");
    setTaskStatus("completed");
    setConfirmationRequired(false);
    setInterruptData(null);
    setFlowError(null);
    setNotice(null);
    setShowCreate(false);
    if (courseId) {
      const href = `/courses/${encodeURIComponent(courseId)}?tab=plan&plan_id=${encodeURIComponent(planId)}`;
      if (requestedCreate === "1") router.replace(href);
      else router.push(href);
    } else {
      preferredPlanIdRef.current = planId;
      if (requestedCreate === "1" || requestedPlanId) {
        const params = new URLSearchParams({ id: planId });
        if (from) params.set("from", from);
        router.replace(`/plans?${params}`);
      }
      reloadPlans();
    }
  }, [from, reloadPlans, requestedCreate, requestedPlanId, router, userId]);

  const finishUnavailablePublication = useCallback((message: string) => {
    Parts.clearPendingPlan(userId);
    setActiveThread(null);
    setTaskStatus(null);
    setInterruptData(null);
    setConfirmationRequired(false);
    setPhase("idle");
    setFlowError(message);
  }, [userId]);

  const consume = useCallback(
    async (path: string, body: unknown, submission?: Parts.PendingPlanDraft) => {
      const controller = new AbortController();
      abortRef.current = controller;
      try {
        for await (const msg of streamSse(path, body, {
          signal: controller.signal,
        })) {
          switch (msg.event) {
            case "task_started": {
              const data = msg.data as { thread_id: string };
              setActiveThread(data.thread_id);
              setTaskStatus("running");
              setConfirmationRequired(false);
              const pending = Parts.readPendingPlan(userId);
              if (pending) Parts.writePendingPlan(userId, { ...pending, thread_id: data.thread_id });
              break;
            }
            case "node_update":
              setTimeline((prev) => [
                ...prev,
                { kind: "node", data: msg.data as NodeUpdateData },
              ]);
              break;
            case "trace_event":
              setTimeline((prev) => [
                ...prev,
                { kind: "trace", data: msg.data as GraphTraceData },
              ]);
              break;
            case "interrupt":
              {
                const interrupt = msg.data as GraphInterruptData;
                const pending = Parts.readPendingPlan(userId);
                Parts.writePendingPlan(userId, {
                  thread_id: interrupt.thread_id,
                  status: "await_confirm",
                  interrupt,
                  startedAt: pending?.startedAt ?? Date.now(),
                  form: pending?.form ?? {
                    goal,
                    currentLevel,
                    targetOutcome,
                    successCriteria,
                    planMode,
                    kbId,
                    hours,
                    totalDays,
                  },
                });
                setInterruptData(interrupt);
                setSubmittedEdits(undefined);
              }
              setPhase("await_confirm");
              setTaskStatus("awaiting_confirmation");
              break;
            case "done": {
              const d = msg.data as GraphDoneData;
              const planId = d.result?.plan_id;
              if (planId) {
                const courseId = d.result?.kb_id;
                openSavedPlan(planId, typeof courseId === "string" ? courseId : submission?.form.kbId || null);
              } else {
                Parts.clearPendingPlan(userId);
                setActiveThread(null);
                setPhase("idle");
                setTaskStatus("completed");
                setInterruptData(null);
                setNotice("已取消，计划未保存。");
              }
              break;
            }
            case "error": {
              const d = msg.data as ErrorEventData;
              setFlowError(d.message || d.code);
              if (d.code === "PLAN_SAVE_FAILED") {
                setTaskStatus("publish_pending");
                setPhase("idle");
                break;
              }
              if (publicationErrors[d.code]) {
                finishUnavailablePublication(publicationErrors[d.code]);
                break;
              }
              if (d.code === "PLAN_CONFIRMATION_REQUIRED") {
                setFlowError(null);
                setConfirmationRequired(true);
                setTaskStatus("publish_pending");
                setInterruptData(null);
                setPhase("idle");
                break;
              }
              if (d.code === "PLAN_EDIT_INVALID" && submission?.interrupt && submission.editedPlan) {
                Parts.writePendingPlan(userId, { ...submission, status: "await_confirm" });
                setInterruptData(submission.interrupt);
                setSubmittedEdits(submission.editedPlan);
                setTaskStatus("awaiting_confirmation");
                setPhase("await_confirm");
                break;
              }
              setTaskStatus("failed");
              const pending = Parts.readPendingPlan(userId);
              if (pending?.thread_id) Parts.writePendingPlan(userId, { ...pending, status: "interrupted" });
              else Parts.clearPendingPlan(userId);
              setPhase("idle");
              break;
            }
            default:
              break;
          }
        }
      } catch (err) {
        if (err instanceof Error && err.name === "AbortError") return;
        if (err instanceof ApiError && err.status === 404) {
          finishUnavailablePublication("计划任务已不可用，请重新制定计划。");
          return;
        }
        setFlowError(
          err instanceof ApiError
            ? err.message
            : err instanceof Error
              ? err.message
              : "网络异常，请稍后重试",
        );
        const pending = Parts.readPendingPlan(userId);
        setTaskStatus("failed");
        if (pending?.thread_id) Parts.writePendingPlan(userId, { ...pending, status: "interrupted" });
        else Parts.clearPendingPlan(userId);
        setPhase("idle");
      } finally {
        abortRef.current = null;
        // 流意外结束（无 done/interrupt）时兜底回到空闲态
        setPhase((p) => (p === "await_confirm" ? p : "idle"));
      }
    },
    [
      currentLevel,
      finishUnavailablePublication,
      goal,
      hours,
      kbId,
      openSavedPlan,
      successCriteria,
      targetOutcome,
      totalDays,
      userId,
      planMode,
    ],
  );

  useEffect(() => {
    if (!activeThread) return;
    let disposed = false;
    let failures = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    const poll = async () => {
      let delay = 2_500;
      if (abortRef.current || document.hidden) {
        timer = setTimeout(() => void poll(), delay);
        return;
      }
      try {
        const value = await apiJson<{
          status: string;
          events: GraphTraceData[];
          pending?: Omit<GraphInterruptData, "thread_id" | "resume_url"> | null;
          plan_delivery?: PlanDelivery;
        }>(`/api/threads/${encodeURIComponent(activeThread)}/agents`, { signal: controller.signal });
        if (disposed) return;
        failures = 0;
        const delivery = value.plan_delivery;
        if (delivery?.status === "superseded" || delivery?.status === "rejected" || delivery?.status === "expired") {
          finishUnavailablePublication(delivery.status === "superseded"
            ? publicationErrors.PLAN_CONFIRMATION_SUPERSEDED
            : delivery.status === "expired" ? publicationErrors.PLAN_EXPIRED
              : publicationErrors[delivery.error_code ?? ""] ?? publicationErrors.PLAN_SAVE_REJECTED);
          return;
        }
        setConfirmationRequired(delivery?.status === "pending" && Boolean(delivery.confirmation_required));
        setTaskStatus(value.plan_delivery?.status === "pending" ? "publish_pending" : value.status);
        if (!abortRef.current) {
          setTimeline(value.events.map((data) => ({ kind: "trace", data })));
          const pending = Parts.readPendingPlan(userId);
          if (value.plan_delivery?.status === "saved" && pending?.thread_id === activeThread) {
            openSavedPlan(value.plan_delivery.plan_id, value.plan_delivery.kb_id);
          } else if (value.plan_delivery?.status === "pending") {
            setInterruptData(null);
            setPhase("idle");
          } else if (value.status === "awaiting_confirmation" && value.pending?.plan) {
            const interrupt = { ...value.pending, thread_id: activeThread, resume_url: `/api/threads/${activeThread}/resume` } as GraphInterruptData;
            const draftKey = Parts.draftTaskKey(interrupt.plan);
            const editedPlan = pending?.thread_id === activeThread && draftKey && draftKey === Parts.draftTaskKey(pending.interrupt?.plan)
              ? pending.editedPlan : undefined;
            setInterruptData(interrupt);
            setSubmittedEdits(editedPlan);
            setPhase("await_confirm");
            if (pending) Parts.writePendingPlan(userId, { ...pending, thread_id: activeThread, status: "await_confirm", interrupt, editedPlan });
          } else if (value.status === "failed" || value.status === "cancelled") {
            setPhase("idle");
          } else if (value.status === "running") {
            setPhase("streaming");
          } else if (value.status === "completed" && pending?.thread_id === activeThread) {
            Parts.clearPendingPlan(userId);
            setPhase("idle");
            reloadPlans();
          }
        }
        if (["completed", "failed", "cancelled", "awaiting_confirmation"].includes(value.status)) return;
      } catch (error) {
        if (disposed) return;
        if (!isRetryablePollError(error)) {
          if (error instanceof ApiError && error.status === 404) {
            finishUnavailablePublication("计划任务已不可用，请重新制定计划。");
            return;
          }
          if (phase === "streaming" || phase === "resuming") {
            setFlowError(error instanceof ApiError ? error.message : "任务状态读取失败，请重新打开计划");
            setPhase("idle");
          }
          return;
        }
        delay = pollDelay(error, ++failures);
      }
      if (!disposed) timer = setTimeout(() => void poll(), delay);
    };
    void poll();
    return () => { disposed = true; controller.abort(); clearTimeout(timer); };
  }, [activeThread, finishUnavailablePublication, openSavedPlan, reloadPlans, userId, phase]);

  const stopTask = async () => {
    if (!activeThread) return;
    try {
      await apiJson(`/api/threads/${encodeURIComponent(activeThread)}/cancel`, { method: "POST" });
      abortRef.current?.abort();
      const pending = Parts.readPendingPlan(userId);
      if (pending?.thread_id) Parts.writePendingPlan(userId, { ...pending, status: "interrupted" });
      setTaskStatus("cancelled");
      setPhase("idle");
      setNotice("已停止生成，已完成的研究记录仍可用于重试。");
    } catch (error) { setFlowError(error instanceof Error ? error.message : "停止失败，请重试"); }
  };

  const retryTask = () => {
    if (!activeThread) return;
    setFlowError(null);
    setNotice(null);
    setPhase("streaming");
    void consume(`/api/threads/${encodeURIComponent(activeThread)}/retry`, {});
  };

  const busy = phase === "streaming" || phase === "resuming";
  const goalReady = isPlanGoalReady({ goal, currentLevel, targetOutcome, successCriteria });
  const planIntent = parsePlanIntent(goal);
  const selectedDeadline = deadline || (totalDays == null ? planIntent.deadline : null);
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const dateDays = selectedDeadline
    ? Math.ceil((new Date(`${selectedDeadline}T00:00:00`).getTime() - today.getTime()) / 86_400_000)
    : null;
  const selectedTotalDays = dateDays === 0 ? 1 : dateDays ?? totalDays ?? planIntent.totalDays;
  const selectedHours = hours ?? planIntent.dailyHours;
  const selectedMinutes = selectedHours == null ? null : Math.round(selectedHours * 60);
  const scheduleReady = selectedTotalDays != null && Number.isInteger(selectedTotalDays) && selectedTotalDays >= 1 && selectedTotalDays <= 90 &&
    selectedMinutes != null && selectedMinutes >= 1 && selectedMinutes <= 720;
  const scopeReady = planMode === "goal_only" || Boolean(kbId);
  const draftVisible = phase === "await_confirm" && Boolean(interruptData?.plan);
  const savePending = taskStatus === "publish_pending";
  const creating = showCreate || plans?.length === 0 || busy || draftVisible || savePending;

  const retrySave = () => {
    if (activeThread) {
      setFlowError(null);
      setPhase("resuming");
      void consume(`/api/threads/${encodeURIComponent(activeThread)}/resume`, { value: { approved: true } });
    }
  };

  const startPlan = (e: FormEvent) => {
    e.preventDefault();
    if (!goalReady || phase !== "idle" || !scheduleReady || !scopeReady) return;
    const effectiveKbId = planMode === "course_bound" ? kbId : "";
    setHours(selectedHours);
    setTotalDays(selectedTotalDays);
    Parts.clearPendingPlan(userId);
    Parts.writePendingPlan(userId, {
      status: "generating",
      startedAt: Date.now(),
      form: {
        goal: goal.trim(),
        currentLevel: currentLevel.trim(),
        targetOutcome: targetOutcome.trim(),
        successCriteria: successCriteria.trim(),
        planMode,
        kbId: effectiveKbId,
        hours: selectedHours,
        totalDays: selectedTotalDays,
      },
    });
    setTimeline([]);
    setActiveThread(null);
    setTaskStatus(null);
    setInterruptData(null);
    setFlowError(null);
    setNotice(null);
    selectPlan(null);
    setPhase("streaming");
    void consume("/api/plans", {
      goal: goal.trim(),
      current_level: currentLevel.trim() || undefined,
      target_outcome: targetOutcome.trim(),
      success_criteria: successCriteria.trim(),
      plan_mode: planMode,
      kb_id: effectiveKbId || undefined,
      budget_hours_per_day: selectedHours,
      total_days: selectedTotalDays,
    });
  };

  const resume = (approved: boolean, plan?: PlanStructure) => {
    if (!interruptData) return;
    const pending = Parts.readPendingPlan(userId);
    const form = pending?.form ?? {
      goal,
      currentLevel,
      targetOutcome,
      successCriteria,
      planMode,
      kbId,
      hours,
      totalDays,
    };
    const submission: Parts.PendingPlanDraft = {
      thread_id: interruptData.thread_id,
      status: "resuming",
      interrupt: interruptData,
      editedPlan: approved ? plan : undefined,
      startedAt: pending?.startedAt ?? Date.now(),
      form,
    };
    Parts.writePendingPlan(userId, submission);
    setFlowError(null);
    setPhase("resuming");
    // 编辑版随 approved 一起回传; 服务端 confirm_plan 会重跑硬校验并以其结果为准
    void consume(interruptData.resume_url, {
      value: approved ? { approved: true, ...(plan ? { plan } : {}) } : { approved: false },
    }, submission);
  };

  return (
    <div className="mx-auto w-full max-w-[1180px] space-y-4 px-5 py-5 sm:px-7 lg:px-8 lg:py-6">
      {backTo && (
        <Link href={backTo} className="inline-flex text-body-sm font-medium text-brand-700 hover:underline">
          ← {returnLabel(backTo)}
        </Link>
      )}
      <PageHeader
        title="学习计划"
        subtitle={creating && !busy && !draftVisible && !savePending ? "设定学习目标，预览每天的任务后确认。" : undefined}
        action={!busy && !draftVisible && !savePending && Boolean(plans?.length) && !(creating && backTo) && (
          <button
            type="button"
            onClick={() => {
              setShowCreate(!creating);
              if (creating && requestedCreate === "1") router.replace("/plans");
            }}
            className="rounded-control bg-brand-600 px-4 py-2 text-body-sm font-medium text-white transition-colors hover:bg-brand-800"
          >
            {creating ? "查看我的计划" : "新建计划"}
          </button>
        )}
      />

      {flowError && (
        <ErrorBanner message={flowError} onClose={() => setFlowError(null)} />
      )}
      {notice && (
        <div className="flex items-center justify-between rounded-xl border border-amber-200 bg-amber-50 px-4 py-2.5 text-sm text-amber-700">
          <span>{notice}</span>
          <button
            type="button"
            onClick={() => setNotice(null)}
            className="text-amber-400 hover:text-amber-600"
            aria-label="关闭提示"
          >
            ✕
          </button>
        </div>
      )}

      <div className="space-y-4">
        {/* 左：发起 + 列表 */}
        <aside className="w-full shrink-0 space-y-4">
          {creating && !busy && !draftVisible && !savePending && <Card title="制定学习计划">
            <form onSubmit={startPlan} className="space-y-3">
              <label className="block">
                <span className="mb-1 block text-caption font-medium text-ink-muted">
                  一句话目标 <span className="text-rose-500">*</span>
                </span>
                <textarea
                  value={goal}
                  onChange={(e) => setGoal(e.target.value)}
                  rows={2}
                  maxLength={2000}
                  required
                  aria-describedby="plan-goal-help"
                  placeholder="例如，学会工具调用，能自己写一个查询进度的工具"
                  className="w-full resize-none rounded-xl border border-line-strong px-3.5 py-2 text-sm outline-none placeholder:text-ink-muted focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
                />
              </label>
              <p id="plan-goal-help" className="text-body-sm text-ink-muted">
                写下想学什么和想做到什么。目标里的学习天数和每天用时会自动填入，可以手动改。
              </p>
              {!requestedKbId && (
                <div className="flex flex-wrap gap-1.5" aria-label="目标示例">
                  {PLAN_GOAL_EXAMPLES.map((example) => (
                    <button
                      key={example.label}
                      type="button"
                      onClick={() => {
                        setGoal(example.goal);
                        setCurrentLevel(example.currentLevel);
                        setTargetOutcome(example.targetOutcome);
                        setSuccessCriteria(example.successCriteria);
                      }}
                      className="rounded-full border border-brand-200 bg-white px-2.5 py-1 text-caption font-medium text-brand-700 hover:bg-brand-50"
                    >
                      使用“{example.label}”示例
                    </button>
                  ))}
                </div>
              )}
              <fieldset className="rounded-xl border border-line bg-surface-muted/60 p-3">
                <legend className="px-1 text-body-sm font-semibold text-ink">学习安排</legend>
                <div className="grid grid-cols-2 gap-3">
                  <label className="block text-body-sm text-ink-secondary">
                    学习天数
                    <input type="number" min={1} max={90} step={1} value={selectedTotalDays ?? ""}
                      onChange={(event) => {
                        setDeadline("");
                        setTotalDays(event.target.value ? event.target.valueAsNumber : null);
                      }}
                      placeholder="例如 3" className="mt-1 w-full rounded-lg border border-line-strong bg-white px-2.5 py-2 text-body-sm text-ink" />
                  </label>
                  <label className="block text-body-sm text-ink-secondary">
                    每天学习（分钟）
                    <input type="number" min={1} max={720} step={1} value={selectedMinutes ?? ""}
                      onChange={(event) => setHours(event.target.value ? event.target.valueAsNumber / 60 : null)}
                      placeholder="例如 30" className="mt-1 w-full rounded-lg border border-line-strong bg-white px-2.5 py-2 text-body-sm text-ink" />
                  </label>
                </div>
                <details className="mt-3 text-body-sm text-ink-secondary">
                  <summary className="cursor-pointer">{selectedDeadline ? `截止日期 ${selectedDeadline}` : "按截止日期安排"}</summary>
                  <label className="mt-2 block max-w-64">
                    截止日期
                    <input type="date" value={selectedDeadline ?? ""}
                      onChange={(event) => {
                        setTotalDays(null);
                        setDeadline(event.target.value);
                      }}
                      className="mt-1 w-full rounded-lg border border-line-strong bg-white px-2.5 py-2 text-body-sm text-ink" />
                  </label>
                </details>
              </fieldset>
              <fieldset className="rounded-xl border border-line bg-white p-3">
                <legend className="px-1 text-body-sm font-semibold text-ink">学习范围</legend>
                <div className="mt-2 grid gap-2 sm:grid-cols-2">
                  <button
                    type="button"
                    aria-pressed={planMode === "course_bound"}
                    onClick={() => setPlanMode("course_bound")}
                    className={`rounded-lg border px-3 py-2 text-left transition-colors ${planMode === "course_bound" ? "border-brand-400 bg-brand-50 text-brand-700" : "border-line-strong text-ink-secondary hover:border-brand-300"}`}
                  >
                    <span className="block text-body-sm font-semibold">基于课程资料</span>
                    <span className="mt-0.5 block text-caption text-ink-muted">使用这门课的教材安排任务</span>
                  </button>
                  <button
                    type="button"
                    aria-pressed={planMode === "goal_only"}
                    onClick={() => { setPlanMode("goal_only"); setKbId(""); }}
                    className={`rounded-lg border px-3 py-2 text-left transition-colors ${planMode === "goal_only" ? "border-brand-400 bg-brand-50 text-brand-700" : "border-line-strong text-ink-secondary hover:border-brand-300"}`}
                  >
                    <span className="block text-body-sm font-semibold">暂不绑定资料</span>
                    <span className="mt-0.5 block text-caption text-ink-muted">先从学习目标安排练习</span>
                  </button>
                </div>
              </fieldset>
              {planMode === "course_bound" && (
                <div className="rounded-xl border border-brand-100 bg-brand-50/40 p-3" aria-label="选择学习范围">
                  <p className="text-body-sm font-medium text-ink">选择课程</p>
                  <div className="mt-2 flex flex-wrap gap-2">
                    {kbs.map((kb) => (
                      <button type="button" key={kb.id} aria-pressed={kbId === kb.id} onClick={() => setKbId(kb.id)} className={`rounded-full border px-3 py-1.5 text-body-sm font-medium ${kbId === kb.id ? "border-brand-500 bg-brand-600 text-white" : "border-brand-200 bg-white text-brand-700 hover:border-brand-400"}`}>
                        {kb.name}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              <details className="rounded-xl border border-line bg-white">
                <summary className="cursor-pointer px-3 py-2.5 text-body-sm font-medium text-ink-secondary">补充基础与验收要求（可选）</summary>
                <div className="space-y-3 border-t border-line p-3">
              <label className="block">
                <span className="mb-1 block text-caption font-medium text-ink-muted">
                  当前基础 <span className="font-normal text-ink-muted">（可选）</span>
                </span>
                <input
                  value={currentLevel}
                  onChange={(e) => setCurrentLevel(e.target.value)}
                  maxLength={200}
                  placeholder="如：会基本代数运算，但极限概念不熟"
                  className="w-full rounded-xl border border-line-strong px-3.5 py-2 text-sm outline-none placeholder:text-ink-muted focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
                />
              </label>
              <label className="block">
                <span className="mb-1 block text-caption font-medium text-ink-muted">
                  期望成果 <span className="font-normal text-ink-muted">（可选）</span>
                </span>
                <textarea
                  value={targetOutcome}
                  onChange={(e) => setTargetOutcome(e.target.value)}
                  rows={2}
                  maxLength={500}
                  placeholder="如：能独立判断常见极限题型并完成基础导数计算"
                  className="w-full resize-none rounded-xl border border-line-strong px-3.5 py-2 text-sm outline-none placeholder:text-ink-muted focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
                />
              </label>
              <label className="block">
                <span className="mb-1 block text-caption font-medium text-ink-muted">
                  验收标准 <span className="font-normal text-ink-muted">（可选）</span>
                </span>
                <textarea
                  value={successCriteria}
                  onChange={(e) => setSuccessCriteria(e.target.value)}
                  rows={2}
                  maxLength={500}
                  placeholder="如：不看提示完成 10 道教材基础题，至少正确 8 道并能说明错因"
                  className="w-full resize-none rounded-xl border border-line-strong px-3.5 py-2 text-sm outline-none placeholder:text-ink-muted focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
                />
              </label>
                </div>
              </details>
              <button
                type="submit"
                disabled={!goalReady || !scheduleReady || !scopeReady || busy || phase === "await_confirm"}
                className="flex w-full items-center justify-center gap-2 rounded-control bg-brand-600 py-2.5 text-body-sm font-medium text-white hover:bg-brand-800 disabled:cursor-not-allowed disabled:opacity-50"
              >
                生成计划草案
              </button>
              {!goalReady && (
                <p className="text-center text-caption text-ink-muted">
                  请先写一句话目标。
                </p>
              )}
              {goalReady && !scheduleReady && (
                <p className="text-center text-caption text-warning-700">
                  请填 1–90 个学习日和每天的学习分钟数。
                </p>
              )}
              {goalReady && scheduleReady && !scopeReady && (
                <p className="text-center text-caption text-warning-700">
                  请选择要使用的课程。
                </p>
              )}
            </form>
          </Card>}

          {!creating && <Card title="我的计划">
            {listError && (
              <div className="mb-2">
                <ErrorBanner message={listError} onRetry={reloadPlans} />
              </div>
            )}
            {plans === null ? (
              <SkeletonList rows={3} />
            ) : plans.length === 0 ? (
              <p className="py-4 text-center text-caption text-ink-muted">
                还没有学习计划
              </p>
            ) : (
              <ul className="flex gap-2 overflow-x-auto pb-1">
                {plans.map((p) => (
                  <li key={p.id} className="min-w-[240px] flex-1">
                    <button
                      type="button"
                      onClick={() => selectPlan(p)}
                      className={`w-full rounded-control border px-3 py-2 text-left text-body-sm transition-colors ${
                        selected?.id === p.id
                          ? "border-brand-300 bg-brand-50 text-brand-700"
                          : "border-line bg-white text-ink-secondary hover:border-brand-200"
                      }`}
                    >
                      <span className="block truncate font-medium">{p.goal}</span>
                      <span className="block text-caption font-normal text-ink-muted">
                        <span className="mt-1 flex flex-wrap items-center gap-1.5">
                          <span>{p.status === "active" ? "进行中" : p.status === "completed" ? "已完成" : "已归档"}</span>
                          <span className={`rounded-full px-1.5 py-0.5 ${p.plan_mode === "course_bound" ? "bg-success-50 text-success-700" : "bg-warning-50 text-warning-700"}`}>{p.plan_mode === "course_bound" ? "课程资料" : "目标起步"}</span>
                          <span>· 每日 {p.budget_hours} 小时 · {fmtDateTime(p.created_at)}</span>
                        </span>
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </Card>}
        </aside>

        {/* 右：流程 / 日历 */}
        <div className="min-w-0 flex-1 space-y-4">
          {savePending && !busy && (
            <Card title={confirmationRequired ? "重新确认计划" : "继续保存计划"}>
              <p className="text-body-sm text-ink-secondary">{confirmationRequired
                ? "请再次确认要使用这份计划。保存成功后，它会成为当前计划。"
                : "这份草案已经确认，可以继续保存。"}</p>
              <button type="button" onClick={retrySave} className="mt-3 rounded-control bg-brand-600 px-4 py-2 text-body-sm font-medium text-white">
                {confirmationRequired ? "再次确认并保存此计划" : "保存已确认的计划"}
              </button>
            </Card>
          )}
          {busy && <div className="flex flex-wrap items-center gap-3 rounded-xl border border-line bg-white p-4">
            <p role="status" className="flex items-center gap-2 text-body-sm text-ink-secondary">
              <Spinner /> {phase === "streaming" ? "正在生成每天的学习任务…" : "正在处理计划草案…"}
            </p>
            {phase === "streaming" && activeThread && <button type="button" onClick={() => void stopTask()} className="rounded-control border border-line px-3 py-2 text-body-sm text-ink-secondary">停止生成</button>}
          </div>}
          {creating && !busy && !draftVisible && activeThread && (taskStatus === "failed" || taskStatus === "cancelled") &&
            <button type="button" onClick={retryTask} className="rounded-control border border-line-strong bg-white px-3 py-2 text-body-sm text-ink-secondary">重试上次生成</button>}

          {phase === "await_confirm" && interruptData?.plan && (
            <Parts.PlanConfirmCard
              key={Parts.draftTaskKey(interruptData.plan)}
              plan={interruptData.plan}
              initialEdits={submittedEdits}
              resources={interruptData.resources ?? []}
              planMode={interruptData.plan_mode === "course_bound" ? "course_bound" : planMode}
              goalAnalysis={interruptData.goal_analysis}
              skillGaps={interruptData.skill_gaps}
              replacesActivePlan={plans?.some((plan) => plan.status === "active")}
              onConfirm={(edited) => resume(true, edited)}
              onCancel={() => resume(false)}
            />
          )}
          {creating && (timeline.length > 0 || interruptData?.review) && (
            <details className="rounded-xl border border-line bg-white p-3">
              <summary className="cursor-pointer text-body-sm font-medium text-ink-secondary">查看生成过程</summary>
              <div className="mt-3 space-y-3">
                <AgentActivity items={timeline} />
                <PlanReviewCard review={interruptData?.review} />
                <FlowTimeline items={timeline.filter((item) => item.kind !== "trace" || item.data.type !== "agent")} streaming={busy} />
              </div>
            </details>
          )}

          {!creating && (selected ? (
            <PlanDetailPanel
              planId={selected.id}
              goal={selected.goal}
              status={selected.status}
              budgetHours={selected.budget_hours}
              requestedTaskId={selected.id === requestedPlanId ? requestedTaskId : null}
              onChanged={reloadPlans}
              onRegenerate={(prefill) => {
                // 用旧计划参数回填新建表单，交给既有创建 SSE 流重跑（finalize 会自动归档当前 active）。
                setGoal(prefill.goal);
                setCurrentLevel(prefill.currentLevel);
                setTargetOutcome(prefill.targetOutcome);
                setSuccessCriteria(prefill.successCriteria);
                setPlanMode(prefill.planMode);
                setKbId(prefill.kbId ?? "");
                setHours(prefill.hours || null);
                setTotalDays(prefill.totalDays || null);
                setDeadline("");
                setShowCreate(true);
                if (typeof window !== "undefined") {
                  window.scrollTo({ top: 0, behavior: "smooth" });
                }
              }}
            />
          ) : (
            phase === "idle" &&
            timeline.length === 0 && (
              <EmptyState
                title="选择一个计划查看日历"
                description="从「我的计划」选择一份计划查看任务。"
                illustration="map"
              />
            )
          ))}
        </div>
      </div>
    </div>
  );
}

export default function PlansPage() {
  return (
    <Suspense fallback={<div className="mx-auto w-full max-w-[1180px] px-5 py-6" />}>
      <PlansView />
    </Suspense>
  );
}
