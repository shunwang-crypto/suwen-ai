import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, parseErrorResponse } from "@/lib/api";
import { pollDelay, readWithPollRetry } from "@/lib/polling";

afterEach(() => vi.useRealTimers());

describe("status polling", () => {
  it("waits for Retry-After before reading status again", async () => {
    vi.useFakeTimers();
    const error = await parseErrorResponse(new Response('{"code":"RATE_LIMITED"}', {
      status: 429, headers: { "Retry-After": "8" },
    }));
    const read = vi.fn().mockRejectedValueOnce(error).mockResolvedValueOnce("ready");
    const pending = readWithPollRetry(read, () => true);
    await vi.advanceTimersByTimeAsync(7_999);
    expect(read).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    await expect(pending).resolves.toBe("ready");
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("backs off on transient errors and stops when the view changes", async () => {
    vi.useFakeTimers();
    const error = new ApiError(503, "UNAVAILABLE", "暂时不可用");
    expect(pollDelay(error, 2)).toBeGreaterThan(pollDelay(error, 1));
    const read = vi.fn().mockRejectedValue(error);
    let current = true;
    const pending = readWithPollRetry(read, () => current);
    await vi.advanceTimersByTimeAsync(1);
    current = false;
    await vi.runAllTimersAsync();
    await expect(pending).resolves.toBeUndefined();
    expect(read).toHaveBeenCalledTimes(1);
  });

  it("returns a permanent error without scheduling a retry", async () => {
    const error = new ApiError(404, "NOT_FOUND", "资源不存在");
    const read = vi.fn().mockRejectedValue(error);
    await expect(readWithPollRetry(read, () => true)).rejects.toBe(error);
    expect(read).toHaveBeenCalledTimes(1);
  });
});
