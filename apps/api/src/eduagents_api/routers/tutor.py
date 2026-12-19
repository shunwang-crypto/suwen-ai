from __future__ import annotations

import uuid

from arq.jobs import Job, JobResult
from eduagents_core.logging import get_logger
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from .. import timectl
from ..budget import CN_TZ
from ..db import tenant_session
from ..deps import AuthContext, api_rate_limited, status_poll_rate_limited
from ..models import ErrorItem, Question
from ..plan_adjust import (
    active_plan,
    iter_tasks,
    plan_schedule_snapshot,
    task_identity,
    task_status,
)
from ..tutor_jobs import TutorJobInput
from ..tutor_receipts import accept_turn, read_turn
from ..tutor_service import TutorTurn, TutorTurnError, run_tutor_turn

log = get_logger("tutor")
router = APIRouter(prefix="/api/tutor", tags=["tutor"])


@router.get("/entrypoints")
async def tutor_entrypoints(request: Request, ctx: AuthContext = Depends(api_rate_limited)):
    """Return safe IDs for context-aware Tutor entry cards."""
    now_dt = await timectl.now(request.app.state.redis)
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        plan = await active_plan(session, uuid.UUID(str(ctx.tenant_id)), uuid.UUID(str(ctx.user_id)))
        today_task = None
        if plan is not None:
            snapshot = plan_schedule_snapshot(
                plan.created_at.astimezone(CN_TZ).date(),
                plan.structure_json,
                now_dt.astimezone(CN_TZ).date(),
            )
            due_keys = set(snapshot["today_tasks"]) | set(snapshot["overdue_tasks"])
            for _stage_idx, _day_idx, _task_idx, _stage, _day, task in iter_tasks(
                plan.structure_json
            ):
                current_task_id = task_identity(task)
                if current_task_id in due_keys and task_status(task) == "pending":
                    today_task = {
                        "status": "ready",
                        "plan_id": str(plan.id),
                        "task_id": current_task_id,
                    }
                    break
        if today_task is None:
            today_task = {
                "status": "empty",
                "reason": "NO_PENDING_TODAY_TASK",
            }
        error_ids = [
            str(error_id)
            for error_id in (
                await session.scalars(
                    select(ErrorItem.id)
                    .join(Question, Question.id == ErrorItem.question_id)
                    .where(
                        ErrorItem.user_id == ctx.user_id,
                        ErrorItem.verification_status == "verified",
                        ErrorItem.state.in_(("new", "reviewing")),
                    )
                    .order_by(ErrorItem.created_at.desc(), ErrorItem.id.desc())
                    .limit(20)
                )
            ).all()
        ]
    errors = (
        {"status": "ready", "error_ids": error_ids}
        if error_ids
        else {"status": "empty", "reason": "NO_AVAILABLE_ERRORS", "error_ids": []}
    )
    return {"today_task": today_task, "errors": errors}


@router.get("/{thread_local_id}")
async def get_tutor_session(
    thread_local_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(status_poll_rate_limited),
):
    """从 Harness checkpoint 恢复当前用户的一次辅导现场。"""
    runtime = getattr(request.app.state, "harness", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="GRAPHS_UNAVAILABLE")
    thread_id = runtime.thread_id("tutor", str(ctx.user_id), str(thread_local_id))
    record = await runtime.load_task(thread_id, check_running=True)
    values = dict(record.state)
    if not values:
        raise HTTPException(status_code=404, detail="NOT_FOUND")

    reply_levels = iter(
        int(event.get("hint_level") or 0)
        for event in values.get("trace") or []
        if event.get("node") == "respond" and event.get("event") == "replied"
    )
    messages = []
    # Display history is deliberately excluded from TutorTools.input(), review
    # prompts and the native session rebuilt after a memory revocation.
    for message in [*(values.get("display_messages") or []), *(values.get("messages") or [])]:
        role = message.get("role")
        content = message.get("content")
        if role not in {"user", "assistant"} or not isinstance(content, str):
            continue
        item = {"role": role, "content": content}
        if role == "assistant":
            item["hint_level"] = (int(message["hint_level"]) if "hint_level" in message else
                                  next(reply_levels, int(values.get("hint_level") or 0)))
        messages.append(item)
    return {
        "thread_local_id": str(thread_local_id),
        "problem": values.get("problem", ""),
        "messages": messages,
        "hint_level": int(values.get("hint_level") or 0),
        "stuck_type": values.get("stuck_type", ""),
        "session_summary": values.get("session_summary") or values.get("display_summary", ""),
        "pending": record.status == "running" or record.pending is not None,
        "interrupted": values.get("failure_code") == "HARNESS_INTERRUPTED",
    }


@router.post("")
async def tutor_turn(
    body: TutorTurn, request: Request, ctx: AuthContext = Depends(api_rate_limited)
):
    """苏格拉底辅导单轮 (F4): 同 thread 多轮推进三层提示状态机。"""
    try:
        return await run_tutor_turn(
            body, ctx, getattr(request.app.state, "harness", None), request.app.state.redis,
            getattr(request.state, "request_id", ""),
        )
    except TutorTurnError as error:
        raise HTTPException(status_code=error.status_code, detail=error.code) from error


@router.post("/turns/{turn_id}", status_code=202)
async def enqueue_tutor_turn(
    turn_id: uuid.UUID, body: TutorTurn, request: Request, ctx: AuthContext = Depends(api_rate_limited),
):
    """Accept a turn once and return without waiting for generation."""
    if body.thread_local_id is None:
        raise HTTPException(status_code=422, detail="TUTOR_THREAD_REQUIRED")
    queue = request.app.state.arq
    payload = body.model_dump(mode="json")
    identity = {
        "user_id": str(ctx.user_id), "tenant_id": str(ctx.tenant_id), "role": ctx.role,
    }
    try:
        receipt_status = await accept_turn(ctx, turn_id, payload)
    except TutorTurnError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from None
    if receipt_status != "pending":
        return {"turn_id": str(turn_id)}
    job_id = f"tutor-turn:{ctx.user_id}:{turn_id}"
    try:
        job = await queue.enqueue_job("run_tutor_turn_job", TutorJobInput(payload, identity), turn_id.hex, _job_id=job_id)
        existing = await _read_tutor_job(queue, job_id) if job is None else None
    except Exception as exc:
        log.exception("tutor_job_enqueue_failed")
        raise HTTPException(status_code=503, detail="BACKGROUND_JOB_UNAVAILABLE") from exc
    if job is None and (existing is None or not existing.args or existing.args[0].body != payload):
        raise HTTPException(status_code=409, detail="TUTOR_TURN_CONFLICT")
    return {"turn_id": str(turn_id)}


@router.get("/turns/{turn_id}")
async def get_tutor_turn_status(
    turn_id: uuid.UUID, request: Request, ctx: AuthContext = Depends(status_poll_rate_limited),
):
    receipt = await read_turn(ctx, turn_id)
    if receipt is not None:
        return receipt
    job = await _read_tutor_job(request.app.state.arq, f"tutor-turn:{ctx.user_id}:{turn_id}")
    if job is None:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    if not isinstance(job, JobResult):
        return {"status": "pending"}
    if not job.success:
        return {"status": "failed", "code": "GENERATION_FAILED", "message": "辅导任务执行失败，请重试"}
    return job.result


async def _read_tutor_job(queue, job_id: str):
    job = Job(job_id, queue)
    # The worker can move the job to its result key during the two reads in info().
    return await job.info() or await job.result_info()
