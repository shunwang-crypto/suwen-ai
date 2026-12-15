"""Host-owned memory admission and retrieval, scoped by authenticated identity."""

from __future__ import annotations

import asyncio
import math
import uuid
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from eduagents_core.config import Settings
from eduagents_core.education.memory import (
    effective_status,
    latest_observations,
    recall,
)
from eduagents_core.embedding.providers import embed_documents_compat, embed_queries_compat
from eduagents_core.logging import get_logger
from sqlalchemy import and_, or_, select, text
from sqlalchemy.orm import undefer

from .db import tenant_session
from .models import (
    KnowledgeComponent,
    LearnerInsight,
    LearnerMemoryHead,
    LearnerMemoryPolicy,
    OrgMember,
    UserPreference,
)

log = get_logger("learner_memory")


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
        settings.embedding_query_instruction,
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


async def revise_memory(session, ctx, *, memory_ids=None, all_memory=False,
                        stop_old_extraction=False, rejected_text=None):
    """Caller holds lock_memory. Extraction revision is not context generation."""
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
    # Source receipts/scoped boundaries replace permanent text fingerprints.
    policy.blocked_fingerprints = []
    await session.flush()
    from .memory_context import invalidate_contexts

    await invalidate_contexts(session, ctx, memory_ids=memory_ids, all_memory=all_memory)


