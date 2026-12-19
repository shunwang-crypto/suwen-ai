"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { apiJson } from "@/lib/api";
import { COURSES_CHANGED_EVENT, pinnedCoursesKey } from "@/lib/course-workspaces";
import { useHydratedLocalStorage, type StorageCodec } from "@/lib/use-hydrated-local-storage";
import type { KbOut } from "@/lib/types";

const cachedCourses = new Map<string, KbOut[]>();
const EMPTY_IDS: string[] = [];
const idsCodec: StorageCodec<string[]> = {
  parse(raw) { const value: unknown = JSON.parse(raw); return Array.isArray(value) ? value.filter((id): id is string => typeof id === "string") : []; },
  serialize: JSON.stringify,
};
const rawCodec: StorageCodec<string> = { parse: (raw) => raw, serialize: (value) => value };

export function RecentCourses({ userId, pathname, onNavigate }: { userId: string | undefined; pathname: string; onNavigate?: () => void }) {
  const [recent] = useHydratedLocalStorage(`suwen:recent-courses:${userId}`, EMPTY_IDS, idsCodec);
  const [pins] = useHydratedLocalStorage(pinnedCoursesKey(userId ?? "anonymous"), EMPTY_IDS, idsCodec);
  const [legacy] = useHydratedLocalStorage(`suwen:last-knowledge-base:${userId}`, "", rawCodec);
  const [snapshot, setSnapshot] = useState(() => ({ userId, courses: userId ? cachedCourses.get(userId) ?? null : null }));
  const [reload, setReload] = useState(0);
  useEffect(() => {
    const changed = () => setReload((value) => value + 1);
    window.addEventListener(COURSES_CHANGED_EVENT, changed);
    return () => window.removeEventListener(COURSES_CHANGED_EVENT, changed);
  }, []);
  useEffect(() => {
    if (!userId) return;
    let current = true;
    void apiJson<KbOut[]>("/api/kb").then((list) => {
      if (!current) return;
      cachedCourses.set(userId, list); setSnapshot({ userId, courses: list });
    }).catch(() => { if (current) setSnapshot({ userId, courses: cachedCourses.get(userId) ?? [] }); });
    return () => { current = false; };
  }, [userId, reload]);
  const kbs = snapshot.userId === userId ? snapshot.courses : null;
  const ids = Array.from(new Set([...pins, ...(recent.length ? recent : legacy ? [legacy] : [])]));
  const courses = ids.map((id) => kbs?.find((kb) => kb.id === id)).filter((kb): kb is KbOut => Boolean(kb));
  if (!userId || !courses.length) return null;
  return <ul className="mt-0.5 space-y-0.5">{courses.map((kb) => {
    const active = pathname === `/courses/${kb.id}` || pathname.startsWith(`/courses/${kb.id}/`);
    return <li key={kb.id}><Link href={`/courses/${kb.id}?tab=chats`} onClick={onNavigate} title={kb.name} className={`flex h-7 items-center gap-2 truncate rounded-control py-1 pl-8 pr-2.5 text-[12.5px] ${active ? "bg-brand-50 font-medium text-ink" : "text-ink-muted hover:bg-surface-muted hover:text-ink-secondary"}`}><span className="truncate">{kb.name}</span>{pins.includes(kb.id) && <span aria-label="已置顶课程" className="ml-auto text-ink-muted">⌖</span>}</Link></li>;
  })}</ul>;
}
