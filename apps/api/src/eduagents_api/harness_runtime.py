"""Tenant storage and native task admission; DSH owns agent execution."""

from __future__ import annotations

import asyncio
import json
import uuid
import weakref
from contextlib import asynccontextmanager

from eduagents_core.education.memory import MEMORY_TOOL_POLICY
from eduagents_core.gateway.base import ChatResult, StreamDelta, message_text
from eduagents_core.harness.gateway import HarnessGateway, validate_installation
from eduagents_core.harness.task import AgentTask, TaskRecord, refresh_memory_context
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import or_, select, text

from .db import tenant_session
from .models import Chunk, Document, OrgMember

_KINDS = ("qa", "quiz", "plan", "tutor", "chat", "researcher", "planner", "reviewer")


async def _evidence_org_ids(state):
    """Historical checkpoints cannot preserve a revoked organization grant."""
    tenant = state["tenant_id"]
    requested = set(state.get("owner_ids") or []) - {tenant}
    if not requested:
        return ()
    user_id = state.get("user_id") or tenant
    async with tenant_session(user_id) as session:
        memberships = await session.scalars(select(OrgMember.org_id).where(
            OrgMember.user_id == uuid.UUID(user_id)))
        return tuple(str(org) for org in memberships if str(org) in requested)


async def section_sources(state, anchor, heading):
    """Read a bounded section around an authorized hit from the same document."""
    if anchor["kb_id"] not in (state.get("kb_ids") or [state.get("kb_id")]):
        return []
    tenant_id = state["tenant_id"]
    org_ids = await _evidence_org_ids(state)
    async with tenant_session(tenant_id, org_ids=org_ids) as session:
        rows = (await session.scalars(
            select(Chunk).join(Document, Document.id == Chunk.doc_id).where(
                Document.id == uuid.UUID(anchor["doc_id"]),
                Document.kb_id == uuid.UUID(anchor["kb_id"]),
                Chunk.parent_id.isnot(None),
                or_(Chunk.heading_path == heading, Chunk.heading_path.startswith(f"{heading} > ", autoescape=True)),
            ).order_by(Chunk.heading_path, Chunk.id).limit(20)
        )).all()
        return [{
            "chunk_id": str(row.id), "doc_id": str(row.doc_id), "kb_id": anchor["kb_id"],
            "tenant_id": str(row.tenant_id),
            "text": row.text, "heading_path": row.heading_path, "page_start": row.page_start,
        } for row in rows]


async def validate_evidence(state, items):
    """Check current PG ownership, child identity, original text and version."""
    from eduagents_core.retrieval.sanitize import sanitize_retrieved_text

    candidates = {}
    for item in items:
        try:
            candidates[uuid.UUID(item["chunk_id"])] = item
        except (ValueError, TypeError, KeyError):
            continue
    if not candidates:
        return []
    tenant = state["tenant_id"]
    owners = state.get("owner_ids") or [tenant]
    kb_ids = state.get("kb_ids") or [state.get("kb_id")]
    org_ids = await _evidence_org_ids(state)
    async with tenant_session(tenant, org_ids=org_ids) as session:
        rows = (await session.execute(select(Chunk, Document.version, Document.kb_id).join(
            Document, Document.id == Chunk.doc_id
        ).where(Chunk.id.in_(candidates), Chunk.parent_id.isnot(None),
                Chunk.tenant_id == Document.tenant_id,
                Document.tenant_id.in_([uuid.UUID(owner) for owner in owners]),
                Document.kb_id.in_([uuid.UUID(kb) for kb in kb_ids if kb])))).all()
        valid = []
        for chunk, version, kb_id in rows:
            item = candidates[chunk.id]
            text, _ = sanitize_retrieved_text(chunk.text)
            heading, _ = sanitize_retrieved_text(chunk.heading_path or "")
            if (str(chunk.doc_id) != item["doc_id"] or str(kb_id) != item["kb_id"]
                    or not text.startswith(item["text"]) or heading[:512] != item["heading_path"]
                    or (not item.get("_tenant_inferred") and str(chunk.tenant_id) != item["tenant_id"])
                    or item.get("document_version", version) != version):
                continue
            current = {**item, "tenant_id": str(chunk.tenant_id), "document_version": version,
                       "parent_id": str(chunk.parent_id), "page_start": chunk.page_start, "page_end": chunk.page_end}
            current.pop("_tenant_inferred", None)
            valid.append(current)
        return valid


