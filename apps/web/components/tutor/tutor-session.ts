const SESSION_KEY = "suwen:active-tutor-session";
const TURN_KEY = "suwen:pending-tutor-turn";

interface SavedTutorSession {
  draftId: string;
  threadId?: string;
}

export interface PendingTutorTurn {
  id: string;
  accepted?: boolean;
  body: {
    problem: string;
    message: string;
    thread_local_id: string;
    check_solution?: boolean;
    tutor_draft_id?: string;
    plan_id?: string;
    task_id?: string;
  };
}

export function tutorSessionKey(userId: string): string {
  return `${SESSION_KEY}:${userId}`;
}

function turnPrefix(userId: string): string {
  return `${TURN_KEY}:${userId}:`;
}

function isPendingTurn(turn: Partial<PendingTutorTurn> | null): turn is PendingTutorTurn {
  return typeof turn?.id === "string" && Boolean(turn.id)
    && typeof turn.body?.thread_local_id === "string" && Boolean(turn.body.thread_local_id)
    && typeof turn.body.problem === "string" && typeof turn.body.message === "string"
    && (turn.accepted === undefined || typeof turn.accepted === "boolean");
}

export function readPendingTutorTurn(userId: string, turnId: string): PendingTutorTurn | null {
  const key = turnPrefix(userId) + turnId;
  const raw = window.localStorage.getItem(key);
  if (!raw) return null;
  try {
    const turn = JSON.parse(raw) as Partial<PendingTutorTurn> | null;
    if (isPendingTurn(turn) && turn.id === turnId) return turn;
  } catch { /* Invalid persisted JSON is cleared below. */ }
  window.localStorage.removeItem(key);
  return null;
}

export function findPendingTutorTurn(userId: string, threadId: string): PendingTutorTurn | null {
  const prefix = turnPrefix(userId);
  for (const key of Object.keys(window.localStorage)) {
    if (!key.startsWith(prefix)) continue;
    const turn = readPendingTutorTurn(userId, key.slice(prefix.length));
    if (turn?.body.thread_local_id === threadId) return turn;
  }
  return null;
}

export function writePendingTutorTurn(userId: string, turn: PendingTutorTurn): void {
  window.localStorage.setItem(turnPrefix(userId) + turn.id, JSON.stringify(turn));
}

export function removePendingTutorTurn(userId: string, turnId: string): void {
  window.localStorage.removeItem(turnPrefix(userId) + turnId);
}

export function readTutorSession(userId: string): SavedTutorSession | null {
  const key = tutorSessionKey(userId);
  const raw = window.localStorage.getItem(key);
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as (SavedTutorSession & { pendingTurn?: PendingTutorTurn }) | null;
    if (typeof value?.draftId === "string" && (value.draftId || value.threadId)
      && (value.threadId === undefined || typeof value.threadId === "string")
      && !("problem" in value)) {
      const { draftId, threadId, pendingTurn } = value;
      const session = { draftId, threadId };
      if (pendingTurn === undefined) return session;
      if (isPendingTurn(pendingTurn) && pendingTurn.body.thread_local_id === threadId) {
        // Migrate in-flight submissions saved by an older browser bundle.
        if (!readPendingTutorTurn(userId, pendingTurn.id)) writePendingTutorTurn(userId, pendingTurn);
        writeTutorSession(userId, session);
        return session;
      }
    }
  } catch { /* Invalid persisted JSON is cleared below. */ }
  window.localStorage.removeItem(key);
  return null;
}

export function writeTutorSession(userId: string, value: SavedTutorSession): void {
  window.localStorage.setItem(tutorSessionKey(userId), JSON.stringify(value));
}

export function setTutorTurnLocation(turn: PendingTutorTurn): void {
  const url = new URL(window.location.href);
  url.searchParams.set("tutor", "1");
  url.searchParams.set("tutor_turn", turn.id);
  url.searchParams.set("tutor_thread", turn.body.thread_local_id);
  window.history.replaceState(window.history.state, "", url);
}

export function clearTutorTurnLocation(expectedId?: string): void {
  const url = new URL(window.location.href);
  const id = url.searchParams.get("tutor_turn");
  if (!id || (expectedId && id !== expectedId)) return;
  for (const param of ["tutor_turn", "tutor_thread", "tutor", "draft"]) {
    url.searchParams.delete(param);
  }
  window.history.replaceState(window.history.state, "", url);
}
