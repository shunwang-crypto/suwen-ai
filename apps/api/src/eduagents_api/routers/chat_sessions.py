from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import String, and_, cast, delete, or_, select, text
from sqlalchemy.exc import IntegrityError

from ..db import tenant_session
from ..deps import AuthContext, api_rate_limited, status_poll_rate_limited
from ..models import ChatAttachment, ChatMessage, ChatSession, HarnessSession, KnowledgeBase, Plan
from ..schemas import MessageOut, SessionCourseOut, SessionCourseUpdate, SessionOut, SessionRename
from .chat_support import _active_runs, _session_runs

router = APIRouter(prefix="/api/chat", tags=["chat"])


def course_ids_from_metadata(metadata: dict) -> set[uuid.UUID]:
    """Use host-recorded course scope, never infer a course from a title."""
    raw = metadata.get("kb_ids")
    values = list(raw) if isinstance(raw, list) else []
    if metadata.get("kb_id"):
        values.append(metadata["kb_id"])
    result = set()
    for value in values:
        if not isinstance(value, str):
            continue
        try:
            result.add(uuid.UUID(value))
        except ValueError:
            continue
    return result


async def session_courses(session, ctx: AuthContext, rows: list[ChatSession]):
    ids = {row.id: set() for row in rows}
    current = {row.id: set() for row in rows}
    if not ids:
        return {}
    # Read only the small scope fields, not the conversation body or archive.
    messages = (await session.execute(select(
        ChatMessage.session_id, ChatMessage.meta_json["kb_ids"], ChatMessage.meta_json["kb_id"]
    ).where(ChatMessage.session_id.in_(ids), ChatMessage.role == "user")
      .order_by(ChatMessage.created_at, ChatMessage.id))).all()
    for sid, kbs, kb in messages:
        current[sid] = course_ids_from_metadata({"kb_ids": kbs, "kb_id": kb})
        ids[sid].update(current[sid])
    tutor_threads = {f"tutor:{ctx.user_id}:{row.id}": row.id for row in rows if row.kind == "tutor"}
    if tutor_threads:
        tasks = (await session.execute(select(
            HarnessSession.thread_id, HarnessSession.state["kb_ids"],
            HarnessSession.state["kb_id"], HarnessSession.state["plan_id"]
        ).where(HarnessSession.user_id == ctx.user_id,
                HarnessSession.thread_id.in_(tutor_threads)))).all()
        plan_scopes = {}
        for thread, kbs, kb, plan_id in tasks:
            sid = tutor_threads[thread]
            ids[sid].update(course_ids_from_metadata({"kb_ids": kbs, "kb_id": kb}))
            current[sid] = set(ids[sid])
            try:
                pid = uuid.UUID(plan_id) if isinstance(plan_id, str) else None
            except ValueError:
                pid = None
            if pid:
                plan_scopes.setdefault(pid, set()).add(sid)
        if plan_scopes:
            plans = (await session.execute(select(Plan.id, Plan.kb_id).where(
                Plan.user_id == ctx.user_id, Plan.id.in_(plan_scopes)))).all()
            for pid, kb in plans:
                if kb:
                    for sid in plan_scopes[pid]:
                        ids[sid].add(kb)
                        current[sid].add(kb)
    for row in rows:
        if row.course_assigned:
            ids[row.id] = {row.course_id} if row.course_id else set()
    # Retrieval defaults still describe the actual last source selection, not
    # the folder chosen for organization. Both mappings use current grants.
    all_ids = set().union(*ids.values(), *current.values())
    visible = list(await session.scalars(select(KnowledgeBase).where(KnowledgeBase.id.in_(all_ids)))) if all_ids else []
    # Current RLS/organization membership controls both IDs and names.
    visible.sort(key=lambda kb: (kb.name, str(kb.id)))
    assignments = {row.id: row.course_assigned for row in rows}
    return {sid: {"courses": [SessionCourseOut(id=kb.id, name=kb.name) for kb in visible if kb.id in courses],
                  "current_kb_ids": [kb.id for kb in visible if kb.id in current[sid]],
                  "course_assigned": assignments[sid]}
            for sid, courses in ids.items()}


