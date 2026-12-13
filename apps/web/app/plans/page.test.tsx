import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { clearPendingPlan, readPendingPlan, writePendingPlan } from "@/components/plans/plan-parts";
import { apiJson } from "@/lib/api";
import { streamSse } from "@/lib/sse";
import type { GraphInterruptData } from "@/lib/types";
import PlansPage from "./page";

const router = { push: vi.fn(), replace: vi.fn() };
const params = new URLSearchParams();
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  useSearchParams: () => params,
}));
vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ user: { id: "learner" } }) }));
vi.mock("@/lib/api", async (load) => ({ ...await load<typeof import("@/lib/api")>(), apiJson: vi.fn() }));
vi.mock("@/lib/sse", () => ({ streamSse: vi.fn() }));

it("keeps rejected edits after refresh and submits corrections to the original thread", async () => {
  const thread = "plan:learner:local";
  const interrupt: GraphInterruptData = {
    kind: "plan_confirm", thread_id: thread, resume_url: `/api/threads/${thread}/resume`,
    plan: { stages: [{ name: "练习", days: [{ day: 1, tasks: [{
      task_id: "t1", title: "原任务", minutes: 10, kc_names: ["换算"], status: "pending",
    }] }] }] },
  };
  writePendingPlan("learner", {
    thread_id: thread, status: "await_confirm", startedAt: Date.now(), interrupt,
    form: { goal: "单位换算", currentLevel: "", targetOutcome: "", successCriteria: "",
      planMode: "goal_only", kbId: "", hours: 0.5, totalDays: 1 },
  });
  let completed = false;
  vi.mocked(apiJson).mockImplementation(async (path) => path.endsWith("/agents")
    ? { status: completed ? "completed" : "awaiting_confirmation", pending: interrupt, events: [] } : []);
  vi.mocked(streamSse)
    .mockImplementationOnce(async function* () {
      yield { event: "error", data: { code: "PLAN_EDIT_INVALID", message: "第 1 天超出学习时长上限。" } };
    })
    .mockImplementationOnce(async function* () {
      completed = true;
      yield { event: "done", data: { thread_id: thread, result: { plan_id: "saved" } } };
    });

  const view = render(<PlansPage />);
  const title = () => screen.getByRole("textbox", { name: "第 1 天任务 1 标题" });
  const minutes = () => screen.getByRole("spinbutton", { name: /第 1 天任务 1/ });
  await screen.findByDisplayValue("原任务");
  fireEvent.change(title(), { target: { value: "我的独立练习" } });
  fireEvent.change(minutes(), { target: { value: "45" } });
  fireEvent.click(screen.getByRole("button", { name: "确认并保存修改后的计划" }));
  expect(await screen.findByText("第 1 天超出学习时长上限。")).toBeInTheDocument();
  expect(minutes()).toHaveValue(45);
  expect(title()).toHaveValue("我的独立练习");
  expect(readPendingPlan("learner")?.status).toBe("await_confirm");
  view.unmount();

  render(<PlansPage />);
  await screen.findByDisplayValue("我的独立练习");
  expect(minutes()).toHaveValue(45);
  fireEvent.click(screen.getByRole("button", { name: "恢复原草案" }));
  expect(title()).toHaveValue("原任务");
  expect(minutes()).toHaveValue(10);
  fireEvent.change(minutes(), { target: { value: "25" } });
  fireEvent.click(screen.getByRole("button", { name: "确认并保存修改后的计划" }));
  await waitFor(() => expect(readPendingPlan("learner")).toBeNull());
  const sent = vi.mocked(streamSse).mock.calls[1];
  expect(sent[0]).toBe(interrupt.resume_url);
  expect(sent[1]).toMatchObject({ value: { approved: true, plan: { stages: [
    { days: [{ tasks: [{ title: "原任务", minutes: 25 }] }] },
  ] } } });
});

