"use client";

// 会话列表：新建 / 选择 / 置顶 / 重命名 / 删除。

import {
  Fragment,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent,
} from "react";
import { createPortal } from "react-dom";

import { CourseActions, coursePinsCodec, EMPTY_COURSE_PINS, type CourseChoice } from "@/components/courses/course-actions";
import { MoveCourseDialog } from "@/components/chat/move-course-dialog";
import { pinnedCoursesKey } from "@/lib/course-workspaces";
import { MathText } from "@/lib/katex";
import { filterChatSessions, sessionDateGroup, type SessionKindFilter } from "@/lib/chat-session-filters";
import type { SessionOut } from "@/lib/types";
import {
  useHydratedLocalStorage,
  type StorageCodec,
} from "@/lib/use-hydrated-local-storage";

const PINNED_SESSIONS_KEY = "eduagents:pinned-chat-sessions";
const EMPTY_PINNED_SESSIONS: string[] = [];

const pinnedSessionsCodec: StorageCodec<string[]> = {
  parse: (raw) => {
    const value: unknown = JSON.parse(raw);
    return Array.isArray(value)
      ? value.filter((id): id is string => typeof id === "string")
      : [];
  },
  serialize: (value) => JSON.stringify(value),
};

export function SessionList({
  sessions,
  activeId,
  loading,
  indicators,
  onSelect,
  onNew,
  courses = [],
  onNewWithCourse,
  onCreateCourse,
  onMoveCourse,
  userId,
  onNewTutor,
  onCollapse,
  onRename,
  onDelete,
}: {
  sessions: SessionOut[];
  activeId: string | null;
  loading: boolean;
  indicators: Record<string, "running" | "completed">;
  onSelect: (id: string) => void;
  onNew: () => void;
  courses?: CourseChoice[];
  userId?: string;
  onCreateCourse?: () => void;
  onMoveCourse?: (id: string, courseId: string | null) => Promise<void>;
  onNewWithCourse?: (id: string) => void;
  /** 新建辅导会话（阶段 6：辅导是对话页里的一种会话类型） */
  onNewTutor?: () => void;
  onCollapse: () => void;
  onRename: (id: string, title: string) => Promise<void>;
  onDelete: (id: string) => Promise<boolean>;
}) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState<SessionKindFilter>("all");
  const [course, setCourse] = useState("all");
  const [openCourses, setOpenCourses] = useState<Record<string, boolean>>({});
  const [coursesOpen, setCoursesOpen] = useState(true);
  const [pinnedIds, setPinnedIds] = useHydratedLocalStorage(
    PINNED_SESSIONS_KEY,
    EMPTY_PINNED_SESSIONS,
    pinnedSessionsCodec,
  );
  const [coursePins] = useHydratedLocalStorage(pinnedCoursesKey(userId ?? "anonymous"), EMPTY_COURSE_PINS, coursePinsCodec);
  const [moveTarget, setMoveTarget] = useState<SessionOut | null>(null);
  const menuTrigger = useRef<HTMLButtonElement | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<SessionOut | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [menu, setMenu] = useState<{
    id: string;
    top: number;
    left: number;
  } | null>(null);

  useEffect(() => {
    if (!menu) return;
    const closeOutside = (event: PointerEvent) => {
      if (
        event.target instanceof Element &&
        event.target.closest("[data-session-menu-root]")
      ) {
        return;
      }
      setMenu(null);
    };
    const closeOnEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") setMenu(null);
    };
    const closeOnViewportChange = () => setMenu(null);
    document.addEventListener("pointerdown", closeOutside);
    document.addEventListener("keydown", closeOnEscape);
    window.addEventListener("resize", closeOnViewportChange);
    window.addEventListener("scroll", closeOnViewportChange, true);
    return () => {
      document.removeEventListener("pointerdown", closeOutside);
      document.removeEventListener("keydown", closeOnEscape);
      window.removeEventListener("resize", closeOnViewportChange);
      window.removeEventListener("scroll", closeOnViewportChange, true);
    };
  }, [menu]);

  useEffect(() => {
    if (!deleteTarget) return;
    const closeOnEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape" && !deleting) setDeleteTarget(null);
    };
    document.addEventListener("keydown", closeOnEscape);
    return () => document.removeEventListener("keydown", closeOnEscape);
  }, [deleteTarget, deleting]);

  const pinnedSet = new Set(pinnedIds);
  const visibleSessions = filterChatSessions(sessions, kind, "all", query);
  const courseChoices = Array.from(new Map<string, CourseChoice>([
    ...sessions.flatMap((session) => session.courses ?? []), ...courses,
  ].map((item) => [item.id, item])).values()).sort((a, b) => Number(coursePins.includes(b.id)) - Number(coursePins.includes(a.id)));
  const pinnedSessions = visibleSessions.filter((session) => pinnedSet.has(session.id));
  const recentSessions = visibleSessions.filter((session) => !pinnedSet.has(session.id) && !session.courses?.length);
  const activeCourses = sessions.find((session) => session.id === activeId)?.courses ?? [];


  const commitRename = async (id: string) => {
    const title = draft.trim();
    setEditingId(null);
    if (title) await onRename(id, title);
  };

  const handleKey = (e: KeyboardEvent<HTMLInputElement>, id: string) => {
    if (e.key === "Enter") void commitRename(id);
    if (e.key === "Escape") setEditingId(null);
  };

  const openMenu = (event: MouseEvent<HTMLButtonElement>, id: string) => {
    event.stopPropagation();
    menuTrigger.current = event.currentTarget;
    const rect = event.currentTarget.getBoundingClientRect();
    const menuWidth = 176;
    const menuHeight = 132;
    const below = rect.bottom + 6;
    setMenu({
      id,
      left: Math.max(
        8,
        Math.min(rect.right - menuWidth, window.innerWidth - menuWidth - 8),
      ),
      top:
        below + menuHeight <= window.innerHeight
          ? below
          : Math.max(8, rect.top - menuHeight - 6),
    });
  };

  const togglePinned = (id: string) => {
    setPinnedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
    setMenu(null);
  };

  const beginRename = (session: SessionOut) => {
    setEditingId(session.id);
    setDraft(session.title);
    setMenu(null);
  };

  const requestDelete = (session: SessionOut) => {
    setMenu(null);
    setDeleteTarget(session);
  };

  const confirmDelete = async () => {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    try {
      const deleted = await onDelete(deleteTarget.id);
      if (!deleted) return;
      setPinnedIds((prev) => prev.filter((id) => id !== deleteTarget.id));
      setDeleteTarget(null);
    } finally {
      setDeleting(false);
    }
  };

  const menuSession = menu
    ? sessions.find((session) => session.id === menu.id)
    : undefined;

  const renderSession = (s: SessionOut) => {
    const active = s.id === activeId;
    const indicator = indicators[s.id];
    const pinned = pinnedSet.has(s.id);
    return (
      <li key={s.id} className="group relative">
        {editingId === s.id ? (
          <input
            autoFocus
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={() => void commitRename(s.id)}
            onKeyDown={(e) => handleKey(e, s.id)}
            maxLength={255}
            className="h-9 w-full rounded-lg border border-line-strong bg-white px-2.5 text-xs text-ink outline-none"
          />
        ) : (
          <>
            <button
              type="button"
              onClick={() => onSelect(s.id)}
              aria-label={`打开会话：${s.title || "未命名会话"}`}
              className={`flex h-9 w-full items-center gap-2 rounded-lg pl-2.5 pr-2 text-left text-body-sm transition-[background-color,color,padding] group-hover:pr-9 ${
                active
                  ? "bg-surface-muted font-medium text-ink"
                  : "text-ink-secondary hover:bg-surface-muted hover:text-ink"
              }`}
            >
              {pinned && (
                <svg
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.8"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  className="h-3.5 w-3.5 shrink-0 text-ink-muted"
                  aria-label="已置顶"
                >
                  <path d="M12 17v5M5 3h14M7 3l1 7-3 4h14l-3-4 1-7" />
                </svg>
              )}
              <span
                title={s.title || "未命名会话"}
                className="min-w-0 flex-1 truncate"
              >
                <MathText text={s.title || "未命名会话"} singleLine />
              </span>
              {s.kind === "tutor" && (
                <span className="shrink-0 rounded-full bg-brand-50 px-1.5 py-0.5 text-caption font-medium text-brand-700">
                  辅导讲解
                </span>
              )}
              <span className="flex shrink-0 items-center gap-1.5 group-hover:hidden">
                {indicator === "running" && (
                  <span
                    role="status"
                    aria-label="正在生成回答"
                    title="正在生成回答"
                    className="h-3 w-3 animate-spin rounded-full border-2 border-brand-100 border-t-brand-600"
                  />
                )}
                {indicator === "completed" && (
                  <span
                    role="status"
                    aria-label="回答已完成"
                    title="回答已完成"
                    className="h-2 w-2 rounded-full bg-sky-500"
                  />
                )}
              </span>
            </button>
            <span className="absolute right-1.5 top-1/2 block -translate-y-1/2 md:hidden md:group-hover:block md:focus-within:block">
              <button
                type="button"
                title="会话操作"
                aria-label={`打开“${s.title || "未命名会话"}”的操作菜单`}
                data-session-menu-root
                onClick={(event) => openMenu(event, s.id)}
                className="rounded-control p-1 text-ink-muted hover:bg-surface-muted hover:text-ink-secondary"
              >
                <svg
                  viewBox="0 0 24 24"
                  fill="currentColor"
                  className="h-3.5 w-3.5"
                  aria-hidden
                >
                  <circle cx="5" cy="12" r="1.8" />
                  <circle cx="12" cy="12" r="1.8" />
                  <circle cx="19" cy="12" r="1.8" />
                </svg>
              </button>
            </span>
          </>
        )}
      </li>
    );
  };

  return (
    <div className="flex h-full flex-col bg-surface">
      <div className="flex h-14 shrink-0 items-center gap-1 px-3">
        <h2 className="text-sm font-semibold text-ink">对话</h2>
        <span className="flex-1" />
        <button
          type="button"
          onClick={() => setSearchOpen((value) => !value)}
          title="搜索对话"
          aria-label="搜索对话"
          className="flex h-8 w-8 items-center justify-center rounded-lg text-ink-secondary hover:bg-surface-muted hover:text-ink"
        >
          <svg
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            className="h-4 w-4"
            aria-hidden
          >
            <circle cx="11" cy="11" r="6.5" />
            <path d="m16 16 4 4" />
          </svg>
        </button>
        <button
          type="button"
          onClick={onCollapse}
          title="收起历史对话"
          aria-label="收起历史对话"
          className="flex h-8 w-8 items-center justify-center rounded-lg text-ink-secondary hover:bg-surface-muted hover:text-ink"
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" className="h-[18px] w-[18px]" aria-hidden>
            <rect x="3" y="4" width="18" height="16" rx="3" />
            <path d="M15 4v16" />
          </svg>
        </button>
      </div>

      {searchOpen && (
        <div className="px-3 pb-2">
          <div className="flex h-9 items-center gap-2 rounded-full border border-line bg-white px-3 focus-within:border-line-strong">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-4 w-4 shrink-0 text-ink-muted" aria-hidden>
              <circle cx="11" cy="11" r="6.5" />
              <path d="m16 16 4 4" />
            </svg>
            <input
              autoFocus
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="搜索历史对话"
              className="min-w-0 flex-1 bg-transparent text-xs text-ink outline-none placeholder:text-ink-muted focus-visible:outline-none"
            />
            {query && (
              <button type="button" onClick={() => setQuery("")} className="text-xs text-ink-muted hover:text-ink" aria-label="清空搜索">×</button>
            )}
          </div>
        </div>
      )}

      <div className="px-2.5 pb-2">
        <button type="button" onClick={() => {
          if (kind === "tutor" && onNewTutor) { setCourse("all"); onNewTutor(); return; }
          setKind("chat");
          if (course !== "all" && onNewWithCourse) onNewWithCourse(course);
          else onNew();
        }} className="flex h-10 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[13px] text-ink hover:bg-surface-muted">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" className="h-[18px] w-[18px] shrink-0" aria-hidden><path d="M12 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7M16 3l5 5M9 15l1-5L19 1l4 4-9 9Z" /></svg>
          {kind === "tutor" ? "新辅导讲解" : "新聊天"}
        </button>
        <div role="group" aria-label="会话类型" className="mt-1 space-y-0.5">
          {([["all", "全部会话"], ["chat", "对话"], ["tutor", "辅导讲解"]] as const).map(([value, label]) => (
            <button key={value} type="button" aria-pressed={kind === value} onClick={() => setKind(value)}
              className={`flex h-9 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[13px] ${kind === value ? "bg-surface-muted text-ink" : "text-ink-secondary hover:bg-surface-muted"}`}>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" className="h-[18px] w-[18px] shrink-0" aria-hidden>
                {value === "tutor" ? <path d="m2 8 10-5 10 5-10 5ZM6 10v6c0 3 12 3 12 0v-6" /> : <path d="M5 3h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H8l-5 3V5a2 2 0 0 1 2-2Z" />}
              </svg>
              {label}
            </button>
          ))}
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-2.5 pb-3">
        {!!pinnedSessions.length && <section aria-label="置顶会话" className="mb-4">
          <h3 className="px-2.5 pb-2 pt-3 text-xs text-ink-muted">置顶</h3>
          <ul className="space-y-0.5">{pinnedSessions.map(renderSession)}</ul>
        </section>}

        <section aria-label="课程会话" className="mb-4">
          <div className="flex items-center px-2.5"><button type="button" aria-expanded={coursesOpen} onClick={() => setCoursesOpen((value) => !value)}
            className="flex w-full items-center gap-1.5 px-2.5 pb-2 pt-3 text-left text-xs text-ink-muted">
            <span aria-hidden>{coursesOpen ? "⌄" : "›"}</span>课程项目
          </button>
          {onCreateCourse && <button type="button" aria-label="新建课程" onClick={onCreateCourse} className="ml-auto flex h-7 w-7 items-center justify-center rounded-md text-ink-muted hover:bg-surface-muted"><span aria-hidden>+</span></button>}
          </div>
          {coursesOpen && <ul className="space-y-1">
            {courseChoices.map((item) => {
              const entries = filterChatSessions(visibleSessions, "all", item.id, "").filter((session) => !pinnedSet.has(session.id));
              if (query.trim() && !entries.length) return null;
              const expanded = Boolean(query.trim()) || (openCourses[item.id] ?? activeCourses.some((active) => active.id === item.id));
              return <li key={item.id}>
                <div className="group flex items-center rounded-lg hover:bg-surface-muted">
                  <button type="button" aria-expanded={expanded} aria-controls={`course-sessions-${item.id}`}
                    aria-label={`课程：${item.name}`} onClick={() => {
                      setOpenCourses((prev) => ({ ...prev, [item.id]: !expanded }));
                      setCourse(expanded ? "all" : item.id);
                    }} className={`flex h-9 min-w-0 flex-1 items-center gap-2 px-2.5 text-left text-[13px] ${course === item.id ? "text-ink" : "text-ink-secondary"}`}>
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" className="h-[18px] w-[18px] shrink-0" aria-hidden><path d="M3 7V5a1 1 0 0 1 1-1h6l2 3h8a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1Z" /></svg>
                    <span className="min-w-0 flex-1 truncate" title={item.name}>{item.name}</span>
                    {coursePins.includes(item.id) && <span aria-label="已置顶课程" className="text-ink-muted">⌖</span>}
                    <span aria-hidden className="text-ink-muted">{expanded ? "⌄" : "›"}</span>
                  </button>
                  {onNewWithCourse && <button type="button" aria-label={`在${item.name}中新聊天`} onClick={() => {
                    setKind("chat"); setCourse(item.id); setOpenCourses((prev) => ({ ...prev, [item.id]: true })); onNewWithCourse(item.id);
                  }} className="mr-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-ink-muted hover:bg-line focus-visible:bg-line md:opacity-0 md:group-hover:opacity-100 md:focus-visible:opacity-100">
                    <span aria-hidden>+</span>
                  </button>}
                  <CourseActions course={item} userId={userId} />
                </div>
                {expanded && <div id={`course-sessions-${item.id}`} role="group" aria-label={`${item.name}内会话`} className="ml-4 border-l border-line pl-2">
                  {entries.length ? <ul className="space-y-0.5">{entries.map(renderSession)}</ul>
                    : <p className="px-2.5 py-2 text-xs text-ink-muted">暂无{kind === "tutor" ? "辅导讲解" : "会话"}</p>}
                  <a href={`/courses/${item.id}?tab=chats`} className="block px-2.5 py-2 text-xs text-ink-muted hover:text-brand-700">查看课程全部对话 →</a>
                </div>}
              </li>;
            })}
            {!courseChoices.length && <li className="px-2.5 py-2 text-xs text-ink-muted">暂无课程</li>}
          </ul>}
        </section>

        <section aria-label="最近会话">
          <h3 className="px-2.5 pb-2 pt-3 text-xs text-ink-muted">最近</h3>
          {loading ? <p className="px-2.5 py-2 text-sm text-ink-muted">加载中…</p>
            : !visibleSessions.length ? <p className="px-2.5 py-2 text-xs text-ink-muted">{query.trim() ? "没有找到匹配的会话" : "暂无会话"}</p>
              : !recentSessions.length ? <p className="px-2.5 py-2 text-xs text-ink-muted">暂无通用对话</p>
                : <ul className="space-y-0.5">{recentSessions.map((session, index) => <Fragment key={session.id}>
                    {(index === 0 || sessionDateGroup(session.updated_at) !== sessionDateGroup(recentSessions[index - 1].updated_at)) &&
                      <li className="px-2.5 pb-1 pt-2 text-caption text-ink-muted">{sessionDateGroup(session.updated_at)}</li>}
                    {renderSession(session)}
                  </Fragment>)}</ul>}
        </section>
      </div>

      <p className="shrink-0 border-t border-line px-3 py-2 text-caption text-ink-muted">
        {kind !== "all" || query.trim() ? `匹配 ${visibleSessions.length} / ${sessions.length} 个会话` : `共 ${sessions.length} 个会话`} · 自动保存
      </p>

      {menu &&
        menuSession &&
        createPortal(
          <div
            data-session-menu-root
            role="menu"
            aria-label="会话操作"
            style={{ top: menu.top, left: menu.left }}
            className="fixed z-[70] w-44 rounded-xl border border-line bg-white p-1.5 shadow-xl shadow-ink/10"
          >
            <button
              type="button"
              role="menuitem"
              onClick={() => togglePinned(menuSession.id)}
              className="flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-left text-sm text-ink-secondary hover:bg-surface-muted"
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
                <path d="m14 4 6 6-3 1-4 4-1 5-3-3-4 4-2-2 4-4-3-3 5-1 4-4 1-3Z" />
              </svg>
              {pinnedSet.has(menuSession.id) ? "取消置顶" : "置顶"}
            </button>
            <button
              type="button"
              role="menuitem"
              onClick={() => beginRename(menuSession)}
              className="flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-left text-sm text-ink-secondary hover:bg-surface-muted"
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
                <path d="M17 3a2.8 2.8 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3Z" />
              </svg>
              重命名
            </button>
            {onMoveCourse && <button type="button" role="menuitem" onClick={() => { setMenu(null); setMoveTarget(menuSession); }} className="flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-left text-sm text-ink-secondary hover:bg-surface-muted">移动到课程</button>}
            <button
              type="button"
              role="menuitem"
              onClick={() => requestDelete(menuSession)}
              className="flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-left text-sm text-red-600 hover:bg-red-50"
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
                <path d="M3 6h18m-2 0v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
              </svg>
              删除
            </button>
          </div>,
          document.body,
        )}

      {moveTarget && onMoveCourse && <MoveCourseDialog session={moveTarget} courses={courseChoices} onMove={async (id, courseId) => {
        await onMoveCourse(id, courseId);
        if (courseId) setOpenCourses((previous) => ({ ...previous, [courseId]: true }));
      }} onClose={() => { setMoveTarget(null); if (menuTrigger.current?.isConnected) menuTrigger.current.focus(); }} />}
      {deleteTarget &&
        createPortal(
          <div className="fixed inset-0 z-[90] flex items-center justify-center px-4">
            <button
              type="button"
              aria-label="取消删除会话"
              className="absolute inset-0 bg-black/40"
              onClick={() => {
                if (!deleting) setDeleteTarget(null);
              }}
            />
            <section
              role="dialog"
              aria-modal="true"
              aria-labelledby="delete-session-title"
              className="relative w-full max-w-[460px] rounded-card border border-line bg-white p-6 shadow-floating"
            >
              <h2 id="delete-session-title" className="text-[20px] font-semibold text-ink">
                删除对话？
              </h2>
              <p className="mt-5 text-[15px] leading-6 text-ink-secondary">
                这将永久删除“
                <strong className="font-semibold text-ink">
                  <MathText text={deleteTarget.title || "未命名会话"} />
                </strong>
                ”以及其中的所有消息和附件。
              </p>
              <p className="mt-2 text-[13px] leading-5 text-ink-muted">
                已提取的长期学习记忆不会随对话删除，可在“账户设置 → AI 记忆”中单独管理。
              </p>
              <div className="mt-7 flex justify-end gap-2.5">
                <button
                  type="button"
                  disabled={deleting}
                  onClick={() => setDeleteTarget(null)}
                  className="h-10 rounded-full border border-line-strong bg-white px-5 text-[14px] font-medium text-ink hover:bg-surface-muted disabled:opacity-50"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={deleting}
                  onClick={() => void confirmDelete()}
                  className="h-10 rounded-full bg-danger-600 px-5 text-[14px] font-medium text-white hover:bg-red-700 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {deleting ? "正在删除…" : "删除"}
                </button>
              </div>
            </section>
          </div>,
          document.body,
        )}
    </div>
  );
}
