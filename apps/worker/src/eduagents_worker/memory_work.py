"""ARQ workers for durable memory embedding and extraction outboxes."""

from __future__ import annotations

from datetime import UTC, datetime

from eduagents_api.db import internal_cleanup_session
from eduagents_api.learner_memory import create_learner_memory
from eduagents_api.models import LearnerInsight, LearnerMemoryCursor, LearnerMemoryHead
from eduagents_core.config import get_settings
from eduagents_core.education.memory import MEMORY_TTL
from eduagents_core.embedding.providers import create_embedder
from eduagents_core.logging import get_logger
from sqlalchemy import and_, func, or_, select

log = get_logger("memory_work")


async def embedding_service(ctx):
    if "memory_embedding_service" not in ctx:
        settings = ctx.get("settings") or get_settings()
        ctx["memory_embedding_service"] = await create_learner_memory(settings, create_embedder(settings))
    return ctx["memory_embedding_service"]


async def embed_learner_memory(ctx, tenant_id, user_id, memory_id, revision=None):
    service = await embedding_service(ctx)
    return await service.precompute_memory(tenant_id, user_id, memory_id, revision)


async def reconcile_memory_work(ctx):
    """Bounded metadata scan; actual work uses user RLS and transaction locks."""
    pool = ctx.get("redis") or ctx.get("arq")
    if pool is None:
        return "no_queue"
    now = datetime.now(UTC)
    async with internal_cleanup_session() as session:
        cursors = (await session.scalars(select(LearnerMemoryCursor).where(
            LearnerMemoryCursor.status.in_(["pending", "running"]), LearnerMemoryCursor.attempts < 3,
            or_(LearnerMemoryCursor.lease_until.is_(None), LearnerMemoryCursor.lease_until <= now))
            .order_by(LearnerMemoryCursor.target_at, LearnerMemoryCursor.session_id).limit(50))).all()
        pending = (await session.execute(select(LearnerInsight.tenant_id, LearnerInsight.user_id,
            LearnerInsight.id, LearnerInsight.revision, LearnerInsight.embedding_attempts)
            .outerjoin(LearnerMemoryHead, and_(LearnerMemoryHead.user_id == LearnerInsight.user_id,
                                             LearnerMemoryHead.scope_key == LearnerInsight.scope_key)).where(
            LearnerInsight.status == "active", LearnerInsight.suppressed.is_(False),
            or_(LearnerInsight.user_corrected.is_(True), LearnerInsight.expires_at > now,
                and_(LearnerInsight.expires_at.is_(None),
                     func.coalesce(LearnerInsight.observed_at, LearnerInsight.created_at) > now - MEMORY_TTL)),
            or_(LearnerInsight.scope_key.is_(None), LearnerMemoryHead.current_id == LearnerInsight.id),
            LearnerInsight.embedding_status.in_(["pending", "failed", "running"]),
            LearnerInsight.embedding_attempts < 3,
            or_(LearnerInsight.embedding_lease_until.is_(None), LearnerInsight.embedding_lease_until <= now))
            .order_by(LearnerInsight.created_at, LearnerInsight.id).limit(50))).all()
    from eduagents_api.memory_work import request_reflection

    reflected = embedded = 0
    if get_settings().gateway_mode != "stub":
        for cursor in cursors:
            try:
                reflected += int(await request_reflection(cursor.tenant_id, cursor.user_id,
                                                          cursor.session_id, pool, extend=False))
            except Exception as exc:
                log.warning("memory_recovery_enqueue_failed", error=type(exc).__name__)
    service = await embedding_service(ctx)
    if service.semantic_enabled and service.embedder is not None:
        for tid, uid, memory_id, revision, attempts in pending:
            try:
                await pool.enqueue_job("embed_learner_memory", str(tid), str(uid), str(memory_id), revision,
                    _job_id=f"memory-embedding:{memory_id}:{revision}:{attempts}")
                embedded += 1
            except Exception as exc:
                log.warning("memory_embedding_enqueue_failed", error=type(exc).__name__)
    return f"reflection:{reflected},embedding:{embedded}"
