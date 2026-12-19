"use client";

import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ErrorBanner, Spinner } from "@/components/common";
import type { CourseChoice } from "@/components/courses/course-actions";
import type { SessionOut } from "@/lib/types";

export function MoveCourseDialog({ session, courses, onClose, onMove }: {
  session: SessionOut; courses: CourseChoice[]; onClose: () => void;
  onMove: (id: string, courseId: string | null) => Promise<void>;
}) {
  const [courseId, setCourseId] = useState(session.courses?.length === 1 ? session.courses[0].id : "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const titleId = useId();
  const selectRef = useRef<HTMLSelectElement>(null);
  useEffect(() => { selectRef.current?.focus(); }, []);
  return createPortal(<div className="fixed inset-0 z-[90] flex items-center justify-center bg-black/30 p-4" onMouseDown={(event) => { if (event.target === event.currentTarget && !busy) onClose(); }}>
    <form role="dialog" aria-modal="true" aria-labelledby={titleId} className="w-full max-w-md rounded-2xl bg-white p-6 shadow-xl"
      onKeyDown={(event) => {
        if (event.key === "Escape" && !busy) onClose();
        if (event.key === "Tab") {
          const nodes = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('select:not([disabled]),button:not([disabled])'));
          if (event.shiftKey && document.activeElement === nodes[0]) { event.preventDefault(); nodes.at(-1)?.focus(); }
          else if (!event.shiftKey && document.activeElement === nodes.at(-1)) { event.preventDefault(); nodes[0]?.focus(); }
        }
      }}
      onSubmit={(event) => { event.preventDefault(); if (busy) return; setBusy(true); setError(null); void onMove(session.id, courseId || null).then(onClose).catch((err: unknown) => setError(err instanceof Error ? err.message : "移动失败，请重试")).finally(() => setBusy(false)); }}>
      <h2 id={titleId} className="text-lg font-semibold">移动对话到课程</h2>
      <p className="mt-2 truncate text-body-sm text-ink-muted">{session.title}</p>
      <p className="my-4 text-body-sm text-ink-muted">移动会调整会话归类，保留原消息与引用。检索资料仍可在对话顶部选择。</p>
      {error && <ErrorBanner message={error} />}
      <label className="block text-body-sm font-medium">目标课程<select ref={selectRef} value={courseId} disabled={busy} onChange={(event) => setCourseId(event.target.value)} className="mt-2 h-10 w-full rounded-lg border border-line-strong px-3"><option value="">不归入课程</option>{courses.map((course) => <option value={course.id} key={course.id}>{course.name}</option>)}</select></label>
      <div className="mt-6 flex justify-end gap-2"><button type="button" disabled={busy} onClick={onClose} className="rounded-lg border border-line px-4 py-2 text-body-sm">取消</button><button type="submit" disabled={busy} className="inline-flex items-center gap-2 rounded-lg bg-ink px-4 py-2 text-body-sm text-white">{busy && <Spinner className="h-4 w-4" />}移动</button></div>
    </form>
  </div>, document.body);
}
