"use client";

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { createPortal } from "react-dom";
import { FolderPlus, X } from "lucide-react";

import { ErrorBanner, Spinner } from "@/components/common";
import { ApiError, apiJson } from "@/lib/api";
import { coursesChanged } from "@/lib/course-workspaces";
import type { KbOut } from "@/lib/types";

export function CourseEditor({ course, onClose, onSaved }: {
  course?: Pick<KbOut, "id" | "name" | "subject">;
  onClose: () => void;
  onSaved: (course: KbOut) => void;
}) {
  const [name, setName] = useState(course?.name ?? "");
  const [subject, setSubject] = useState(course?.subject === "general" ? "" : course?.subject ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const titleId = useId();
  const formRef = useRef<HTMLFormElement>(null);
  const nameRef = useRef<HTMLInputElement>(null);
  const restore = useRef<HTMLElement | null>(null);
  useEffect(() => {
    restore.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    nameRef.current?.focus();
    return () => { if (restore.current?.isConnected) restore.current.focus(); };
  }, []);
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!name.trim() || busy) return;
    setBusy(true); setError(null);
    try {
      const result = await apiJson<KbOut>(course ? `/api/kb/${course.id}` : "/api/kb", {
        method: course ? "PATCH" : "POST", body: { name: name.trim(), subject: subject.trim() || "general" },
      });
      coursesChanged(); onSaved(result);
    } catch (err) { setError(err instanceof ApiError ? err.message : "保存课程失败，请重试"); }
    finally { setBusy(false); }
  }
  return createPortal(<div className="fixed inset-0 z-[90] flex items-center justify-center bg-black/30 p-4" onMouseDown={(event) => { if (event.target === event.currentTarget && !busy) onClose(); }}>
    <form ref={formRef} role="dialog" aria-modal="true" aria-labelledby={titleId} onSubmit={(event) => void save(event)}
      className="w-full max-w-md rounded-2xl border border-line bg-white p-6 shadow-xl"
      onKeyDown={(event) => {
        if (event.key === "Escape") { event.stopPropagation(); if (!busy) onClose(); }
        if (event.key === "Tab") {
          const items = Array.from(formRef.current?.querySelectorAll<HTMLElement>('button:not([disabled]), input:not([disabled])') ?? []);
          if (event.shiftKey && document.activeElement === items[0]) { event.preventDefault(); items.at(-1)?.focus(); }
          else if (!event.shiftKey && document.activeElement === items.at(-1)) { event.preventDefault(); items[0]?.focus(); }
        }
      }}>
      <header className="mb-5 flex items-center gap-3"><span className="rounded-xl bg-brand-50 p-2.5 text-brand-700"><FolderPlus className="h-5 w-5" aria-hidden /></span><h2 id={titleId} className="flex-1 text-lg font-semibold">{course ? "编辑课程" : "新建课程"}</h2><button type="button" disabled={busy} aria-label="关闭" onClick={onClose} className="rounded-md p-1 text-ink-muted hover:bg-surface-muted"><X className="h-5 w-5" /></button></header>
      <p className="mb-4 text-body-sm text-ink-muted">把教材、相关对话和学习计划放在一起。</p>
      {error && <div className="mb-3"><ErrorBanner message={error} /></div>}
      <label className="mb-4 block text-body-sm font-medium">课程名称<input ref={nameRef} value={name} onChange={(event) => setName(event.target.value)} required maxLength={255} disabled={busy} placeholder="例如：AI Agent 应用开发" className="mt-2 h-10 w-full rounded-lg border border-line-strong px-3 outline-none focus:border-brand-500" /></label>
      <label className="block text-body-sm font-medium">学科（可选）<input value={subject} onChange={(event) => setSubject(event.target.value)} maxLength={64} disabled={busy} placeholder="例如：计算机科学" className="mt-2 h-10 w-full rounded-lg border border-line-strong px-3 outline-none focus:border-brand-500" /></label>
      <footer className="mt-6 flex justify-end gap-2"><button type="button" disabled={busy} onClick={onClose} className="rounded-lg border border-line px-4 py-2 text-body-sm">取消</button><button type="submit" disabled={!name.trim() || busy} className="inline-flex items-center gap-2 rounded-lg bg-ink px-4 py-2 text-body-sm text-white disabled:opacity-40">{busy && <Spinner className="h-4 w-4" />}{course ? "保存修改" : "创建课程"}</button></footer>
    </form>
  </div>, document.body);
}
