import { beforeEach, describe, expect, it } from "vitest";

import {
  findPendingTutorTurn,
  readPendingTutorTurn,
  readTutorSession,
  removePendingTutorTurn,
  tutorSessionKey,
  writePendingTutorTurn,
  writeTutorSession,
} from "@/components/tutor/tutor-session";
import {
  LAST_CHAT_SESSION_KEY,
  readRememberedChatSession,
  rememberChatSession,
} from "@/app/chat/view-helpers";

describe("tutor session persistence", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  it("stores only safe draft and thread identifiers", () => {
    writeTutorSession("user-1", { draftId: "draft-1", threadId: "thread-1" });
    const raw = window.localStorage.getItem(tutorSessionKey("user-1"));
    expect(JSON.parse(raw!)).toEqual({ draftId: "draft-1", threadId: "thread-1" });
    expect(raw).not.toContain("problem");
    expect(raw).not.toContain("attachment");
    expect(raw).not.toContain("recognition");
  });

  it("restores an unconfirmed draft by safe id and discards legacy content snapshots", () => {
    writeTutorSession("user-1", { draftId: "draft-2" });
    expect(readTutorSession("user-1")).toEqual({ draftId: "draft-2" });

    window.localStorage.setItem(
      tutorSessionKey("user-1"),
      JSON.stringify({ threadId: "legacy", problem: "不应保留的题干" }),
    );
    expect(readTutorSession("user-1")).toBeNull();
    expect(window.localStorage.getItem(tutorSessionKey("user-1"))).toBeNull();
  });

  it("migrates a previously saved in-flight submission without changing its ID", () => {
    const session = {
      draftId: "",
      threadId: "thread-1",
      pendingTurn: {
        id: "turn-1",
        body: { thread_local_id: "thread-1", problem: "求导", message: "使用链式法则" },
      },
    };
    const key = tutorSessionKey("user-1");
    window.localStorage.setItem(key, JSON.stringify(session));
    expect(readTutorSession("user-1")).toEqual({ draftId: "", threadId: "thread-1" });
    expect(readPendingTutorTurn("user-1", "turn-1")).toEqual(session.pendingTurn);
    expect(window.localStorage.getItem(key)).not.toContain("message");

    window.localStorage.setItem(key, JSON.stringify({ ...session, threadId: "other-thread" }));
    expect(readTutorSession("user-1")).toBeNull();
  });

  it("keeps both pending turns after another tab opens a draft or finishes a turn", () => {
    const first = {
      id: "turn-1",
      body: { thread_local_id: "thread-1", problem: "求导", message: "使用链式法则" },
    };
    const second = {
      id: "turn-2",
      body: { thread_local_id: "thread-2", problem: "求积分", message: "使用换元法" },
    };
    writePendingTutorTurn("user-1", first);
    writeTutorSession("user-1", { draftId: "draft-2" });
    writePendingTutorTurn("user-1", { ...second, accepted: true });
    expect(findPendingTutorTurn("user-1", "thread-1")).toEqual(first);
    expect(readPendingTutorTurn("user-2", "turn-1")).toBeNull();
    removePendingTutorTurn("user-1", first.id);
    expect(readPendingTutorTurn("user-1", first.id)).toBeNull();
    expect(findPendingTutorTurn("user-1", "thread-2")).toEqual({ ...second, accepted: true });
  });

  it("restores the current tab's last chat when another tab updates the shared history", () => {
    window.localStorage.setItem(LAST_CHAT_SESSION_KEY, "earlier-thread");
    expect(readRememberedChatSession()).toBe("earlier-thread");

    rememberChatSession("thread-1");
    window.localStorage.setItem(LAST_CHAT_SESSION_KEY, "thread-2");
    expect(readRememberedChatSession()).toBe("thread-1");
  });
});
