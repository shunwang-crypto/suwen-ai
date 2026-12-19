"""Host-owned context generations and memory dependencies; native logs stay opaque."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from eduagents_core.education.memory import effective_status
from eduagents_core.gateway.base import GatewayError
from sqlalchemy import select

from .db import tenant_session
from .models import HarnessContextAudit, HarnessSession, LearnerInsight, UserPreference


def invalidated():
    return GatewayError("HARNESS_CONTEXT_INVALIDATED", "本次上下文使用的记忆已变更，请恢复任务以使用新的会话")


def _identity(state):
    thread = state.get("_context_thread_id")
    if not thread:
        return None
    uid = uuid.UUID(state["user_id"])
    tid = uuid.UUID(state.get("tenant_id") or state["user_id"])
    parts = thread.split(":", 2)
    if len(parts) != 3 or parts[1] != str(uid):
        raise invalidated()
    return thread, uid, tid


async def guard_context_transaction(session, state):
    """Caller keeps this short transaction through the corresponding write."""
    identity = _identity(state)
    if identity is None:
        return
    from .learner_memory import lock_memory

    thread, uid, _tid = identity
    await lock_memory(session, uid)
    from .models import User
    if await session.scalar(select(User.status).where(User.id == uid)) != "active":
        raise invalidated()
    row = await session.get(HarnessSession, thread)
    if row is None or row.user_id != uid or row.context_generation != state.get("_context_generation"):
        raise invalidated()
    if (row.state or {}).get("_thread_lock_owner") != state.get("_thread_lock_owner"):
        from eduagents_core.runtime_resources import metrics

        metrics.increment("thread_lock_stale_context")
        raise GatewayError("HARNESS_THREAD_LOCK_LOST", "任务执行锁已失效，请恢复任务")


async def check_context(state):
    identity = _identity(state)
    if identity is None:
        return
    async with tenant_session(identity[2]) as session:
        await guard_context_transaction(session, state)


def _clean_derived_state(state, *, kind=""):
    """Keep business artifacts, but never seed a fresh model with old chat output."""
    result = dict(state)
    if kind == "tutor":
        # Read-only UI history survives a context rebuild. New turns accumulate
        # in messages; only a later invalidation moves them into this history.
        result["display_messages"] = [
            *(state.get("display_messages") or []), *(state.get("messages") or []),
        ]
        if state.get("session_summary"):
            result["display_summary"] = state["session_summary"]
    for key in ("conversation_context", "messages", "team_inputs", "profile_weak_points"):
        result[key] = []
    result["profile_summary"] = ""
    for key in ("answer", "reply", "session_summary", "_accepted_tool"):
        result.pop(key, None)
    if kind in {"qa", "chat", "tutor"}:
        result.pop("result", None)
    result.pop("_memory_dependencies", None)
    result["_profile_context_used"] = False
    result["_memory_context_rebuild"] = True
    # Submitted Plan/Quiz artifacts and pending user confirmation remain legal
    # business records. Unaccepted multi-agent handoffs are model context.
    tasks = result.get("team_tasks")
    if isinstance(tasks, dict):
        result["team_tasks"] = {key: {**task, "artifact": {}, "status": "failed",
                                     "error_code": "HARNESS_CONTEXT_INVALIDATED"}
                                for key, task in tasks.items()}
    return result


async def _invalidate_row(session, row, *, reason, memory_ids):
    row.context_generation += 1
    row.native_archive = {}
    row.native_session_id = ""
    row.memory_dependencies = {}
    row.dependency_tracking = True
    row.context_invalidated = True
    row.state = _clean_derived_state(row.state or {}, kind=row.kind)
    row.state["_context_generation"] = row.context_generation
    if row.status == "running":
        row.status = "failed"
        row.state.update(failure_code="HARNESS_CONTEXT_INVALIDATED",
                         failure_message="本次上下文使用的记忆已变更，请恢复任务")
    session.add(HarnessContextAudit(tenant_id=row.tenant_id, user_id=row.user_id,
                                   thread_id=row.thread_id, generation=row.context_generation,
                                   reason=reason, memory_ids=list(memory_ids)))


async def invalidate_contexts(session, ctx, *, memory_ids=None, all_memory=False):
    """Caller holds the same user transaction lock as dependency registration."""
    ids = {str(value) for value in memory_ids or []}
    if not ids and not all_memory:
        return 0
    rows = (await session.scalars(select(HarnessSession).where(
        HarnessSession.user_id == ctx.user_id, HarnessSession.tenant_id == ctx.tenant_id
    ))).all()
    affected = 0
    for row in rows:
        known = bool(row.dependency_tracking)
        dependencies = row.memory_dependencies or {}
        unknown = not known and bool(row.native_archive or row.native_session_id)
        profile_used = (row.state or {}).get("_profile_context_used")
        profile_unknown = profile_used is None and bool(row.native_archive or row.native_session_id)
        if unknown or ((bool(dependencies) or profile_used or profile_unknown) if all_memory
                       else bool(ids.intersection(dependencies))):
            await _invalidate_row(session, row, reason="memory_disabled" if all_memory else "memory_changed",
                                  memory_ids=sorted(ids.intersection(dependencies)))
            affected += 1
    return affected


async def invalidate_profile_contexts(session, ctx):
    """A changed user preference revokes contexts that actually used the profile.

    The caller shares lock_memory with registration. Extraction revision and
    contexts containing unrelated memories remain independent.
    """
    rows = (await session.scalars(select(HarnessSession).where(
        HarnessSession.user_id == ctx.user_id, HarnessSession.tenant_id == ctx.tenant_id))).all()
    for row in rows:
        used = (row.state or {}).get("_profile_context_used")
        if used or (used is None and (row.native_archive or row.native_session_id)):
            await _invalidate_row(session, row, reason="preferences_changed", memory_ids=[])


async def _invalid_dependencies(session, row, state):
    """Recheck persisted dependencies on recovery; never inspect native logs."""
    dependencies = row.memory_dependencies or {}
    if not dependencies:
        return []
    scopes = set(state.get("kb_ids") or ([state["kb_id"]] if state.get("kb_id") else []))
    if row.kind in {"plan", "planner", "researcher", "reviewer"} and (
        state.get("plan_mode") == "goal_only" or not scopes
    ):
        return list(dependencies)
    pref = await session.get(UserPreference, row.user_id)
    if pref is not None and not pref.personalization_enabled:
        return list(dependencies)
    from .learner_memory import insight_payload

    try:
        identities = [uuid.UUID(value) for value in dependencies]
    except (ValueError, TypeError):
        return list(dependencies)
    found = (await session.scalars(select(LearnerInsight).where(
        LearnerInsight.id.in_(identities), LearnerInsight.user_id == row.user_id,
        LearnerInsight.tenant_id == row.tenant_id,
    ))).all()
    now = datetime.now(UTC)
    valid = {str(memory.id) for memory in found
             if memory.revision == dependencies[str(memory.id)]
             and effective_status(insight_payload(memory), now) == "active"
             and (not scopes or str(memory.kb_id) in scopes)}
    return sorted(set(dependencies) - valid)


async def ensure_context(state):
    """Admission/recovery only. In-flight checks must never adopt a new generation."""
    identity = _identity(state)
    if identity is None:
        return {"generation": 0, "rebuilt": False}
    from .learner_memory import lock_memory

    thread, uid, tid = identity
    async with tenant_session(tid) as session:
        await lock_memory(session, uid)
        row = await session.get(HarnessSession, thread)
        if row is None:
            row = HarnessSession(thread_id=thread, user_id=uid, tenant_id=tid, kind=thread.split(":", 1)[0],
                                 state={}, dependency_tracking=True)
            session.add(row)
            await session.flush()
        if not row.dependency_tracking and (row.native_archive or row.native_session_id):
            await _invalidate_row(session, row, reason="legacy_unknown", memory_ids=[])
        if invalid := await _invalid_dependencies(session, row, state):
            await _invalidate_row(session, row, reason="memory_dependency_unavailable", memory_ids=invalid)
        if (row.state or {}).get("_profile_context_used") is not False and (
            row.native_archive or row.native_session_id or (row.state or {}).get("_profile_context_used")
        ):
            pref = await session.get(UserPreference, uid)
            if pref is not None and not pref.personalization_enabled:
                await _invalidate_row(session, row, reason="memory_disabled", memory_ids=[])
        rebuilt = bool(row.context_invalidated)
        if rebuilt:
            clean = _clean_derived_state(state, kind=row.kind)
            state.clear()
            state.update(clean)
        state["_context_generation"] = row.context_generation
        state["_memory_dependencies"] = dict(row.memory_dependencies or {})
        return {"generation": row.context_generation, "rebuilt": rebuilt}


async def register_profile_context(state, *, used=None):
    """Fence host profile data before it can enter any model request."""
    used = bool(state.get("profile_summary") or state.get("profile_weak_points")) if used is None else bool(used)
    identity = _identity(state)
    if identity is None:
        return used
    from .learner_memory import lock_memory

    thread, uid, tid = identity
    async with tenant_session(tid) as session:
        await lock_memory(session, uid)
        await guard_context_transaction(session, state)
        row = await session.get(HarnessSession, thread)
        pref = await session.get(UserPreference, uid)
        if pref is not None and not pref.personalization_enabled:
            state["profile_summary"], state["profile_weak_points"] = "", []
            used = False
        persisted = dict(row.state or {})
        if used:
            persisted["_profile_context_used"] = True
        elif "_profile_context_used" in persisted or not (row.native_archive or row.native_session_id):
            persisted.setdefault("_profile_context_used", False)
        # Missing metadata on an old archive remains unknown until a global
        # personalization withdrawal; never infer its contents from native logs.
        row.state = persisted
        if "_profile_context_used" in persisted:
            state["_profile_context_used"] = persisted["_profile_context_used"]
    return used


async def register_dependencies(state, result):
    """Register before a tool result/prefetch can enter the model's context."""
    identity = _identity(state)
    if identity is None:
        return result
    from .learner_memory import lock_memory

    dependencies = {}
    for item in result.get("memories") or []:
        for value in (item, item.get("newer_observation") or {}):
            if value.get("id"):
                try:
                    dependencies[uuid.UUID(value["id"])] = int(value["revision"])
                except (ValueError, TypeError, KeyError):
                    raise invalidated() from None
    thread, uid, tid = identity
    async with tenant_session(tid) as session:
        await lock_memory(session, uid)
        await guard_context_transaction(session, state)
        row = await session.get(HarnessSession, thread)
        pref = await session.get(UserPreference, uid)
        if dependencies and pref is not None and not pref.personalization_enabled:
            raise invalidated()
        found = (await session.scalars(select(LearnerInsight).where(
            LearnerInsight.id.in_(dependencies), LearnerInsight.user_id == uid, LearnerInsight.tenant_id == tid
        ))).all() if dependencies else []
        if len(found) != len(dependencies):
            raise invalidated()
        scopes = set(state.get("kb_ids") or ([state["kb_id"]] if state.get("kb_id") else []))
        now = datetime.now(UTC)
        for memory in found:
            from .learner_memory import insight_payload

            if memory.revision != dependencies[memory.id] or effective_status(insight_payload(memory), now) != "active":
                raise invalidated()
            if scopes and (not memory.kb_id or str(memory.kb_id) not in scopes):
                raise invalidated()
        merged = {**(row.memory_dependencies or {}), **{str(key): value for key, value in dependencies.items()}}
        if len(merged) > 128:
            raise GatewayError("HARNESS_MEMORY_DEPENDENCY_LIMIT", "本会话的记忆依赖已到上限，请新建会话")
        row.memory_dependencies = merged
        row.dependency_tracking = True
        state["_memory_dependencies"] = dict(merged)
    return result
