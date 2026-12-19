"use client";

import Link from "next/link";
import { Ellipsis, ExternalLink, MessageSquarePlus, Pencil, Pin, Trash2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { CourseEditor } from "@/components/courses/course-editor";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { ErrorBanner } from "@/components/common";
import { ApiError, apiJson } from "@/lib/api";
import { coursesChanged, pinnedCoursesKey } from "@/lib/course-workspaces";
import { useHydratedLocalStorage, type StorageCodec } from "@/lib/use-hydrated-local-storage";

export type CourseChoice = { id: string; name: string; subject?: string; writable?: boolean };
export const EMPTY_COURSE_PINS: string[] = [];
export const coursePinsCodec: StorageCodec<string[]> = {
  parse(raw) { const value: unknown = JSON.parse(raw); return Array.isArray(value) ? value.filter((id): id is string => typeof id === "string") : []; },
  serialize: JSON.stringify,
};

export function CourseActions({ course, userId, onChanged }: { course: CourseChoice; userId?: string; onChanged?: () => void }) {
  const [position, setPosition] = useState<{ left: number; top: number } | null>(null);
  const [editing, setEditing] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pins, setPins] = useHydratedLocalStorage(pinnedCoursesKey(userId ?? "anonymous"), EMPTY_COURSE_PINS, coursePinsCodec);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const pinned = pins.includes(course.id);
  const close = () => { setPosition(null); trigger.current?.focus(); };
  useEffect(() => {
    if (!position) return;
    menu.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
    function outside(event: PointerEvent) {
      if (event.target instanceof Node && !menu.current?.contains(event.target) && !trigger.current?.contains(event.target)) setPosition(null);
    }
    const move = () => setPosition(null);
    document.addEventListener("pointerdown", outside); window.addEventListener("resize", move); window.addEventListener("scroll", move, true);
    return () => { document.removeEventListener("pointerdown", outside); window.removeEventListener("resize", move); window.removeEventListener("scroll", move, true); };
  }, [position]);
  async function remove() {
    if (busy) return;
    setBusy(true); setError(null);
    try {
      await apiJson(`/api/kb/${course.id}`, { method: "DELETE" });
      setPins((current) => current.filter((id) => id !== course.id));
      setDeleting(false); coursesChanged(); onChanged?.();
    } catch (err) { setError(err instanceof ApiError ? err.message : "删除课程失败，请重试"); }
    finally { setBusy(false); }
  }
  return <>
    <button ref={trigger} type="button" aria-label={`管理课程：${course.name}`} aria-haspopup="menu" aria-expanded={Boolean(position)}
      onClick={() => { if (position) { close(); return; } const rect = trigger.current!.getBoundingClientRect(); setPosition({ left: Math.max(8, Math.min(rect.right - 208, window.innerWidth - 216)), top: Math.min(rect.bottom + 4, window.innerHeight - 260) }); }}
      className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-ink-muted hover:bg-surface-muted focus-visible:ring-2 focus-visible:ring-brand-300"><Ellipsis className="h-4 w-4" aria-hidden /></button>
    {position && createPortal(<div ref={menu} role="menu" aria-label={`${course.name}的课程操作`} style={position} className="fixed z-[80] w-52 rounded-xl border border-line bg-white p-1.5 shadow-xl"
      onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); close(); } if (event.key === "ArrowDown" || event.key === "ArrowUp") { event.preventDefault(); const items = Array.from(menu.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []); const at = items.indexOf(document.activeElement as HTMLElement); items[(at + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length]?.focus(); } }}>
      <Link role="menuitem" onClick={close} href={`/courses/${course.id}?tab=chats`} className="flex items-center gap-2 rounded-lg px-3 py-2 text-body-sm hover:bg-surface-muted"><ExternalLink className="h-4 w-4" />打开课程工作区</Link>
      <Link role="menuitem" onClick={close} href={`/chat?new=1&kb=${encodeURIComponent(course.id)}`} className="flex items-center gap-2 rounded-lg px-3 py-2 text-body-sm hover:bg-surface-muted"><MessageSquarePlus className="h-4 w-4" />在课程中新对话</Link>
      {userId && <button type="button" role="menuitem" onClick={() => { setPins((current) => pinned ? current.filter((id) => id !== course.id) : [...current, course.id]); close(); }} className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-body-sm hover:bg-surface-muted"><Pin className="h-4 w-4" />{pinned ? "取消置顶课程" : "置顶课程"}</button>}
      {course.writable !== false && <><div className="my-1 border-t border-line" /><button type="button" role="menuitem" onClick={() => { close(); setError(null); setEditing(true); }} className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-body-sm hover:bg-surface-muted"><Pencil className="h-4 w-4" />编辑课程</button><button type="button" role="menuitem" onClick={() => { close(); setError(null); setDeleting(true); }} className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-body-sm text-danger-600 hover:bg-red-50"><Trash2 className="h-4 w-4" />删除课程</button></>}
    </div>, document.body)}
    {editing && <CourseEditor course={{ ...course, subject: course.subject ?? "general" }} onClose={() => { setEditing(false); trigger.current?.focus(); }} onSaved={() => { setEditing(false); onChanged?.(); trigger.current?.focus(); }} />}
    {error && <div role="alert" className="fixed bottom-4 left-1/2 z-[100] w-[min(90vw,420px)] -translate-x-1/2"><ErrorBanner message={error} onClose={() => setError(null)} /></div>}
    <ConfirmDialog open={deleting} title={`删除“${course.name}”？`} description="课程教材及知识点将被删除，原对话记录保留。此操作不能撤销。" destructive busy={busy} confirmLabel="删除课程" onCancel={() => { if (!busy) { setDeleting(false); setError(null); } }} onConfirm={() => void remove()} />
  </>;
}
