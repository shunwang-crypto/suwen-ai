import { apiJson } from "@/lib/api";
import { readWithPollRetry } from "@/lib/polling";
import type { ChatRunStatusOut, MessageOut } from "@/lib/types";
import { wait } from "./view-helpers";

export function readChatRun(id: string, isCurrent: () => boolean, signal?: AbortSignal) {
  return readWithPollRetry(
    () => apiJson<ChatRunStatusOut>(`/api/chat/sessions/${id}/run`, { signal }),
    isCurrent,
  );
}

export async function recoverChatHistory(
  id: string,
  isCurrent: () => boolean,
  options: { signal?: AbortSignal; runWasRunning?: boolean } = {},
): Promise<MessageOut[] | undefined> {
  if (options.runWasRunning) await wait(2_000);
  while (isCurrent()) {
    const run = await readChatRun(id, isCurrent, options.signal);
    if (!run) return;
    if (run.status === "idle") break;
    await wait(2_000);
  }

  // 停止生成时，已接收内容的持久化可能略晚于运行状态结束。
  let history: MessageOut[] | undefined;
  for (let attempt = 0; attempt < 5 && isCurrent(); attempt += 1) {
    history = await readWithPollRetry(
      () => apiJson<MessageOut[]>(`/api/chat/sessions/${id}/messages`, { signal: options.signal }),
      isCurrent,
    );
    if (!history || history.at(-1)?.role === "assistant" || attempt === 4) break;
    await wait(250 * (attempt + 1));
  }
  return isCurrent() ? history : undefined;
}
