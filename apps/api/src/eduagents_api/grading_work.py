"""Short grading claims, durable provider results and authoritative publication."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import HTTPException
from sqlalchemy import select, text

from .auth_lifecycle import lock_auth_user
from .db import tenant_session
from .models import AssessmentSubmission, OrgMember, User

# A claim is recovery metadata, not a model token/response limit. Slow or lost
# owners can be replaced after this lease; every write still checks its token.
GRADING_LEASE = timedelta(minutes=15)
QUESTION_FIELDS = ("type", "stem", "answer", "options_json", "explanation", "kc_ids", "difficulty")


def question_snapshot(question):
    return {"id": str(question.id), **{key: getattr(question, key) for key in QUESTION_FIELDS}}


async def grading_identity(session, ctx):
    """Auth→User→membership order; callers never retain these locks for IO."""
    await lock_auth_user(session, ctx.user_id)
    user = await session.get(User, ctx.user_id)
    if user is None or user.status != "active":
        raise HTTPException(status_code=403, detail="ACCOUNT_DISABLED")
    memberships = (await session.scalars(select(OrgMember).where(OrgMember.user_id == ctx.user_id)
                   .order_by(OrgMember.org_id).with_for_update(read=True))).all()
    ctx = replace(ctx, role=user.role, org_ids=tuple(str(row.org_id) for row in memberships),
                  admin_org_ids=tuple(str(row.org_id) for row in memberships if row.role == "admin"))
    await session.execute(text("SELECT set_config('app.org_ids', :ids, true)"), {"ids": ",".join(ctx.org_ids)})
    return ctx


def claim_active(row):
    return bool(row.grading_claim_token and row.grading_claimed_at and
                row.grading_claimed_at + GRADING_LEASE > datetime.now(UTC))


@dataclass(frozen=True)
class GradingWork:
    submission_id: UUID
    revision: int
    token: UUID
    context: dict


def claim_work(row, context=None):
    if context is not None:
        row.grading_context = context
    row.grading_claim_token = uuid4()
    row.grading_claimed_at = datetime.now(UTC)
    row.result_json = {**row.result_json, "grading_in_progress": True, "retry_available": False}
    return GradingWork(row.id, row.grading_attempts, row.grading_claim_token, row.grading_context)


async def locked_work(session, ctx, work):
    row = await session.scalar(select(AssessmentSubmission).where(
        AssessmentSubmission.id == work.submission_id, AssessmentSubmission.user_id == ctx.user_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    if row.grading_claim_token != work.token or row.grading_attempts != work.revision:
        return row, False
    return row, True


async def cache_grades(ctx, work, grades):
    """Provider output survives an evidence-transaction failure; no mastery here."""
    async with tenant_session(ctx.tenant_id) as session:
        ctx = await grading_identity(session, ctx)
        row, owned = await locked_work(session, ctx, work)
        if not owned:
            return False
        reusable = grades["correct"] is not None if "correct" in grades else all(value is not None for value in grades.values())
        row.grading_context = {**row.grading_context, "grades": grades, "ready": True, "reusable": reusable}
        return True


async def release_work(ctx, work):
    async with tenant_session(ctx.tenant_id) as session:
        row, owned = await locked_work(session, ctx, work)
        if owned:
            row.grading_claim_token = row.grading_claimed_at = None
            row.result_json = {**row.result_json, "grading_in_progress": False,
                               "retry_available": row.grading_attempts < 3}


def finish_work(row):
    row.grading_claim_token = row.grading_claimed_at = None
    row.result_json = {**row.result_json, "grading_in_progress": False}


def snapshot_question(value):
    return SimpleNamespace(**value)


async def wait_result(ctx, result):
    """Duplicate callers await publication outside PG, within the request budget."""
    import asyncio

    from eduagents_core.config import get_settings

    if not result.get("grading_in_progress"):
        return result
    deadline = asyncio.get_running_loop().time() + get_settings().gateway_request_timeout_seconds
    delay = 0.05
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(delay)
        delay = min(1.0, delay * 2)
        async with tenant_session(ctx.tenant_id) as session:
            row = await session.scalar(select(AssessmentSubmission).where(
                AssessmentSubmission.id == UUID(result["submission_id"]),
                AssessmentSubmission.user_id == ctx.user_id,
            ))
            if row is None:
                raise HTTPException(status_code=404, detail="NOT_FOUND")
            result = dict(row.result_json)
            if not claim_active(row):
                return {**result, "grading_in_progress": False,
                        "retry_available": result.get("grading_status") == "pending" and row.grading_attempts < 3
                        and not row.grading_context.get("invalid")}
            if not result.get("grading_in_progress"):
                return result
    return result


def public_result(row):
    active = claim_active(row) and not (row.grading_context.get("ready") and row.grading_context.get("reusable"))
    return {**row.result_json, "grading_in_progress": active,
            "retry_available": row.result_json.get("grading_status") == "pending"
            and row.grading_attempts < 3 and not active and not row.grading_context.get("invalid")}



def grading_request_id(work, phase, item_id=""):
    # UsageLog.request_id is VARCHAR(64); preserve stable correlation without
    # concatenating two UUIDs into an oversized billing identifier.
    return uuid5(NAMESPACE_URL, f"suwen-grading:{work.submission_id}:{work.revision}:{phase}:{item_id}").hex
