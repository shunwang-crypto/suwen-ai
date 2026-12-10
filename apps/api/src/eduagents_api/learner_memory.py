"""Host-owned memory admission and retrieval, scoped by authenticated identity."""

from __future__ import annotations

import asyncio
import math
import uuid
from datetime import UTC, datetime
from hashlib import sha256

from eduagents_core.config import Settings
from eduagents_core.education.memory import (
    effective_status,
    fingerprint,
    latest_observations,
    recall,
)
from eduagents_core.logging import get_logger
from sqlalchemy import bindparam, select, text, update

from .db import tenant_session
from .models import (
    KnowledgeComponent,
    LearnerInsight,
    LearnerMemoryPolicy,
    OrgMember,
    UserPreference,
)

log = get_logger("learner_memory")
_EMBEDDING_BATCH = 4


async def create_learner_memory(settings: Settings, embedder=None) -> LearnerMemoryService:
    semantic_enabled = settings.embedding_mode in {"live", "ollama"} and settings.memory_semantic_mode != "disabled"
    if settings.memory_semantic_mode == "local":
        try:
            from eduagents_core.embedding.memory_local import LocalMemoryEmbedder

            embedder = await asyncio.to_thread(LocalMemoryEmbedder, settings.memory_model_cache_dir)
            semantic_enabled = True
        except Exception:
            log.warning("local_memory_embeddings_unavailable")
            embedder, semantic_enabled = None, False
    embedding_namespace = repr((
        settings.memory_semantic_mode, settings.embedding_mode, settings.embedding_model,
        settings.embedding_dim, settings.ollama_embedding_url, settings.embedding_base_url,
        getattr(embedder, "model_name", ""),
    ))
    return LearnerMemoryService(
        embedder, semantic_enabled=semantic_enabled, embedding_namespace=embedding_namespace,
    )


async def lock_memory(session, user_id):
    # Serializes extraction and correction even before the first policy row.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"learner-memory:{user_id}"},
    )


async def revise_memory(session, ctx, *, rejected_text=None, stop_old_extraction=False):
    """Caller holds lock_memory. Keep no plaintext copy of erased memories."""
    policy = await session.get(LearnerMemoryPolicy, ctx.user_id)
    if policy is None:
        policy = LearnerMemoryPolicy(
            tenant_id=ctx.tenant_id, user_id=ctx.user_id, revision=0, blocked_fingerprints=[]
        )
        session.add(policy)
    policy.revision += 1
    policy.updated_at = datetime.now(UTC)
    if stop_old_extraction:
        policy.extraction_after = policy.updated_at
    if rejected_text:
        policy.blocked_fingerprints = sorted({*(policy.blocked_fingerprints or []), fingerprint(rejected_text)})
    await session.flush()
    # Remove recalled tool history and compaction summaries immediately. The
    # original chat messages and submitted business artifacts remain intact.
    await session.execute(text(
        "UPDATE harness_sessions SET native_archive='{}'::jsonb,native_session_id='' WHERE user_id=:uid"
    ), {"uid": ctx.user_id})


def insight_payload(row, name="", aliases=None):
    return {
        "id": str(row.id), "kc_id": str(row.kc_id) if row.kc_id else None,
        "kc_name": name or "", "aliases": aliases or [],
        "source": row.source, "kind": row.kind, "text": row.text,
        "session_id": str(row.session_id) if row.session_id else None,
        "source_message_id": str(row.source_message_id) if row.source_message_id else None,
        "observed_at": row.observed_at, "expires_at": row.expires_at,
        "updated_at": row.updated_at, "revision": row.revision,
        "user_corrected": bool(row.user_corrected), "status": row.status,
        "suppressed": bool(row.suppressed), "created_at": row.created_at,
    }


