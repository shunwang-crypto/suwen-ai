"""Short PG transactions protect delivery identities and terminal responses."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.dialects.postgresql import insert

from .auth_lifecycle import lock_auth_user
from .db import tenant_session
from .models import TutorTurnReceipt, User
from .tutor_service import TutorTurnError


def turn_fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


async def accept_turn(ctx, turn_id, payload):
    async with tenant_session(ctx.tenant_id) as session:
        await lock_auth_user(session, ctx.user_id)
        user = await session.get(User, ctx.user_id)
        if user is None or user.status != "active":
            raise TutorTurnError("ACCOUNT_DISABLED", 401)
        await session.execute(insert(TutorTurnReceipt).values(user_id=ctx.user_id, turn_id=turn_id,
            tenant_id=ctx.tenant_id, thread_local_id=uuid.UUID(payload["thread_local_id"]),
            fingerprint=turn_fingerprint(payload), status="pending").on_conflict_do_nothing())
        row = await session.get(TutorTurnReceipt, (ctx.user_id, turn_id))
        if row is None or row.tenant_id != ctx.tenant_id or row.fingerprint != turn_fingerprint(payload):
            raise TutorTurnError("TUTOR_TURN_CONFLICT", 409)
        return row.status


async def read_turn(ctx, turn_id):
    async with tenant_session(ctx.tenant_id) as session:
        row = await session.get(TutorTurnReceipt, (ctx.user_id, turn_id))
        if row is None or row.tenant_id != ctx.tenant_id:
            return None
        if row.result is not None:
            return dict(row.result)
        if row.status == "running" and row.started_at < datetime.now(UTC) - timedelta(minutes=15):
            # Never blindly repeat a generation whose provider/business outcome
            # is unknown. A new user turn is an explicit new request.
            return {"status": "failed", "code": "TUTOR_TURN_INTERRUPTED", "http_status": 409}
        return {"status": "pending"}


async def claim_turn(ctx, turn_id, payload):
    await accept_turn(ctx, turn_id, payload)
    async with tenant_session(ctx.tenant_id) as session:
        await lock_auth_user(session, ctx.user_id)
        row = await session.get(TutorTurnReceipt, (ctx.user_id, turn_id), with_for_update=True)
        if row.result is not None:
            return None, dict(row.result)
        if row.status == "running":
            return None, {"status": "pending"}
        row.status, row.claim_token, row.started_at = "running", uuid.uuid4(), datetime.now(UTC)
        return row.claim_token, None


async def finish_turn(ctx, turn_id, token, result):
    async with tenant_session(ctx.tenant_id) as session:
        await lock_auth_user(session, ctx.user_id)
        user = await session.get(User, ctx.user_id)
        row = await session.get(TutorTurnReceipt, (ctx.user_id, turn_id), with_for_update=True)
        if user is None or user.status != "active" or row is None or row.claim_token != token:
            raise TutorTurnError("TUTOR_TURN_STALE", 409)
        row.result, row.status = dict(result), result["status"]