it("restores a draft on its course creation link and opens the saved course plan", async () => {
  const thread = "plan:learner:course";
  const interrupt: GraphInterruptData = {
    kind: "plan_confirm", thread_id: thread, resume_url: `/api/threads/${thread}/resume`,
    plan_mode: "course_bound",
    plan: { stages: [{ name: "Agent 工具调用", days: [{ day: 1, tasks: [{
      task_id: "t1", title: "验证工具参数", minutes: 20, kc_names: ["工具调用"], status: "pending",
    }] }] }] },
  };
  params.set("create", "1");
  params.set("mode", "course_bound");
  params.set("kb", "agent-course");
  params.set("from", "/courses/agent-course?tab=plan&plan_id=original");
  writePendingPlan("learner", {
    thread_id: thread, status: "await_confirm", startedAt: Date.now(), interrupt,
    form: {
      goal: "学会工具调用", currentLevel: "", targetOutcome: "", successCriteria: "",
      planMode: "course_bound", kbId: "agent-course", hours: 0.5, totalDays: 1,
    },
  });
  vi.mocked(apiJson).mockImplementation(async (path) => path.endsWith("/agents")
    ? { status: "awaiting_confirmation", pending: interrupt, events: [] } : []);
  vi.mocked(streamSse).mockImplementationOnce(async function* () {
    yield { event: "done", data: { thread_id: thread, result: { plan_id: "saved-agent-plan" } } };
  });

  try {
    render(<PlansPage />);
    const confirm = await screen.findByRole("button", { name: "确认并保存计划" });
    expect(screen.queryByRole("textbox", { name: /一句话目标/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /返回课程计划/ })).toHaveAttribute("href", "/courses/agent-course?tab=plan&plan_id=original");
    fireEvent.click(confirm);
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/courses/agent-course?tab=plan&plan_id=saved-agent-plan"));
    expect(vi.mocked(streamSse).mock.calls[0][0]).toBe(interrupt.resume_url);
  } finally {
    for (const key of ["create", "mode", "kb", "from"]) params.delete(key);
    clearPendingPlan("learner");
  }
});

it("opens saved plans at a URL that stays on the list after a refresh", async () => {
  params.set("create", "1");
  params.set("mode", "goal_only");
  vi.mocked(apiJson).mockImplementation(async (path) => {
    if (path === "/api/plans") return [{
      id: "existing", goal: "已有学习计划", plan_mode: "goal_only", status: "active",
      created_at: "2026-11-22T00:00:00Z", budget_hours: 1,
    }];
    if (path.endsWith("/agents")) return { events: [] };
    if (path.endsWith("/existing")) return null;
    return [];
  });

  try {
    const view = render(<PlansPage />);
    const exit = await screen.findByRole("button", { name: "查看我的计划" });
    expect(screen.getByRole("textbox", { name: /一句话目标/ })).toBeInTheDocument();
    expect(screen.queryByText("我的计划", { exact: true })).not.toBeInTheDocument();

    fireEvent.click(exit);
    expect(router.replace).toHaveBeenCalledWith("/plans");
    await screen.findByText("我的计划", { exact: true });
    view.unmount();
    params.delete("create");
    params.delete("mode");
    render(<PlansPage />);
    await screen.findByText("已有学习计划", { selector: "button span" });
    expect(screen.queryByRole("textbox", { name: /一句话目标/ })).not.toBeInTheDocument();
  } finally {
    params.delete("create");
    params.delete("mode");
  }
});

it.each(["pending", "saved"] as const)("recovers an interrupted confirmation when publication is %s", async (status) => {
  const thread = "plan:learner:recoverable";
  const resumeUrl = `/api/threads/${thread}/resume`;
  const interrupt: GraphInterruptData = {
    kind: "plan_confirm",
    thread_id: thread,
    resume_url: resumeUrl,
    plan: { stages: [] },
  };
  writePendingPlan("learner", {
    thread_id: thread, status: "resuming", startedAt: Date.now(), interrupt,
    form: {
      goal: "学习工具调用", currentLevel: "", targetOutcome: "", successCriteria: "",
      planMode: "course_bound", kbId: "agent-course", hours: 1, totalDays: 2,
    },
  });
  const saved = { status: "saved", plan_id: "saved-once", kb_id: "agent-course" };
  vi.mocked(apiJson).mockImplementation(async (path) => path.endsWith("/agents")
    ? { status: "completed", events: [], plan_delivery: status === "pending" ? { status } : saved }
    : []);
  vi.mocked(streamSse).mockImplementationOnce(async function* () {
    yield { event: "done", data: { thread_id: thread, result: saved } };
  });

  try {
    render(<PlansPage />);
    if (status === "pending") {
      const save = await screen.findByRole("button", { name: "保存已确认的计划" });
      expect(readPendingPlan("learner")?.thread_id).toBe(thread);
      fireEvent.click(save);
    }
    await waitFor(() => expect(router.push).toHaveBeenCalledWith("/courses/agent-course?tab=plan&plan_id=saved-once"));
    expect(readPendingPlan("learner")).toBeNull();
    if (status === "pending") {
      expect(vi.mocked(streamSse).mock.calls[0][0]).toBe(`/api/threads/${encodeURIComponent(thread)}/resume`);
      expect(vi.mocked(streamSse).mock.calls[0][1]).toEqual({ value: { approved: true } });
    } else {
      expect(streamSse).not.toHaveBeenCalled();
    }
  } finally {
    clearPendingPlan("learner");
  }
});

