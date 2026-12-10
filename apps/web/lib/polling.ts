import { ApiError } from "@/lib/api";

export function isRetryablePollError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status === 408 || error.status === 429 || error.status >= 500;
  }
  return error instanceof TypeError;
}

export function pollDelay(error: unknown, failures: number): number {
  const backoff = Math.min(25_000, 3_000 * 2 ** Math.min(failures - 1, 5));
  const retryAfter = error instanceof ApiError ? error.retryAfterMs ?? 0 : 0;
  return Math.max(retryAfter, Math.round(backoff * (1 + Math.random() * 0.2)));
}

export async function readWithPollRetry<T>(
  read: () => Promise<T>,
  isCurrent: () => boolean,
): Promise<T | undefined> {
  for (let failures = 0; isCurrent();) {
    try {
      const result = await read();
      return isCurrent() ? result : undefined;
    } catch (error) {
      if (!isCurrent()) return;
      failures += 1;
      if (failures >= 5 || !isRetryablePollError(error)) throw error;
      await new Promise<void>((resolve) => setTimeout(resolve, pollDelay(error, failures)));
    }
  }
}