@router.get("/sessions/{session_id}/run")
async def session_run_status(
    session_id: uuid.UUID, ctx: AuthContext = Depends(status_poll_rate_limited)
):
    """查询会话是否仍有后台生成，用于离开页面后恢复等待状态。"""
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        owner = await session.get(ChatSession, session_id)
        if owner is None or owner.user_id != ctx.user_id:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
    run_id = _session_runs.get(session_id)
    run = _active_runs.get(run_id or "")
    if run is None or run.task.done():
        return {"status": "idle", "run_id": None}
    return {"status": "running", "run_id": run_id}


@router.post("/runs/{run_id}/stop", status_code=202)
async def stop_chat_run(run_id: str, ctx: AuthContext = Depends(api_rate_limited)):
    """只有显式点击“停止”才取消后台生成；页面/会话切换不会调用本接口。"""
    run = _active_runs.get(run_id)
    if run is None or run.task.done() or run.user_id != ctx.user_id:
        raise HTTPException(status_code=404, detail="CHAT_RUN_NOT_FOUND")
    run.task.cancel()
    return {"status": "stopping"}


@router.get("/sessions", response_model=list[SessionOut])
async def list_sessions(
    ctx: AuthContext = Depends(api_rate_limited),
    course_id: uuid.UUID | None = None,
    limit: int = Query(100, ge=1, le=200),
    before: datetime | None = None,
    before_id: uuid.UUID | None = None,
):
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        query = select(ChatSession).where(ChatSession.user_id == ctx.user_id)
        if (before is None) != (before_id is None):
            raise HTTPException(status_code=422, detail="SESSION_CURSOR_INVALID")
        if before is not None:
            query = query.where(or_(ChatSession.updated_at < before,
                                   and_(ChatSession.updated_at == before, ChatSession.id < before_id)))
        if course_id is not None:
            if await session.get(KnowledgeBase, course_id) is None:
                raise HTTPException(status_code=404, detail="KB_NOT_FOUND")
            key = str(course_id)
            messages = select(ChatMessage.id).where(
                ChatMessage.session_id == ChatSession.id, ChatMessage.role == "user",
                or_(ChatMessage.meta_json["kb_ids"].contains([key]), ChatMessage.meta_json["kb_id"].astext == key),
            ).exists()
            plans = select(Plan.id).where(
                Plan.user_id == ctx.user_id, Plan.kb_id == course_id,
                cast(Plan.id, String) == HarnessSession.state["plan_id"].astext,
            ).exists()
            tutor = select(HarnessSession.thread_id).where(
                HarnessSession.user_id == ctx.user_id,
                HarnessSession.thread_id == f"tutor:{ctx.user_id}:" + cast(ChatSession.id, String),
                or_(HarnessSession.state["kb_ids"].contains([key]), HarnessSession.state["kb_id"].astext == key, plans),
            ).exists()
            query = query.where(or_(
                and_(ChatSession.course_assigned.is_(True), ChatSession.course_id == course_id),
                and_(ChatSession.course_assigned.is_(False), or_(messages, tutor)),
            ))
        rows = (
            await session.scalars(
                query.order_by(ChatSession.updated_at.desc(), ChatSession.id.desc()).limit(limit)
            )
        ).all()
        courses = await session_courses(session, ctx, rows)
        return [
            SessionOut(
                id=r.id,
                title=r.title,
                created_at=r.created_at,
                updated_at=r.updated_at,
                kind=r.kind,
                **courses.get(r.id, {}),
            )
            for r in rows
        ]


@router.get("/sessions/{session_id}", response_model=SessionOut)
async def get_session(session_id: uuid.UUID, ctx: AuthContext = Depends(api_rate_limited)):
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        row = await session.get(ChatSession, session_id)
        if row is None or row.user_id != ctx.user_id:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        courses = await session_courses(session, ctx, [row])
        return SessionOut(id=row.id, title=row.title, created_at=row.created_at,
                          updated_at=row.updated_at, kind=row.kind, **courses.get(row.id, {}))


