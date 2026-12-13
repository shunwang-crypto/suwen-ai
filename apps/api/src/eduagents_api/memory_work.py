"""Durable extraction targets; Redis/ARQ delivery is a recoverable hint."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy import select

from .db import tenant_session
from .learner_memory import lock_memory
from .models import ChatMessage, ChatSession, LearnerMemoryCursor, UserPreference


def cursor_job_id(cursor):
    progress = f"{cursor.processed_id}:{cursor.processed_offset}:{cursor.target_id}:{cursor.attempts}"
    return f"reflect:{cursor.session_id}:{sha256(progress.encode()).hexdigest()[:24]}"


async def request_reflection(tenant_id, user_id, session_id, pool=None, *, extend=True):
    """Commit a fixed owned-message target before attempting enqueue."""
    tid, uid, sid = (uuid.UUID(str(value)) for value in (tenant_id, user_id, session_id))
    async with tenant_session(tid) as session:
        await lock_memory(session, uid)
        owner = await session.get(ChatSession, sid)
        pref = await session.get(UserPreference, uid)
        if owner is None or owner.user_id != uid or pref and not pref.personalization_enabled:
            return False
        cursor = await session.get(LearnerMemoryCursor, sid)
        if cursor is None or extend:
            target = await session.scalar(select(ChatMessage).where(
                ChatMessage.session_id == sid, ChatMessage.tenant_id == tid,
                ChatMessage.role == "user").order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc()).limit(1))
            if target is None:
                return False
            if cursor is None:
                cursor = LearnerMemoryCursor(tenant_id=tid, user_id=uid, session_id=sid,
                                             target_id=target.id, target_at=target.created_at)
                session.add(cursor)
            elif (target.created_at, target.id) > (cursor.target_at, cursor.target_id):
                cursor.target_at, cursor.target_id = target.created_at, target.id
                if cursor.status != "running" or not cursor.lease_until or cursor.lease_until <= datetime.now(UTC):
                    cursor.status, cursor.attempts, cursor.error = "pending", 0, None
        await session.flush()
        if cursor.status == "done" or cursor.attempts >= 3:
            return False
        job_id = cursor_job_id(cursor)
    if pool is not None:
        await pool.enqueue_job("reflect_session", str(tid), str(uid), str(sid), _job_id=job_id)
    return True