it.each([
  ["superseded", "已有更新确认的计划，这份旧计划不会替换当前计划。"],
  ["rejected", "计划无法发布，请检查课程范围和计划内容后重新制定。"],
  ["expired", "这份计划草案已过期，请重新制定计划。"],
] as const)("clears obsolete local recovery and retry actions when publication is %s", async (status, message) => {
  const thread = "plan:learner:obsolete";
  writePendingPlan("learner", {
    thread_id: thread, status: "resuming", startedAt: Date.now(),
    interrupt: { kind: "plan_confirm", thread_id: thread, resume_url: `/api/threads/${thread}/resume`, plan: { stages: [] } },
    form: { goal: "学习工具调用", currentLevel: "", targetOutcome: "", successCriteria: "",
      planMode: "goal_only", kbId: "", hours: 1, totalDays: 2 },
  });
  vi.mocked(apiJson).mockImplementation(async (path) => path.endsWith("/agents")
    ? { status: "completed", events: [], plan_delivery: { status } } : []);
  try {
    render(<PlansPage />);
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(readPendingPlan("learner")).toBeNull();
    expect(screen.queryByRole("button", { name: "保存已确认的计划" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试上次生成" })).not.toBeInTheDocument();
    expect(streamSse).not.toHaveBeenCalled();
  } finally {
    clearPendingPlan("learner");
  }
});

it("requires an explicit legacy confirmation and stops recovery after a superseded SSE result", async () => {
  const thread = "plan:learner:legacy";
  writePendingPlan("learner", {
    thread_id: thread, status: "resuming", startedAt: Date.now(),
    interrupt: { kind: "plan_confirm", thread_id: thread, resume_url: `/api/threads/${thread}/resume`, plan: { stages: [] } },
    form: { goal: "学习工具调用", currentLevel: "", targetOutcome: "", successCriteria: "",
      planMode: "goal_only", kbId: "", hours: 1, totalDays: 2 },
  });
  vi.mocked(apiJson).mockImplementation(async (path) => path.endsWith("/agents")
    ? { status: "completed", events: [], plan_delivery: { status: "pending", confirmation_required: true } } : []);
  vi.mocked(streamSse).mockImplementationOnce(async function* () {
    yield { event: "error", data: { code: "PLAN_CONFIRMATION_SUPERSEDED", message: "旧确认已被替代" } };
  });
  try {
    render(<PlansPage />);
    const confirm = await screen.findByRole("button", { name: "再次确认并保存此计划" });
    expect(screen.getByText("请再次确认要使用这份计划。保存成功后，它会成为当前计划。")).toBeInTheDocument();
    expect(streamSse).not.toHaveBeenCalled();
    fireEvent.click(confirm);
    expect(await screen.findByText("已有更新确认的计划，这份旧计划不会替换当前计划。")).toBeInTheDocument();
    expect(readPendingPlan("learner")).toBeNull();
    expect(screen.queryByRole("button", { name: "重试上次生成" })).not.toBeInTheDocument();
    expect(streamSse).toHaveBeenCalledTimes(1);
    expect(vi.mocked(streamSse).mock.calls[0].slice(0, 2)).toEqual([
      `/api/threads/${encodeURIComponent(thread)}/resume`, { value: { approved: true } },
    ]);
  } finally {
    clearPendingPlan("learner");
  }
});

it("keeps an owned older server draft until the backend validates its lifecycle", async () => {
  const thread = "plan:learner:older-valid";
  const interrupt: GraphInterruptData = {
    kind: "plan_confirm", thread_id: thread, resume_url: `/api/threads/${thread}/resume`,
    plan: { stages: [] },
  };
  const cache = {
    thread_id: thread, status: "resuming" as const, startedAt: Date.now() - 8 * 24 * 60 * 60 * 1000, interrupt,
    form: { goal: "学习工具调用", currentLevel: "", targetOutcome: "", successCriteria: "",
      planMode: "goal_only" as const, kbId: "", hours: 1, totalDays: 2 },
  };
  writePendingPlan("learner", cache);
  expect(readPendingPlan("learner")?.thread_id).toBe(thread);
  writePendingPlan("another-user", cache);
  expect(readPendingPlan("another-user")).toBeNull();
  vi.mocked(apiJson).mockImplementation(async (path) => path.endsWith("/agents")
    ? { status: "completed", events: [], plan_delivery: { status: "pending" } } : []);
  try {
    render(<PlansPage />);
    expect(await screen.findByRole("button", { name: "保存已确认的计划" })).toBeInTheDocument();
    expect(vi.mocked(apiJson).mock.calls.some(([path]) => path.endsWith(`/api/threads/${encodeURIComponent(thread)}/agents`))).toBe(true);
    expect(streamSse).not.toHaveBeenCalled();
  } finally {
    clearPendingPlan("learner");
    clearPendingPlan("another-user");
  }
});
