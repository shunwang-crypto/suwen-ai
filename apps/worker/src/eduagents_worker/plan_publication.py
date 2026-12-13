"""Recover confirmed plans from PostgreSQL; Redis is only the worker scheduler."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from eduagents_api.db import internal_cleanup_session, tenant_session
from eduagents_api.deps import AuthContext
from eduagents_api.models import OrgMember, PlanPublicationIntent, User
from eduagents_api.plan_publication import current_approved_payload, publication_failed
from eduagents_api.services import finalize_plan
from eduagents_core.config import get_settings
from eduagents_core.logging import get_logger
from fastapi import HTTPException
from sqlalchemy import or_, select

log = get_logger("plan_publication")


async def reconcile_plan_publications(ctx: dict):
    settings = ctx.get("settings") or get_settings()
    limit = getattr(settings, "plan_publication_batch_size", 20)
    max_attempts = getattr(settings, "plan_publication_max_attempts", 5)
    now = datetime.now(UTC)
    async with internal_cleanup_session() as session:
        candidates = (await session.execute(select(
            PlanPublicationIntent.plan_id, PlanPublicationIntent.tenant_id, PlanPublicationIntent.user_id,
        ).where(PlanPublicationIntent.status == "pending", PlanPublicationIntent.attempts < max_attempts,
                PlanPublicationIntent.next_attempt_at <= now,
                or_(PlanPublicationIntent.lease_until.is_(None), PlanPublicationIntent.lease_until < now))
            .order_by(PlanPublicationIntent.next_attempt_at, PlanPublicationIntent.plan_id).limit(limit))).all()
    result = {"claimed": 0, "published": 0, "failed": 0}
    for plan_id, tenant_id, user_id in candidates:
        token = uuid.uuid4()
        async with tenant_session(tenant_id) as session:
            intent = await session.scalar(select(PlanPublicationIntent).where(
                PlanPublicationIntent.plan_id == plan_id, PlanPublicationIntent.status == "pending",
                PlanPublicationIntent.attempts < max_attempts, PlanPublicationIntent.next_attempt_at <= now,
                or_(PlanPublicationIntent.lease_until.is_(None), PlanPublicationIntent.lease_until < now),
            ).with_for_update(skip_locked=True))
            if intent is None:
                continue
            intent.claim_token, intent.lease_until = token, now + timedelta(minutes=5)
            intent.attempts += 1
            result["claimed"] += 1
        auth = AuthContext(user_id, tenant_id, "student", "plan-publication")
        state = {"_plan_publication_claim": str(token)}
        try:
            async with tenant_session(tenant_id) as session:
                intent = await session.get(PlanPublicationIntent, plan_id)
                if intent is None or intent.claim_token != token or intent.status != "pending":
                    continue
                user = await session.get(User, user_id)
                if user is None or user.status != "active":
                    raise HTTPException(status_code=403, detail="ACCOUNT_DISABLED")
                # Membership is loaded from PG, never from a historical Redis cache.
                org_ids = tuple(str(value) for value in (await session.scalars(
                    select(OrgMember.org_id).where(OrgMember.user_id == user_id)
                )).all())
                state.update(await current_approved_payload(session, intent))
                auth = AuthContext(user_id, tenant_id, user.role, "plan-publication", org_ids=org_ids)
            await finalize_plan(auth, str(plan_id), state)
            result["published"] += 1
        except Exception as exc:
            result["failed"] += 1
            # finalize_plan records its own publication failures; admission errors
            # above have not reached that function and need the same token fence.
            try:
                await publication_failed(auth, str(plan_id), state, exc)
            except Exception:
                log.exception("plan_publication_error_record_failed", plan_id=str(plan_id))
            log.warning("plan_publication_recovery_failed", plan_id=str(plan_id), error=type(exc).__name__)
    return result
