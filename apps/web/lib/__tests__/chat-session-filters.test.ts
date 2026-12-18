import { describe, expect, it } from "vitest";
import { filterChatSessions, sessionDateGroup } from "@/lib/chat-session-filters";
describe("session filters", () => {
  it("does not infer course membership from a title", () => {
    expect(filterChatSessions([{ id: "s", title: "Java 讲解", created_at: "", updated_at: "" }], "all", "java", "")).toEqual([]);
  });
  it("groups old sessions by their actual calendar date", () => {
    const today = new Date(2026, 11, 18, 12);
    expect(sessionDateGroup("2026-12-18T00:00:00+08:00", today)).toBe("今天");
    expect(sessionDateGroup("2026-12-17T12:00:00+08:00", today)).toBe("昨天");
    expect(sessionDateGroup("2026-12-01T12:00:00+08:00", today)).toBe("近 30 天");
    expect(sessionDateGroup("2025-12-01T12:00:00+08:00", today)).toBe("更早");
  });
});
