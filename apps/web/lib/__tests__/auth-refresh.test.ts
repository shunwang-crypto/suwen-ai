import { afterEach, beforeEach, expect, it, vi } from "vitest";

beforeEach(() => vi.resetModules());
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

it("deduplicates competing refresh calls in one tab", async () => {
  const response = deferred<Response>();
  const fetch = vi.fn(() => response.promise);
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("navigator", {});
  const api = await import("../api");
  const first = api.refreshAccessToken();
  const second = api.refreshAccessToken();
  expect(fetch).toHaveBeenCalledTimes(1);
  response.resolve(Response.json({ access_token: "test-token" }));
  expect(await first).toBe(true);
  expect(await second).toBe(true);
  expect(api.getAccessToken()).toBe("test-token");
});

it("waits for the same-origin browser lock before sending a refresh", async () => {
  const lock = deferred<boolean>();
  let rotate!: () => Promise<boolean>;
  const request = vi.fn((_name: string, callback: () => Promise<boolean>) => {
    rotate = callback;
    return lock.promise;
  });
  const fetch = vi.fn(async () => Response.json({ access_token: "test-token" }));
  vi.stubGlobal("navigator", { locks: { request } });
  vi.stubGlobal("fetch", fetch);
  const api = await import("../api");
  const refresh = api.refreshAccessToken();
  expect(request).toHaveBeenCalledWith("suwen-auth-refresh", expect.any(Function));
  expect(fetch).not.toHaveBeenCalled();
  lock.resolve(await rotate());
  expect(await refresh).toBe(true);
});

it("does not restore an old account token after auth state is cleared", async () => {
  const response = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => response.promise));
  vi.stubGlobal("navigator", {});
  const api = await import("../api");
  const refresh = api.refreshAccessToken();
  api.setAccessToken(null);
  response.resolve(Response.json({ access_token: "old-account-token" }));
  expect(await refresh).toBe(false);
  expect(api.getAccessToken()).toBeNull();
});

it("retries a recent rotation conflict once with the browser cookie", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ code: "REFRESH_ALREADY_ROTATED" }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ access_token: "current-token" }));
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("navigator", {});
  const api = await import("../api");
  const refresh = api.refreshAccessToken();
  await vi.advanceTimersByTimeAsync(100);
  expect(await refresh).toBe(true);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls.every(([, options]) => options.credentials === "include")).toBe(true);
});
