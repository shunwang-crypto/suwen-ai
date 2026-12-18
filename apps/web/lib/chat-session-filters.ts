import type { SessionOut } from "@/lib/types";

export type SessionKindFilter = "all" | "chat" | "tutor";

export function filterChatSessions(sessions: SessionOut[], kind: SessionKindFilter, course: string, query: string) {
  const term = query.trim().toLocaleLowerCase("zh-CN");
  return sessions.filter((session) => {
    const type = session.kind === "tutor" ? "tutor" : "chat";
    if (kind !== "all" && type !== kind) return false;
    if (course === "unassigned" && session.courses?.length) return false;
    if (course !== "all" && course !== "unassigned" && !session.courses?.some((item) => item.id === course)) return false;
    return !term || (session.title || "未命名会话").toLocaleLowerCase("zh-CN").includes(term);
  });
}

export function sessionDateGroup(value: string, today = new Date()) {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "其他";
  const day = Date.UTC(today.getFullYear(), today.getMonth(), today.getDate());
  const then = Date.UTC(date.getFullYear(), date.getMonth(), date.getDate());
  const age = Math.max(0, Math.round((day - then) / 86_400_000));
  return age === 0 ? "今天" : age === 1 ? "昨天" : age < 7 ? "近 7 天" : age < 30 ? "近 30 天" : "更早";
}
