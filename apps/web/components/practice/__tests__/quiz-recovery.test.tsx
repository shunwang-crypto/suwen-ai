import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { QuizTab } from "@/components/practice/quiz-tab";
import { pendingQuizKey, readPendingQuiz } from "@/components/quiz/quiz-parts";
import { apiJson } from "@/lib/api";
import { streamSse } from "@/lib/sse";

const stubs = vi.hoisted(() => ({
  user: { id: "owner" },
  focus: { setProgress: vi.fn(), setTitle: vi.fn(), setActions: vi.fn() },
  router: { push: vi.fn() },
}));
vi.mock("next/navigation", () => ({ useRouter: () => stubs.router }));
vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ user: stubs.user }) }));
vi.mock("@/components/focus/focus-shell", () => ({ useFocusSession: () => stubs.focus }));
vi.mock("@/lib/api", async (original) => ({ ...await original<typeof import("@/lib/api")>(), apiJson: vi.fn() }));
vi.mock("@/lib/sse", () => ({ streamSse: vi.fn() }));

const thread = "quiz:owner:original";
const blueprint = { items: [{ kc_name: "加法", type: "single", difficulty: "easy" }], summary: "基础" };
function savedConfirmation() {
  localStorage.setItem(pendingQuizKey("owner"), JSON.stringify({
    status: "resuming", topic: "加法", startedAt: Date.now(), requestBody: { topic: "加法" },
    interrupt: { kind: "blueprint_confirm", thread_id: thread, resume_url: `/api/threads/${thread}/resume`, blueprint },
  }));
}
function responses(task: unknown) {
  vi.mocked(apiJson).mockImplementation(async (path) => {
    if (path.includes("/agents")) return task as never;
    if (path.includes("weak-points")) return { weak_points: [] } as never;
    if (path.includes("practice/next")) return null as never;
    return [] as never;
  });
}
beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  window.history.replaceState({}, "", "/quiz");
  vi.mocked(streamSse).mockImplementation(async function* () { yield { event: "error", data: { code: "TEST_STOP", message: "controlled" } }; });
});

it("recovers an interrupted confirmation and retries the original thread", async () => {
  savedConfirmation();
  responses({ status: "failed", failure_code: "HARNESS_INTERRUPTED", pending: null });
  render(<QuizTab />);
  const retry = await screen.findByRole("button", { name: "重试" }, { timeout: 3500 });
  expect(readPendingQuiz("owner")?.recoveryThreadId).toBe(thread);
  expect(readPendingQuiz("owner")?.interrupt).toBeUndefined();
  fireEvent.click(retry);
  await waitFor(() => expect(streamSse).toHaveBeenCalledWith(`/api/threads/${encodeURIComponent(thread)}/retry`, {}, expect.anything()));
});

it("replays a completed result after leaving instead of generating another quiz", async () => {
  savedConfirmation();
  responses({ status: "completed", pending: null });
  render(<QuizTab />);
  await waitFor(() => expect(streamSse).toHaveBeenCalledWith(`/api/threads/${thread}/resume`, { value: { approved: true } }, expect.anything()), { timeout: 3500 });
  expect(streamSse).not.toHaveBeenCalledWith("/api/quiz", expect.anything(), expect.anything());
});

it("keeps the server's unconfirmed blueprint available for real user confirmation", async () => {
  savedConfirmation();
  responses({ status: "failed", pending: { blueprint } });
  render(<QuizTab />);
  await waitFor(() => expect(readPendingQuiz("owner")?.status).toBe("await_confirm"), { timeout: 3500 });
  expect(readPendingQuiz("owner")?.interrupt?.blueprint).toEqual(blueprint);
  expect(streamSse).not.toHaveBeenCalled();
});


it("aborts the HTTP stream when the practice page unmounts", async () => {
  savedConfirmation();
  responses({ status: "completed", pending: null });
  let signal: AbortSignal | undefined;
  vi.mocked(streamSse).mockImplementation(async function* (_path, _body, options) {
    signal = options?.signal;
    await new Promise<void>((resolve) => signal?.addEventListener("abort", () => resolve(), { once: true }));
  });
  const view = render(<QuizTab />);
  await waitFor(() => expect(signal).toBeDefined(), { timeout: 3500 });
  view.unmount();
  expect(signal?.aborted).toBe(true);
});