class PostgresTaskStore:
    def __init__(self, pool, child_slots=None):
        self.pool = pool
        self.child_slots = child_slots
        self._save_locks = weakref.WeakValueDictionary()

    async def ensure_context(self, state):
        from .memory_context import ensure_context

        return await ensure_context(state)

    async def check_context(self, state):
        from .memory_context import check_context

        return await check_context(state)

    async def load(self, thread_id, *, check_running=False):
        _, user_id, _ = HarnessRuntime.parse_thread_id(thread_id)
        query = text(
            "SELECT state,status,pending,native_session_id,native_archive,context_generation,memory_dependencies,context_invalidated FROM harness_sessions "
            "WHERE thread_id=:id AND user_id=:uid"
        )
        params = {"id": thread_id, "uid": user_id}
        interrupted = False
        async with tenant_session(user_id) as session:
            row = (await session.execute(query, params)).mappings().first()
            if check_running and row and row["status"] == "running":
                unlocked = await session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:id, 0))"),
                    {"id": thread_id},
                )
                if unlocked:
                    # The writer may have completed between the read and the probe.
                    row = (await session.execute(query, params)).mappings().first()
                    interrupted = bool(row and row["status"] == "running")
        if not row:
            return TaskRecord()
        state = dict(row["state"])
        state.update(_context_thread_id=thread_id, _context_generation=row["context_generation"],
                     _memory_dependencies=dict(row["memory_dependencies"] or {}))
        if row["context_invalidated"]:
            state["_memory_context_rebuild"] = True
        if interrupted:
            state["failure_code"] = "HARNESS_INTERRUPTED"
        return TaskRecord(
            state, "failed" if interrupted else row["status"], row["pending"],
            row["native_session_id"], dict(row["native_archive"]),
        )

    async def save(self, thread_id, record):
        # Parent checkpoints and concurrent child completions share one record.
        # Serialize snapshots so an earlier transaction cannot overwrite a later one.
        lock = self._save_locks.setdefault(thread_id, asyncio.Lock())
        async with lock:
            await self._save(thread_id, record)

    async def _save(self, thread_id, record):
        kind, user_id, _ = HarnessRuntime.parse_thread_id(thread_id)
        if record.state.get("user_id", user_id) != user_id:
            raise ValueError("harness owner mismatch")
        parent = record.state.get("_parent_thread_id")
        if parent and HarnessRuntime.parse_thread_id(parent)[1] != user_id:
            raise ValueError("harness parent owner mismatch")
        async with tenant_session(user_id) as session:
            from .learner_memory import lock_memory
            await lock_memory(session, user_id)
            outcome = await session.execute(
                text("""
                INSERT INTO harness_sessions
                    (thread_id,tenant_id,user_id,kind,state,status,pending,native_session_id,native_archive,parent_thread_id,agent_name,
                     context_generation,memory_dependencies,dependency_tracking,context_invalidated)
                VALUES (:id,:uid,:uid,:kind,CAST(:state AS jsonb),:status,CAST(:pending AS jsonb),:native_id,CAST(:archive AS jsonb),:parent,:agent_name,
                        :generation,CAST(:dependencies AS jsonb),:tracking,false)
                ON CONFLICT (thread_id) DO UPDATE SET state=EXCLUDED.state,status=EXCLUDED.status,
                    pending=EXCLUDED.pending,native_session_id=EXCLUDED.native_session_id,
                    native_archive=EXCLUDED.native_archive,parent_thread_id=EXCLUDED.parent_thread_id,
                    agent_name=EXCLUDED.agent_name,updated_at=now(),
                    memory_dependencies=harness_sessions.memory_dependencies || EXCLUDED.memory_dependencies,
                    dependency_tracking=harness_sessions.dependency_tracking OR EXCLUDED.dependency_tracking,
                    context_invalidated=false
                WHERE harness_sessions.user_id=EXCLUDED.user_id AND harness_sessions.context_generation=EXCLUDED.context_generation
                RETURNING context_generation
            """),
                {
                    "id": thread_id,
                    "uid": user_id,
                    "kind": kind,
                    "state": json.dumps(record.state, ensure_ascii=False),
                    "status": record.status,
                    "pending": json.dumps(record.pending, ensure_ascii=False)
                    if record.pending is not None
                    else None,
                    "native_id": record.native_session_id,
                    "archive": json.dumps(record.native_archive),
                    "parent": record.state.get("_parent_thread_id") or None,
                    "agent_name": record.state.get("_agent_name") or "",
                    "generation": record.state.get("_context_generation", 1),
                    "dependencies": json.dumps(record.state.get("_memory_dependencies") or {}),
                    "tracking": "_context_thread_id" in record.state,
                },
            )
            if outcome.scalar_one_or_none() is None:
                from .memory_context import invalidated

                raise invalidated()

    @asynccontextmanager
    async def lock(self, thread_id):
        async with self.pool.connection() as connection:
            try:
                await connection.execute(
                    "SELECT pg_advisory_lock(hashtextextended(%s, 0))", (thread_id,)
                )
                yield
            except asyncio.CancelledError:
                await connection.close()
                raise
            finally:
                if not connection.closed:
                    await connection.execute(
                        "SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (thread_id,)
                    )


