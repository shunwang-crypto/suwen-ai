"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { ApiError, apiJson } from "@/lib/api";
import { MessageSquarePlus } from "lucide-react";
import { Card, EmptyState, ErrorBanner, SkeletonList, fmtDateTime } from "@/components/common";
import { filterChatSessions } from "@/lib/chat-session-filters";
import type { SessionOut } from "@/lib/types";
import { useApiResource } from "@/lib/use-api-resource";

export function CourseChatsTab({ kbId }: { kbId: string }) {
  const path = `/api/chat/sessions?course_id=${encodeURIComponent(kbId)}&limit=51`;
  const sessions = useApiResource<SessionOut[]>(path, { errorMessage: "课程对话加载失败" });
  const epoch = useRef(0);
  const [older, setOlder] = useState<{ kbId: string; rows: SessionOut[]; more: boolean } | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<string | null>(null);
  const extra = older?.kbId === kbId ? older.rows : [];
  const rows = filterChatSessions(Array.from(new Map([...(sessions.data ?? []).slice(0, 50), ...extra].map((row) => [row.id, row])).values()), "all", kbId, "");
  const more = older?.kbId === kbId ? older.more : (sessions.data?.length ?? 0) > 50;
  useEffect(() => { epoch.current += 1; setOlder(null); setMoreError(null); setLoadingMore(false); }, [kbId, sessions.data]); // eslint-disable-line react-hooks/set-state-in-effect -- new first page retires old pagination
  async function loadMore() {
    if (loadingMore || !rows.length) return;
    const version = epoch.current;
    const last = rows.at(-1)!;
    setLoadingMore(true); setMoreError(null);
    try {
      const page = await apiJson<SessionOut[]>(`${path}&before=${encodeURIComponent(last.updated_at)}&before_id=${encodeURIComponent(last.id)}`);
      if (version !== epoch.current) return;
      setOlder((current) => ({ kbId, rows: [...(current?.kbId === kbId ? current.rows : []), ...page.slice(0, 50)], more: page.length > 50 }));
    } catch (error) { if (version === epoch.current) setMoreError(error instanceof ApiError ? error.message : "加载更多对话失败，请重试"); }
    finally { if (version === epoch.current) setLoadingMore(false); }
  }
  return <section aria-label="课程对话">
    <div className="mb-4 flex items-center justify-between gap-3"><div><h2 className="text-base font-semibold">课程对话</h2><p className="mt-1 text-body-sm text-ink-muted">围绕这门课程保留讨论、提问和辅导记录。</p></div><Link href={`/chat?new=1&kb=${encodeURIComponent(kbId)}`} className="inline-flex shrink-0 items-center gap-2 rounded-lg bg-ink px-3 py-2 text-body-sm text-white"><MessageSquarePlus className="h-4 w-4" />新对话</Link></div>
    {sessions.error ? <ErrorBanner message={sessions.error} onRetry={sessions.reload} /> : sessions.loading ? <Card title="对话"><SkeletonList rows={3} /></Card> : rows.length ? <ul className="divide-y divide-line rounded-xl border border-line bg-white">{rows.map((row) => <li key={row.id}><Link href={`/chat?session=${encodeURIComponent(row.id)}`} className="flex items-center justify-between gap-3 rounded-xl px-4 py-3 hover:bg-surface-muted"><span className="min-w-0"><span className="block truncate text-body-sm font-medium">{row.title}</span><span className="mt-1 block text-caption text-ink-muted">{row.kind === "tutor" ? "辅导讲解" : "对话"}</span></span><span className="shrink-0 text-caption text-ink-muted">{fmtDateTime(row.updated_at)}</span></Link></li>)}</ul> : <EmptyState title="开始这门课的第一段对话" description="新对话会默认选择本课程的教材；已有对话也可以从侧栏菜单移入。" illustration="docs" />}
    {moreError && <ErrorBanner message={moreError} />}
    {more && <button type="button" disabled={loadingMore} onClick={() => void loadMore()} className="mt-4 w-full rounded-lg border border-line py-2 text-body-sm text-ink-muted">{loadingMore ? "正在加载…" : "加载更多对话"}</button>}
  </section>;
}