def insight_payload(row, name="", aliases=None):
    return {
        "id": str(row.id), "kc_id": str(row.kc_id) if row.kc_id else None,
        "kb_id": str(row.kb_id) if row.kb_id else None,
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
    """Persistent semantic vectors with two bounded, leased query-time repairs."""

    max_query_repairs = 2

    def __init__(self, embedder=None, *, semantic_enabled=False, timeout=4.0, embedding_namespace=None):
        self.embedder, self.semantic_enabled, self.timeout = embedder, semantic_enabled, timeout
        self.embedding_namespace = embedding_namespace or type(embedder).__qualname__
        self._embedding_slots = asyncio.Semaphore(2)

    async def ensure_context(self, state):
        from .memory_context import ensure_context
        return await ensure_context(state)

    async def check_context(self, state):
        from .memory_context import check_context
        return await check_context(state)

    async def register_dependencies(self, state, result):
        from .memory_context import register_dependencies
        return await register_dependencies(state, result)

    async def snapshot(self, state):
        uid, tid = uuid.UUID(state["user_id"]), uuid.UUID(state["tenant_id"])
        async with tenant_session(tid) as session:
            pref = await session.get(UserPreference, uid)
            policy = await session.get(LearnerMemoryPolicy, uid)
            has_memories = await session.scalar(select(LearnerInsight.id).where(
                LearnerInsight.user_id == uid, LearnerInsight.status == "active",
            ).limit(1)) is not None
            return {"revision": policy.revision if policy else 0,
                    "enabled": pref.personalization_enabled if pref else True,
                    "has_memories": has_memories}

    async def search(self, state, query, kc_names, limit=4):
        uid, tid = uuid.UUID(state["user_id"]), uuid.UUID(state["tenant_id"])
        query = query[:500]
        semantic = self.semantic_enabled and self.embedder is not None and bool(query.strip())
        async with tenant_session(tid) as session:
            org_ids = tuple(str(v) for v in (await session.scalars(
                select(OrgMember.org_id).where(OrgMember.user_id == uid)
            )).all())
        async with tenant_session(tid, org_ids=org_ids) as session:
            pref = await session.get(UserPreference, uid)
            if pref is not None and not pref.personalization_enabled:
                return {"memories": [], "disabled": True}
            stmt = (
                select(LearnerInsight, KnowledgeComponent.canonical_name, KnowledgeComponent.aliases,
                       LearnerMemoryHead.current_id, LearnerMemoryHead.observation_id)
                .outerjoin(KnowledgeComponent, KnowledgeComponent.id == LearnerInsight.kc_id)
                .outerjoin(LearnerMemoryHead, and_(LearnerMemoryHead.user_id == uid,
                                                   LearnerMemoryHead.scope_key == LearnerInsight.scope_key))
                .where(LearnerInsight.user_id == uid, LearnerInsight.tenant_id == tid,
                       or_(LearnerInsight.kc_id.is_(None), KnowledgeComponent.id.isnot(None)))
                .order_by(LearnerInsight.created_at.desc(), LearnerInsight.id.desc()).limit(100)
            )
            kb_ids = state.get("kb_ids") or ([state["kb_id"]] if state.get("kb_id") else [])
            if kb_ids:
                courses = [uuid.UUID(k) for k in kb_ids]
                stmt = stmt.where(or_(LearnerInsight.kb_id.in_(courses), KnowledgeComponent.kb_id.in_(courses)))
            if semantic:
                stmt = stmt.add_columns(LearnerInsight.embedding_key, LearnerInsight.embedding)
            rows = (await session.execute(stmt)).all()
            items = []
            for row in rows:
                item = insight_payload(row[0], row[1], row[2])
                if row[0].scope_key is not None:
                    item.update(head_current=row[3] == row[0].id,
                                head_observation_id=str(row[4]) if row[4] else None)
                items.append(item)
            stored = {str(row[0].id): (row[5], row[6]) for row in rows if row[5] and row[6]} if semantic else {}
        now, scores = datetime.now(UTC), {}
        lexical = recall(items, query, kc_names[:8], now=now, limit=limit)
        if semantic:
            eligible = [v for v in latest_observations(items, now=now) if effective_status(v, now) == "active"]
            if eligible:
                scores = await self._semantic_scores(uid, tid, query, eligible, stored,
                                                      repair=not lexical["memories"])
        result = {**recall(items, query, kc_names[:8], now=now, limit=limit, semantic_scores=scores),
                  "retrieval_mode": "hybrid" if scores else "lexical"}
        return await self._validate_result(tid, uid, result)

    async def _validate_result(self, tid, uid, result):
        """Unrelated extraction policy changes do not invalidate valid recall."""
        selected = {memory["id"]: memory for memory in result["memories"]}
        for memory in result["memories"]:
            if observation := memory.get("newer_observation"):
                selected[observation["id"]] = observation
        async with tenant_session(tid) as session:
            await lock_memory(session, uid)
            pref = await session.get(UserPreference, uid)
            if pref and not pref.personalization_enabled:
                return {"memories": [], "disabled": True, "memory_changed": True,
                        "retrieval_mode": result["retrieval_mode"]}
            rows = (await session.execute(select(LearnerInsight, LearnerMemoryHead.current_id,
                LearnerMemoryHead.observation_id).outerjoin(LearnerMemoryHead, and_(
                    LearnerMemoryHead.user_id == uid, LearnerMemoryHead.scope_key == LearnerInsight.scope_key))
                .where(LearnerInsight.user_id == uid,
                       LearnerInsight.id.in_([uuid.UUID(cid) for cid in selected])))).all() if selected else []
            current = {}
            for row, head_id, observation_id in rows:
                expected = selected[str(row.id)]
                if (row.revision == expected.get("revision")
                        and effective_status(insight_payload(row), datetime.now(UTC)) == "active"):
                    current[str(row.id)] = (row.scope_key is None or head_id == row.id,
                                           row.scope_key is None or observation_id == row.id)
        retained = []
        for memory in result["memories"]:
            if not current.get(memory["id"], (False, False))[0]:
                continue
            if (observation := memory.get("newer_observation")) and not current.get(observation["id"], (False, False))[1]:
                memory = {key: value for key, value in memory.items() if key not in {"newer_observation", "needs_confirmation"}}
            retained.append(memory)
        if retained != result["memories"]:
            result = {**result, "memories": retained, "memory_changed": True}
        return result

    def embedding_key(self, revision, name, body):
        content = (name + " " + body)[:800]
        return sha256(f"{self.embedding_namespace}\0{revision}\0{content}".encode()).hexdigest(), content

    @staticmethod
    def valid_vector(vector):
        return isinstance(vector, (list, tuple)) and bool(vector) and all(
            type(v) in (int, float) and math.isfinite(v) for v in vector)

    async def embed_texts(self, texts, *, is_query: bool = False):
        async with asyncio.timeout(self.timeout):
            async with self._embedding_slots:
                if is_query:
                    vectors = await embed_queries_compat(self.embedder, texts)
                else:
                    vectors = await embed_documents_compat(self.embedder, texts)
                if len(vectors) != len(texts) or not all(self.valid_vector(v) for v in vectors):
                    raise ValueError("Invalid learner memory embeddings")
                return vectors

    async def precompute_memory(self, tid, uid, memory_id, expected_revision=None):
        """ARQ and query repair share the same database lease and CAS write."""
        if not self.semantic_enabled or self.embedder is None:
            return "disabled"
        tid, uid, memory_id = uuid.UUID(str(tid)), uuid.UUID(str(uid)), uuid.UUID(str(memory_id))
        lease, now = uuid.uuid4(), datetime.now(UTC)
        async with tenant_session(tid) as session:
            await lock_memory(session, uid)
            row = await session.get(LearnerInsight, memory_id, options=[
                undefer(LearnerInsight.embedding), undefer(LearnerInsight.embedding_key)])
            pref = await session.get(UserPreference, uid)
            if row is None or row.user_id != uid:
                return "unavailable"
            if pref and not pref.personalization_enabled:
                row.embedding_status, row.embedding_error = "paused", "personalization_disabled"
                return "unavailable"
            if expected_revision is not None and row.revision != expected_revision:
                return "stale"
            if effective_status(insight_payload(row), now) != "active":
                row.embedding_status = "inactive"
                return "inactive"
            if row.scope_key is not None:
                head = await session.get(LearnerMemoryHead, (uid, row.scope_key))
                if head is None or head.current_id != row.id:
                    return "inactive"
            orgs = tuple(str(value) for value in (await session.scalars(
                select(OrgMember.org_id).where(OrgMember.user_id == uid))).all())
            if orgs:
                await session.execute(text("SELECT set_config('app.org_ids', :oids, true)"), {"oids": ",".join(orgs)})
            name = await session.scalar(select(KnowledgeComponent.canonical_name).where(KnowledgeComponent.id == row.kc_id)) if row.kc_id else ""
            if row.kc_id and name is None:
                return "unavailable"
            key, body = self.embedding_key(row.revision, name or "", row.text)
            if row.embedding_key == key and self.valid_vector(row.embedding):
                row.embedding_status, row.embedding_error, row.embedding_attempts = "ready", None, 0
                return "cached"
            if row.embedding_lease_until and row.embedding_lease_until > now:
                return "busy"
            if row.embedding_attempts >= 3:
                return "failed"
            row.embedding_lease, row.embedding_lease_until = lease, now + timedelta(seconds=max(30, self.timeout + 5))
            row.embedding_status, row.embedding_error = "running", None
            row.embedding_attempts += 1
            version = row.revision
        vector, error = None, None
        try:
            [vector] = await self.embed_texts([body])
        except BaseException as exc:
            error = type(exc).__name__
            if isinstance(exc, asyncio.CancelledError):
                await self._finish_embedding(tid, uid, memory_id, lease, version, key, None, error)
                raise
        return await self._finish_embedding(tid, uid, memory_id, lease, version, key, vector, error)

    async def _finish_embedding(self, tid, uid, memory_id, lease, version, key, vector, error):
        async with tenant_session(tid) as session:
            await lock_memory(session, uid)
            row = await session.get(LearnerInsight, memory_id)
            pref = await session.get(UserPreference, uid)
            if row is None or row.user_id != uid or row.embedding_lease != lease:
                return "stale"
            row.embedding_lease, row.embedding_lease_until = None, None
            head = await session.get(LearnerMemoryHead, (uid, row.scope_key)) if row.scope_key else None
            if (row.revision != version or pref and not pref.personalization_enabled
                    or effective_status(insight_payload(row), datetime.now(UTC)) != "active"
                    or row.scope_key and (head is None or head.current_id != row.id)):
                row.embedding_status = "pending"
                return "stale"
            if error:
                row.embedding_status, row.embedding_error = "failed", error[:512]
                log.warning("memory_embedding_failed", memory_id=str(memory_id), revision=version, error=error)
                return "failed"
            row.embedding_key, row.embedding = key, vector
            row.embedding_status, row.embedding_error, row.embedding_attempts = "ready", None, 0
            return "ready"

    async def _semantic_scores(self, uid, tid, query, eligible, stored, *, repair=True):
        vectors, missing = {}, []
        for item in eligible:
            key, _ = self.embedding_key(item["revision"], item["kc_name"], item["text"])
            stored_key, vector = stored.get(item["id"], (None, None))
            if stored_key == key and self.valid_vector(vector):
                vectors[item["id"]] = vector
            else:
                missing.append(item)
        if not vectors and not repair:
            return {}
        repairs = missing[:self.max_query_repairs] if repair else []
        query_vector = None
        try:
            async with asyncio.timeout(self.timeout):
                [query_vector] = await self.embed_texts([query], is_query=True)
                for item in repairs:
                    await self.precompute_memory(tid, uid, item["id"], item["revision"])
                if repairs:
                    async with tenant_session(tid) as session:
                        rows = (await session.execute(select(LearnerInsight.id, LearnerInsight.revision,
                            LearnerInsight.embedding_key, LearnerInsight.embedding).where(
                            LearnerInsight.user_id == uid, LearnerInsight.id.in_([uuid.UUID(v["id"]) for v in repairs])))).all()
                    for cid, version, key, vector in rows:
                        candidate = next(item for item in missing if item["id"] == str(cid))
                        expected, _ = self.embedding_key(candidate["revision"], candidate["kc_name"], candidate["text"])
                        if version == candidate["revision"] and key == expected and self.valid_vector(vector):
                            vectors[str(cid)] = vector
        except Exception as exc:
            log.warning("memory_query_embedding_failed", error=type(exc).__name__)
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