class LearnerMemoryService:
    def __init__(self, embedder=None, *, semantic_enabled=False, timeout=4.0, embedding_namespace=None):
        self.embedder, self.semantic_enabled, self.timeout = embedder, semantic_enabled, timeout
        self.embedding_namespace = embedding_namespace or type(embedder).__qualname__

    async def snapshot(self, state):
        uid, tid = uuid.UUID(state["user_id"]), uuid.UUID(state["tenant_id"])
        async with tenant_session(tid) as session:
            pref = await session.get(UserPreference, uid)
            policy = await session.get(LearnerMemoryPolicy, uid)
            has_memories = await session.scalar(select(LearnerInsight.id).where(
                LearnerInsight.user_id == uid,
            ).limit(1)) is not None
            return {"revision": policy.revision if policy else 0,
                    "enabled": pref.personalization_enabled if pref else True,
                    "has_memories": has_memories}

    async def search(self, state, query, kc_names, limit=4):
        uid, tid = uuid.UUID(state["user_id"]), uuid.UUID(state["tenant_id"])
        semantic = self.semantic_enabled and self.embedder is not None and bool(query.strip())
        query = query[:500]
        # Membership comes from the host, never from model tool arguments.
        async with tenant_session(tid) as session:
            org_ids = tuple(str(v) for v in (await session.scalars(
                select(OrgMember.org_id).where(OrgMember.user_id == uid)
            )).all())
        async with tenant_session(tid, org_ids=org_ids) as session:
            pref = await session.get(UserPreference, uid)
            if pref is not None and not pref.personalization_enabled:
                return {"memories": [], "disabled": True}
            policy = await session.get(LearnerMemoryPolicy, uid)
            revision = policy.revision if policy else 0
            stmt = (
                select(LearnerInsight, KnowledgeComponent.canonical_name, KnowledgeComponent.aliases)
                .outerjoin(KnowledgeComponent, KnowledgeComponent.id == LearnerInsight.kc_id)
                .where(LearnerInsight.user_id == uid, LearnerInsight.tenant_id == tid)
                .order_by(LearnerInsight.created_at.desc(), LearnerInsight.id.desc()).limit(100)
            )
            kb_ids = state.get("kb_ids") or ([state["kb_id"]] if state.get("kb_id") else [])
            if kb_ids:
                stmt = stmt.where(KnowledgeComponent.kb_id.in_([uuid.UUID(k) for k in kb_ids]))
            if semantic:
                stmt = stmt.add_columns(LearnerInsight.embedding_key, LearnerInsight.embedding)
            rows = (await session.execute(stmt)).all()
            items = [insight_payload(row[0], row[1], row[2]) for row in rows]
            stored = {str(row[0].id): (row[3], row[4]) for row in rows if row[3] and row[4]} if semantic else {}
        now = datetime.now(UTC)
        scores = {}
        if semantic:
            eligible = [v for v in latest_observations(items, now=now) if effective_status(v, now) == "active"]
            if eligible:
                scores = await self._semantic_scores(uid, tid, query, eligible, stored)
                current = await self.snapshot(state)
                if current["revision"] != revision or not current["enabled"]:
                    return {"memories": [], "memory_changed": True, "retrieval_mode": "hybrid" if scores else "lexical"}
        return {
            **recall(items, query, kc_names[:8], now=now, limit=limit, semantic_scores=scores),
            "retrieval_mode": "hybrid" if scores else "lexical",
        }

    async def _semantic_scores(self, uid, tid, query, eligible, stored):
        vectors = {}
        pending = [(None, query)]
        candidates = {}
        for item in eligible:
            memory_id, revision = item["id"], item["revision"]
            embedding_text = (item["kc_name"] + " " + item["text"])[:800]
            key = sha256(f"{self.embedding_namespace}\0{revision}\0{embedding_text}".encode()).hexdigest()
            stored_key, stored_vector = stored.get(memory_id, (None, None))
            if stored_key == key:
                vectors[memory_id] = stored_vector
            else:
                pending.append((memory_id, embedding_text))
                candidates[memory_id] = (revision, key)

        new_vectors = []
        query_vector = None
        try:
            async with asyncio.timeout(self.timeout):
                for start in range(0, len(pending), _EMBEDDING_BATCH):
                    batch = pending[start:start + _EMBEDDING_BATCH]
                    embedded = await self.embedder.embed([body for _, body in batch])
                    if len(embedded) != len(batch) or any(
                        not vector or not all(math.isfinite(v) for v in vector) for vector in embedded
                    ):
                        raise ValueError("Invalid learner memory embeddings")
                    for (memory_id, _), vector in zip(batch, embedded, strict=True):
                        if memory_id is None:
                            query_vector = vector
                            continue
                        if len(vector) != len(query_vector):
                            raise ValueError("Learner memory embedding dimension mismatch")
                        vectors[memory_id] = vector
                        revision, key = candidates[memory_id]
                        new_vectors.append({
                            "target_id": uuid.UUID(memory_id), "target_revision": revision,
                            "new_key": key, "new_embedding": vector,
                        })
        except Exception:
            # Retain completed batches if a cold lookup runs out of time.
            pass

        if new_vectors:
            table = LearnerInsight.__table__
            stmt = update(table).where(
                table.c.user_id == uid, table.c.tenant_id == tid,
                table.c.id == bindparam("target_id"), table.c.revision == bindparam("target_revision"),
            ).values(embedding_key=bindparam("new_key"), embedding=bindparam("new_embedding"))
            try:
                async with tenant_session(tid) as session:
                    await session.execute(stmt, new_vectors)
            except Exception:
                log.warning("memory_embedding_cache_write_failed")

        if query_vector is None:
            return {}
        query_norm = math.sqrt(sum(v * v for v in query_vector))
        scores = {}
        for memory_id, vector in vectors.items():
            if len(vector) == len(query_vector):
                norm = math.sqrt(sum(v * v for v in vector))
                similarity = sum(a * b for a, b in zip(query_vector, vector, strict=True)) / max(query_norm * norm, 1e-12)
                if math.isfinite(similarity):
                    scores[memory_id] = similarity
        return scores
