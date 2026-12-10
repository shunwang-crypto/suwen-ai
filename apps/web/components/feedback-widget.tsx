"use client";

// 反馈表单附带当前页面路径与最近一次 API 响应的 X-Request-ID。

import { useCallback, useState } from "react";
import { usePathname } from "next/navigation";

import { ApiError, apiJson } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";
import type { FeedbackCategory, FeedbackListResponse } from "@/lib/types";
import { useApiResource } from "@/lib/use-api-resource";

export const FEEDBACK_CATEGORY_LABELS: Record<FeedbackCategory, string> = {
  bug: "功能故障",
  answer_wrong: "AI 回答/判分有误",
  abuse: "不当内容",
  other: "其他",
};

// ---- 最近一次 X-Request-ID 捕获 ----
// lib/api.ts 归其他工作流所有，这里自包含地包一层全局 fetch 只读响应头；
// 主线若愿意可改为在 apiFetch 里记录一行并删除此包装。
let lastRequestId = "";

declare global {
  interface Window {
    __eduFeedbackRidPatched?: boolean;
  }
}

if (typeof window !== "undefined" && !window.__eduFeedbackRidPatched) {
  window.__eduFeedbackRidPatched = true; // HMR/重复挂载防双包
  const origFetch = window.fetch.bind(window);
  window.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const res = await origFetch(input, init);
    try {
      const rid = res.headers.get("X-Request-ID");
      if (rid) lastRequestId = rid;
    } catch {
      // opaque 响应等读不到头的场景：忽略
    }
    return res;
  }) as typeof fetch;
}

const STATUS_LABELS: Record<string, string> = {
  open: "处理中",
  closed: "已关闭",
};

function MyFeedbackList() {
  // 我的反馈列表（A5 收敛: useApiResource 派生）
  const listRes = useApiResource<FeedbackListResponse>("/api/feedback", {
    errorMessage: "反馈记录加载失败",
  });
  const items =
    listRes.data ? listRes.data.items : listRes.error ? [] : null;
  const error = listRes.error;

  if (items === null) {
    return <p className="py-4 text-center text-xs text-ink-muted">加载中…</p>;
  }
  if (error) {
    return <p className="py-4 text-center text-xs text-red-500">{error}</p>;
  }
  if (items.length === 0) {
    return <p className="py-4 text-center text-xs text-ink-muted">还没有提交过反馈</p>;
  }
  return (
    <ul className="max-h-64 space-y-2 overflow-y-auto pr-1">
      {items.map((it) => (
        <li key={it.id} className="rounded-xl border border-line px-3 py-2">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-ink-secondary">
              {FEEDBACK_CATEGORY_LABELS[it.category as FeedbackCategory] ?? it.category}
            </span>
            <span
              className={`rounded-full px-2 py-0.5 text-caption font-medium ${
                it.status === "closed"
                  ? "bg-surface-muted text-ink-muted"
                  : "bg-amber-50 text-amber-700"
              }`}
            >
              {STATUS_LABELS[it.status] ?? it.status}
            </span>
          </div>
          <p className="mt-1 break-words text-xs text-ink-secondary">{it.content}</p>
          <p className="mt-1 text-caption text-ink-muted">
            {new Date(it.created_at).toLocaleString("zh-CN")}
            {it.page_url && ` · ${it.page_url}`}
          </p>
        </li>
      ))}
    </ul>
  );
}