class HarnessRuntime:
    def __init__(self, settings, deps):
        self.settings, self.deps = settings, deps
        self._pool = None
        self._slots = asyncio.Semaphore(settings.harness_max_concurrency)
        self._child_slots = asyncio.Semaphore(settings.agent_collaboration_max_parallel)
        self._store = None
        self._active = {}

    async def start(self):
        validate_installation()
        self._pool = AsyncConnectionPool(
            self.settings.database_url.replace("postgresql+asyncpg://", "postgresql://"),
            open=False,
            min_size=1,
            # Parents hold advisory-lock connections while awaiting children.
            # Reserve separate capacity so children never wait for parent slots.
            max_size=self.settings.harness_max_concurrency + self.settings.agent_collaboration_max_parallel,
            kwargs={"autocommit": True},
        )
        await self._pool.open()
        self._store = PostgresTaskStore(self._pool, self._child_slots)

    async def stop(self):
        active = {task for tasks in self._active.values() for task in tasks}
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        if self._pool:
            await self._pool.close()

    async def load_task(self, thread_id, *, check_running=False):
        return await self._store.load(thread_id, check_running=check_running)

    async def task_for(self, kind, thread_id, payload):
        parent, name = "", ""
        if kind in {"quiz", "tutor"} and (payload or {}).get("plan_id"):
            _kind, uid, local = self.parse_thread_id(thread_id)
            candidate = self.thread_id("plan", uid, str(payload["plan_id"]))
            original = await self.load_task(candidate)
            if original.state.get("plan_confirmed") and original.status == "completed":
                parent, name = candidate, f"{kind}-{local.replace('-', '')[:12]}"
        return AgentTask(kind, self.deps, self._store, parent_thread_id=parent, agent_name=name)

    async def learning_children(self, thread_id):
        _, uid, _ = self.parse_thread_id(thread_id)
        async with tenant_session(uid) as session:
            rows = (await session.execute(text(
                "SELECT thread_id,kind,agent_name,status,native_session_id FROM harness_sessions "
                "WHERE parent_thread_id=:parent AND user_id=:uid AND kind IN ('quiz','tutor') ORDER BY updated_at"
            ), {"parent": thread_id, "uid": uid})).mappings().all()
        return [{"id": r["thread_id"], "name": r["agent_name"], "role": r["kind"], "status": r["status"],
                 "native_session_id": r["native_session_id"], "summary": "计划关联的练习" if r["kind"] == "quiz" else "计划关联的分级辅导"} for r in rows]

    async def run_task(self, kind, thread_id, payload=None, *, resume=None):
        async with self._activity(thread_id), self._slots:
            task = await self.task_for(kind, thread_id, payload)
            return await task.run(
                thread_id, payload, resume=resume
            )

    async def stream_task(self, kind, thread_id, payload=None, *, resume=None, retry=False):
        async with self._activity(thread_id), self._slots:
            task = await self.task_for(kind, thread_id, payload)
            async for event in task.stream(thread_id, payload, resume=resume, retry=retry):
                yield event

    @asynccontextmanager
    async def _activity(self, thread_id):
        current = asyncio.current_task()
        self._active.setdefault(thread_id, set()).add(current)
        try:
            yield
        finally:
            tasks = self._active.get(thread_id)
            if tasks is not None:
                tasks.discard(current)
                if not tasks:
                    self._active.pop(thread_id, None)

    async def cancel_task(self, thread_id):
        active = set(self._active.get(thread_id) or ()) - {asyncio.current_task()}
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        async with self._store.lock(thread_id):
            record = await self._store.load(thread_id)
            if record.status not in {"completed", "cancelled"}:
                record.status, record.pending = "cancelled", None
                await self._store.save(thread_id, record)
            return record

    async def stream_chat(self, req, *, thread_id, gateway=None, kb_ids=(), context_state=None, current_context=()):
        async with self._slots, self._store.lock(thread_id):
            record = await self._store.load(thread_id)
            if record.state.get("user_id", req.user_id) != req.user_id:
                raise ValueError("harness owner mismatch")
            record.state.update(user_id=req.user_id, tenant_id=req.tenant_id,
                                kb_ids=list(kb_ids), _context_thread_id=thread_id)
            memory_changed = await refresh_memory_context(self.deps, record, context=self._store)
            if context_state is not None:
                context_state.update({key: record.state[key] for key in
                                      ("_context_thread_id", "_context_generation", "user_id", "tenant_id")
                                      if key in record.state})
            if (
                record.status == "completed"
                and not memory_changed
                and record.state.get("request_id") == req.request_id
                and record.state.get("result")
            ):
                yield StreamDelta(record.state["answer"])
                yield ChatResult(**record.state["result"])
                return
            record.state.update(
                user_id=req.user_id, request_id=req.request_id, _active_request=req.request_id
            )
            record.status = "running"
            from eduagents_core.education.toolkit import EducationTools

            memory_tools = EducationTools(self.deps, record, lambda _event: None)
            memory_tools.add_memory_search(default_query=message_text(req.messages[-1].content))
            record.native_session_id = (
                record.native_session_id
                or uuid.uuid5(uuid.NAMESPACE_URL, f"eduagents:{thread_id}").hex
            )

            async def checkpoint(archive):
                record.native_archive = archive
                await self._store.save(thread_id, record)

            async with HarnessGateway(
                gateway or self.deps.gateway,
                timeout=self.settings.harness_timeout_seconds,
                max_calls=self.settings.harness_max_model_calls,
            ) as runtime:
                check = getattr(self.deps.memory, "check_context", None) or self._store.check_context
                if check is not None:
                    runtime.context_guard = lambda: check(record.state)
                runtime.configure_chat(
                    req,
                    session_id=record.native_session_id,
                    archive=record.native_archive,
                    checkpoint=checkpoint,
                    context_window=self.settings.harness_context_window_tokens,
                    schemas=memory_tools.schemas,
                    handlers=memory_tools.handlers,
                    extra_policy=f"\n{MEMORY_TOOL_POLICY}" if self.deps.memory else "",
                    drop_prior_history=bool(record.state.get("_memory_context_rebuild")),
                    current_context=current_context,
                )
                try:
                    async for item in runtime.stream_chat(req):
                        if isinstance(item, ChatResult):
                            from dataclasses import asdict

                            record.status = "completed"
                            record.state.update(answer=item.text, result=asdict(item))
                        yield item
                finally:
                    await runtime.close()
                    record.native_archive = runtime.native_archive or record.native_archive
                    if record.status == "running":
                        record.status = "failed"
                    await self._store.save(thread_id, record)

    @staticmethod
    def thread_id(kind, user_id, local_id):
        if kind not in _KINDS:
            raise ValueError("unknown task kind")
        return f"{kind}:{user_id}:{local_id}"

    @staticmethod
    def parse_thread_id(thread_id):
        parts = thread_id.split(":", 2)
        if len(parts) != 3 or parts[0] not in _KINDS or not parts[1] or not parts[2]:
            raise ValueError("bad thread_id")
        return tuple(parts)