@router.get("/sessions/{session_id}/messages", response_model=list[MessageOut])
async def session_messages(session_id: uuid.UUID, ctx: AuthContext = Depends(api_rate_limited)):
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        owner = await session.get(ChatSession, session_id)
        if owner is None or owner.user_id != ctx.user_id:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        rows = (
            await session.scalars(
                select(ChatMessage)
                .where(ChatMessage.session_id == session_id)
                .order_by(ChatMessage.created_at.asc())
            )
        ).all()
        return [
            MessageOut(
                id=r.id,
                role=r.role,
                content=r.content,
                created_at=r.created_at,
                meta=r.meta_json or {},
            )
            for r in rows
        ]


@router.patch("/sessions/{session_id}", response_model=SessionOut)
async def rename_session(
    session_id: uuid.UUID,
    body: SessionRename,
    ctx: AuthContext = Depends(api_rate_limited),
):
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        row = await session.get(ChatSession, session_id)
        if row is None or row.user_id != ctx.user_id:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        row.title = body.title
        await session.flush()
        # PostgreSQL computes updated_at; explicitly load it inside the async
        # transaction instead of triggering lazy I/O while building the response.
        await session.refresh(row, attribute_names=["updated_at"])
        courses = await session_courses(session, ctx, [row])
        return SessionOut(id=row.id, title=row.title, created_at=row.created_at,
                          updated_at=row.updated_at, kind=row.kind, **courses.get(row.id, {}))


@router.patch("/sessions/{session_id}/course", response_model=SessionOut)
async def move_session(
    session_id: uuid.UUID,
    body: SessionCourseUpdate,
    ctx: AuthContext = Depends(api_rate_limited),
):
    """Organize an owned conversation without altering its evidence or runtime."""
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        row = await session.get(ChatSession, session_id)
        if row is None or row.user_id != ctx.user_id:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        # A row-locking SELECT also applies UPDATE RLS and would reject org
        # readers. Normal SELECT checks their grant; the FK protects the move
        # if course deletion races this short transaction.
        if body.kb_id is not None and await session.get(KnowledgeBase, body.kb_id) is None:
            raise HTTPException(status_code=404, detail="KB_NOT_FOUND")
        row.course_id, row.course_assigned = body.kb_id, True
        try:
            await session.flush()
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23503":
                raise
            raise HTTPException(status_code=409, detail="COURSE_UNAVAILABLE") from exc
        await session.refresh(row, attribute_names=["updated_at"])
        courses = await session_courses(session, ctx, [row])
        return SessionOut(id=row.id, title=row.title, created_at=row.created_at,
                          updated_at=row.updated_at, kind=row.kind, **courses.get(row.id, {}))


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(
    session_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(api_rate_limited),
):
    async with tenant_session(ctx.tenant_id) as session:
        row = await session.get(ChatSession, session_id)
        if row is None or row.user_id != ctx.user_id:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        attachment_ids = (
            await session.scalars(
                select(ChatAttachment.id).where(ChatAttachment.session_id == session_id)
            )
        ).all()
        await session.execute(delete(ChatSession).where(ChatSession.id == session_id))
        # P0-4 (checkpoint 绑定): qa thread_id = "qa:{uid}:{sid}:{turn}", 删会话
        # Native sessions and classified historical rows share the same owner
        # scope. Old SQL privacy cleanup never executes an old agent runtime.
        await session.execute(text("DELETE FROM harness_sessions WHERE thread_id LIKE :pat OR thread_id=:native OR thread_id=:qa OR thread_id=:tutor"),
                              {"pat": f"qa:{ctx.user_id}:{session_id}:%", "native": f"chat:{ctx.user_id}:{session_id}",
                               "qa": f"qa:{ctx.user_id}:{session_id}", "tutor": f"tutor:{ctx.user_id}:{session_id}"})
        await session.execute(text("DELETE FROM tutor_turn_receipts WHERE user_id=:uid AND thread_local_id=:sid"), {"uid": ctx.user_id, "sid": session_id})
        from ..legacy_cleanup import cleanup_legacy_checkpoints
        await cleanup_legacy_checkpoints(session, ctx.user_id, session_id=session_id)
    for attachment_id in attachment_ids:
        await request.app.state.storage.delete_prefix(
            f"{ctx.tenant_id}/chat-attachments/{attachment_id}"
        )