export function FeedbackWidget({ placement = "floating" }: { placement?: "floating" | "header" }) {
  const pathname = usePathname();
  const { status } = useAuth();
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<"submit" | "mine">("submit");
  const [category, setCategory] = useState<FeedbackCategory>("bug");
  const [content, setContent] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  const submit = useCallback(async () => {
    const value = content.trim();
    if (!value || busy) return;
    setBusy(true);
    setError(null);
    try {
      await apiJson("/api/feedback", {
        body: {
          category,
          content: value,
          page_url: window.location.pathname + window.location.search,
          request_id: lastRequestId,
        },
      });
      setDone(true);
      setContent("");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "提交失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  }, [category, content, busy]);

  const inHeader = placement === "header";
  const isChat = pathname === "/chat" || pathname.startsWith("/chat/");
  if (status !== "authed" || (isChat && !inHeader)) return null;

  return (
    <div className={inHeader ? "relative" : undefined}>
      <button
        type="button"
        onClick={() => {
          setOpen((v) => !v);
          setDone(false);
          setError(null);
        }}
        aria-label="提交反馈"
        title={inHeader ? "提交反馈" : undefined}
        aria-expanded={open}
        className={inHeader
          ? "flex h-9 w-9 items-center justify-center rounded-control text-ink-secondary transition-colors hover:bg-brand-50 hover:text-ink"
          : "fixed bottom-4 right-4 z-40 flex h-10 w-10 items-center justify-center rounded-full bg-ink text-sm font-semibold text-white shadow-lg shadow-black/15 transition-colors hover:bg-black sm:bottom-5 sm:right-5 sm:h-auto sm:w-auto sm:gap-1.5 sm:px-4 sm:py-2.5"}
      >
        <svg
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
          strokeLinejoin="round"
          className="h-4 w-4"
          aria-hidden
        >
          <path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5Z" />
        </svg>
        {!inHeader && <span className="hidden sm:inline">反馈</span>}
      </button>

      {open && (
        <div className={`z-40 w-[min(22rem,calc(100vw-2rem))] overflow-y-auto rounded-2xl border border-line bg-white p-4 shadow-xl motion-safe:animate-drawer-in ${inHeader
          ? "fixed right-4 top-14 max-h-[calc(100dvh-4rem)] [--drawer-from-y:-6px] sm:absolute sm:right-0 sm:top-[calc(100%+0.5rem)]"
          : "fixed bottom-16 right-4 max-h-[calc(100dvh-6rem)] [--drawer-from-y:6px] sm:bottom-20 sm:right-5 sm:w-[min(22rem,calc(100vw-2.5rem))]"}`}>
          <div className="mb-3 flex items-center justify-between">
            <div className="flex gap-1 rounded-xl bg-surface-muted p-1">
              {(
                [
                  ["submit", "提交反馈"],
                  ["mine", "我的反馈"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => setTab(key)}
                  className={`rounded-lg px-3 py-1 text-xs font-semibold transition-colors ${
                    tab === key
                      ? "bg-white text-indigo-700 shadow-sm"
                      : "text-ink-muted hover:text-ink-secondary"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={() => setOpen(false)}
              aria-label="关闭反馈弹窗"
              className="rounded-lg p-1 text-ink-muted hover:bg-surface-muted hover:text-ink-secondary"
            >
              ✕
            </button>
          </div>

          {tab === "mine" ? (
            <MyFeedbackList key={String(open)} />
          ) : done ? (
            <div className="py-6 text-center">
              <p className="text-sm font-semibold text-emerald-700">已收到你的反馈</p>
              <p className="mt-1 text-xs text-ink-muted">
                我们会尽快处理；进展可在「我的反馈」中查看。
              </p>
              <button
                type="button"
                onClick={() => setDone(false)}
                className="mt-3 rounded-xl border border-line-strong px-3.5 py-1.5 text-xs font-medium text-ink-secondary hover:bg-surface-muted"
              >
                再提一条
              </button>
            </div>
          ) : (
            <div className="space-y-2.5">
              <div className="flex flex-wrap gap-1.5">
                {(Object.keys(FEEDBACK_CATEGORY_LABELS) as FeedbackCategory[]).map(
                  (key) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setCategory(key)}
                      aria-pressed={category === key}
                      className={`rounded-full border px-2.5 py-1 text-xs font-medium transition-colors ${
                        category === key
                          ? "border-indigo-500 bg-indigo-50 text-indigo-700"
                          : "border-line text-ink-muted hover:border-line-strong"
                      }`}
                    >
                      {FEEDBACK_CATEGORY_LABELS[key]}
                    </button>
                  ),
                )}
              </div>
              <textarea
                value={content}
                onChange={(e) => setContent(e.target.value)}
                rows={4}
                maxLength={4000}
                placeholder="描述你遇到的问题（如 AI 答错了什么、哪里点不动）…"
                className="w-full resize-none rounded-xl border border-line-strong px-3 py-2 text-sm outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
              />
              {error && <p className="text-xs text-red-600">{error}</p>}
              <div className="flex items-center justify-between gap-2">
                <p className="min-w-0 truncate text-caption text-ink-muted">
                  将附带页面路径{lastRequestId ? "与最近请求 ID" : ""}，便于排查
                </p>
                <button
                  type="button"
                  disabled={busy || !content.trim()}
                  onClick={() => void submit()}
                  className="shrink-0 rounded-xl bg-indigo-600 px-4 py-1.5 text-sm font-semibold text-white hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {busy ? "提交中…" : "提交"}
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
