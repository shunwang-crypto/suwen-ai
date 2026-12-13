"""Durable user confirmations and a PostgreSQL publication outbox.

Only a confirmation accepted by the domain tools creates a generation. Model
work and Redis delivery never occur while the lifecycle transaction lock is held.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select, text, update

from .db import tenant_session
from .models import HarnessSession, Plan, PlanPublicationHead, PlanPublicationIntent

PUBLICATION_ERRORS = {"PLAN_CONFIRMATION_SUPERSEDED", "PLAN_CONFIRMATION_REQUIRED", "PLAN_CONFIRMATION_CONFLICT",
                      "PLAN_DELETED", "PLAN_SAVE_REJECTED", "PLAN_PUBLICATION_LEASE_LOST", "ACCOUNT_DISABLED",
                      "KB_NOT_FOUND", "KB_REQUIRED", "INVALID_KB_ID", "INVALID_PLAN_ID", "INVALID_PLAN_MODE",
                      "GOAL_ONLY_KB_FORBIDDEN", "COURSE_BOUND_WEB_RESOURCE_FORBIDDEN"}


def publication_payload(state):
    return {"goal": str(state.get("goal") or ""), "plan_mode": state.get("plan_mode"),
            "kb_id": str(state.get("kb_id") or ""),
            "budget_hours_per_day": float(state.get("budget_hours_per_day") or 0),
            "plan": copy.deepcopy(state.get("plan") or {}), "resources": copy.deepcopy(state.get("resources") or []),
            "goal_analysis": copy.deepcopy(state.get("goal_analysis") or {}),
            "skill_gaps": copy.deepcopy(state.get("skill_gaps") or [])}


def payload_hash(state):
    return hashlib.sha256(json.dumps(publication_payload(state), ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


async def lock_plan_lifecycle(session, tenant_id, user_id):
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": f"plan-lifecycle:{tenant_id}:{user_id}"})


async def guard_publication_context(session, tenant_id, user_id, plan_id, state):
    """A committed confirmation is business authority, independent of a live owner."""
    from .learner_memory import lock_memory
    from .memory_context import guard_context_transaction

    await lock_memory(session, user_id)
    intent = await session.get(PlanPublicationIntent, plan_id)
    if intent is not None and intent.user_id == user_id and intent.tenant_id == tenant_id:
        if intent.status in {"published", "superseded", "rejected"}:
            return
        if intent.status == "pending" and publication_payload(intent.state_json) == publication_payload(state):
            return
    existing = await session.get(Plan, plan_id)
    if existing is not None and existing.user_id == user_id and existing.tenant_id == tenant_id:
        return
    await guard_context_transaction(session, state)


async def capture_confirmation(session, tenant_id, user_id, plan_id, state, *, reaffirm_legacy=False):
    """Caller transaction atomically saves the accepted TaskRecord and intent."""
    await guard_publication_context(session, tenant_id, user_id, plan_id, state)
    await lock_plan_lifecycle(session, tenant_id, user_id)
    intent = await session.scalar(select(PlanPublicationIntent).where(
        PlanPublicationIntent.plan_id == plan_id,
    ).with_for_update().execution_options(populate_existing=True))
    if intent is not None:
        if intent.user_id != user_id or intent.tenant_id != tenant_id:
            raise HTTPException(status_code=404, detail="PLAN_NOT_FOUND")
        if intent.status == "published":
            return intent
        if intent.status == "superseded":
            return intent
        if intent.status == "rejected":
            head = await session.get(PlanPublicationHead, user_id)
            if state.get("_plan_publication_claim") or head is None or head.generation != intent.generation:
                return intent
            if intent.payload_hash != payload_hash(state):
                raise HTTPException(status_code=409, detail="PLAN_CONFIRMATION_CONFLICT")
            # Automatic compensation stops on business errors. A deliberate
            # same-intent replay may succeed after account/scope was repaired,
            # without becoming a new confirmation ahead of a later Plan B.
            intent.status, intent.error_code = "pending", None
            intent.state_json, intent.next_attempt_at = publication_payload(state), datetime.now(UTC)
            intent.claim_token, intent.lease_until = None, None
            return intent
        if intent.status == "needs_confirmation" and not reaffirm_legacy:
            raise HTTPException(status_code=409, detail="PLAN_CONFIRMATION_REQUIRED")
        if publication_payload(intent.state_json) != publication_payload(state):
            raise HTTPException(status_code=409, detail="PLAN_CONFIRMATION_CONFLICT")
        if intent.status != "needs_confirmation":
            return intent
    elif (existing := await session.get(Plan, plan_id)) is not None:
        # Compatibility for a published row inserted outside this service.
        if existing.user_id != user_id or existing.tenant_id != tenant_id:
            raise HTTPException(status_code=404, detail="PLAN_NOT_FOUND")
        return None
    head = await session.get(PlanPublicationHead, user_id)
    if head is None:
        head = PlanPublicationHead(user_id=user_id, tenant_id=tenant_id, generation=0)
        session.add(head)
    head.generation += 1
    head.updated_at = datetime.now(UTC)
    await session.execute(update(PlanPublicationIntent).where(
        PlanPublicationIntent.user_id == user_id, PlanPublicationIntent.tenant_id == tenant_id,
        PlanPublicationIntent.status == "pending",
    ).values(status="superseded", error_code="PLAN_CONFIRMATION_SUPERSEDED", claim_token=None,
             lease_until=None, state_json={}))
    if intent is None:
        intent = PlanPublicationIntent(plan_id=plan_id, tenant_id=tenant_id, user_id=user_id,
                                       generation=head.generation, state_json=publication_payload(state),
                                       payload_hash=payload_hash(state))
        session.add(intent)
    else:
        intent.generation, intent.status, intent.error_code = head.generation, "pending", None
        intent.payload_hash = payload_hash(state)
    intent.thread_id = state.get("_context_thread_id")
    intent.confirmed_at = datetime.now(UTC)
    await session.flush()
    return intent


async def prepare_publication(ctx, local_id, state, *, reaffirm_legacy=False):
    try:
        plan_id = uuid.UUID(local_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="INVALID_PLAN_ID") from None
    mode, raw_kb = state.get("plan_mode"), state.get("kb_id")
    if mode not in {"course_bound", "goal_only"}:
        raise HTTPException(status_code=400, detail="INVALID_PLAN_MODE")
    if mode == "course_bound" and not raw_kb:
        raise HTTPException(status_code=400, detail="KB_REQUIRED")
    if mode == "goal_only" and raw_kb:
        raise HTTPException(status_code=400, detail="GOAL_ONLY_KB_FORBIDDEN")
    if raw_kb:
        try:
            uuid.UUID(str(raw_kb))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="INVALID_KB_ID") from None
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        return await capture_confirmation(session, ctx.tenant_id, ctx.user_id, plan_id, state,
                                          reaffirm_legacy=reaffirm_legacy)


async def check_publication(session, ctx, plan_id, state):
    intent = await session.scalar(select(PlanPublicationIntent).where(
        PlanPublicationIntent.plan_id == plan_id,
    ).with_for_update().execution_options(populate_existing=True))
    if intent is None:
        return None
    if intent.status == "published":
        raise HTTPException(status_code=409, detail="PLAN_DELETED")
    head = await session.get(PlanPublicationHead, ctx.user_id)
    if intent.status == "needs_confirmation":
        raise HTTPException(status_code=409, detail="PLAN_CONFIRMATION_REQUIRED")
    if intent.status == "superseded" or head is None or head.generation != intent.generation:
        raise HTTPException(status_code=409, detail="PLAN_CONFIRMATION_SUPERSEDED")
    if intent.status == "rejected":
        raise HTTPException(status_code=409, detail="PLAN_SAVE_REJECTED")
    claim = state.get("_plan_publication_claim")
    if claim and str(intent.claim_token) != claim:
        raise HTTPException(status_code=409, detail="PLAN_PUBLICATION_LEASE_LOST")
    if publication_payload(intent.state_json) != publication_payload(state):
        raise HTTPException(status_code=409, detail="PLAN_CONFIRMATION_CONFLICT")
    return intent


def publication_succeeded(intent, state):
    if intent is not None:
        intent.status, intent.error_code = "published", None
        intent.claim_token, intent.lease_until = None, None
        intent.state_json = {}
        if not state.get("_plan_publication_claim"):
            intent.attempts += 1


async def publication_failed(ctx, local_id, state, exc):
    """Never overwrite a success or a newer worker's claim after a late failure."""
    code = exc.detail if (isinstance(exc, HTTPException) and isinstance(exc.detail, str)
                          and exc.detail in PUBLICATION_ERRORS) else type(exc).__name__
    permanent = isinstance(exc, HTTPException) and exc.status_code < 500
    async with tenant_session(ctx.tenant_id) as session:
        from .learner_memory import lock_memory

        await lock_memory(session, ctx.user_id)
        await lock_plan_lifecycle(session, ctx.tenant_id, ctx.user_id)
        intent = await session.scalar(select(PlanPublicationIntent).where(
            PlanPublicationIntent.plan_id == uuid.UUID(local_id), PlanPublicationIntent.user_id == ctx.user_id,
        ).with_for_update())
        if intent is None or intent.status != "pending":
            return
        claim = state.get("_plan_publication_claim")
        if claim and str(intent.claim_token) != claim:
            return
        if not claim:
            intent.attempts += 1
        intent.error_code = code[:96]
        if permanent:
            intent.status = "superseded" if code == "PLAN_CONFIRMATION_SUPERSEDED" else "rejected"
            intent.state_json = {}
        else:
            intent.next_attempt_at = datetime.now(UTC) + timedelta(seconds=min(300, 15 * 2 ** min(intent.attempts, 5)))
        if claim:
            intent.claim_token, intent.lease_until = None, None


async def current_approved_payload(session, intent):
    """A retained confirmed artifact can recover without restarting a model."""
    state = dict(intent.state_json)
    if intent.thread_id:
        row = await session.get(HarnessSession, intent.thread_id)
        if row is None:
            # Task retention does not revoke a committed user confirmation.
            # The outbox remains its authority, with current scope checked at publication.
            return state
        if row.user_id != intent.user_id or not row.state.get("plan_confirmed"):
            raise HTTPException(status_code=409, detail="PLAN_CONFIRMATION_REQUIRED")
        if publication_payload(row.state) != publication_payload(intent.state_json):
            raise HTTPException(status_code=409, detail="PLAN_CONFIRMATION_CONFLICT")
        state.update(_context_thread_id=intent.thread_id, _context_generation=row.context_generation)
        if row.state.get("_thread_lock_owner"):
            state["_thread_lock_owner"] = row.state["_thread_lock_owner"]
    return state
