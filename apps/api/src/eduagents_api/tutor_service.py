from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from eduagents_core.gateway import BudgetExceeded, GatewayError
from eduagents_core.logging import get_logger
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select

from .db import tenant_session
from .models import ChatSession, TutorProblemDraft
from .plan_adjust import (
    PlanTaskAttributionError,
    complete_plan_task,
    validate_plan_task_attribution,
)
from .profile_summary import ProfileContext, build_profile_context, problem_mastery_band
from .services import apply_tutor_summary

if TYPE_CHECKING:
    from .deps import AuthContext
    from .harness_runtime import HarnessRuntime

log = get_logger("tutor")


class TutorTurnError(Exception):
    def __init__(self, code: str, status_code: int):
        super().__init__(code)
        self.code = code
        self.status_code = status_code


class TutorTurn(BaseModel):
    problem: str = Field(default="", max_length=4000)
    message: str = Field(min_length=1, max_length=4000)
    check_solution: bool = False
    thread_local_id: uuid.UUID | None = None
    tutor_draft_id: uuid.UUID | None = None
    plan_id: uuid.UUID | None = None
    task_id: str | None = Field(default=None, max_length=96)

    @field_validator("task_id")
    @classmethod
    def _normalize_task_id(cls, value: str | None) -> str | None:
        return value.strip() if value else None

    @model_validator(mode="after")
    def _plan_attribution_pair(self) -> TutorTurn:
        if (self.plan_id is None) != (self.task_id is None):
            raise ValueError("plan_id 与 task_id 必须同时提供")
        return self


_TUTOR_GATEWAY_ERRORS = {
    "HARNESS_TIMEOUT": 504,
    "HARNESS_STEP_LIMIT": 502,
    "HARNESS_PHASE_LIMIT": 409,
    "HARNESS_TOOL_DENIED": 502,
    "HARNESS_PROTOCOL_ERROR": 502,
    "HARNESS_RESULT_REQUIRED": 502,
    "HARNESS_NOT_PAUSED": 409,
    "HARNESS_CONFIRMATION_REQUIRED": 409,
    "MODEL_ROUTE_UNAVAILABLE": 503,
    "MODEL_REQUEST_INVALID": 422,
    "MODEL_BALANCE_INSUFFICIENT": 502,
    "MODEL_STREAM_INTERRUPTED": 502,
}


async def run_tutor_turn(
    body: TutorTurn, ctx: AuthContext, runtime: HarnessRuntime | None, redis, request_id: str,
) -> dict:
    if runtime is None:
        raise TutorTurnError("GRAPHS_UNAVAILABLE", 503)
    local_id = str(body.thread_local_id or uuid.uuid4())
    problem = body.problem
    draft_id = ""
    attachment_id = ""
    problem_page_no = None
    if body.tutor_draft_id is not None:
        async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
            draft = await session.scalar(
                select(TutorProblemDraft).where(
                    TutorProblemDraft.id == body.tutor_draft_id,
                    TutorProblemDraft.user_id == ctx.user_id,
                    TutorProblemDraft.tenant_id == ctx.tenant_id,
                )
            )
            if draft is None:
                raise TutorTurnError("TUTOR_DRAFT_NOT_FOUND", 404)
            if draft.status != "confirmed" or not draft.confirmed_problem_text:
                raise TutorTurnError("TUTOR_DRAFT_NOT_READY", 409)
            if draft.thread_local_id != local_id:
                raise TutorTurnError("TUTOR_THREAD_MISMATCH", 409)
            problem = draft.confirmed_problem_text
            draft_id = str(draft.id)
            attachment_id = str(draft.resource_id or "")
            problem_page_no = draft.confirmed_page_no
    thread_id = runtime.thread_id("tutor", str(ctx.user_id), local_id)
    record = await runtime.load_task(thread_id)
    existing = dict(record.state)
    if not problem.strip():
        problem = existing.get("problem") or ""
    memory_source_at = existing.get("_memory_source_at")
    if memory_source_at is None:
        if existing:
            async with tenant_session(ctx.tenant_id) as session:
                source_session = await session.get(ChatSession, uuid.UUID(local_id))
                memory_source_at = source_session.created_at.isoformat() if source_session else None
        else:
            memory_source_at = datetime.now(UTC).isoformat()
    stored_plan_id = str(existing.get("plan_id") or "")
    stored_task_id = str(existing.get("task_id") or "")
    requested_plan_id = str(body.plan_id or "")
    requested_task_id = body.task_id or ""
    if existing and not stored_plan_id and requested_plan_id:
        raise TutorTurnError("TUTOR_PLAN_TASK_LATE_BIND", 409)
    if stored_plan_id and requested_plan_id and (
        stored_plan_id != requested_plan_id or stored_task_id != requested_task_id
    ):
        raise TutorTurnError("TUTOR_PLAN_TASK_MISMATCH", 409)
    plan_id = stored_plan_id or requested_plan_id
    task_id = stored_task_id or requested_task_id
    if plan_id:
        async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
            try:
                await validate_plan_task_attribution(
                    session,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    plan_id=uuid.UUID(plan_id),
                    task_id=task_id,
                    source_type="tutor_summary",
                )
            except (ValueError, PlanTaskAttributionError) as exc:
                code = getattr(exc, "code", "PLAN_TASK_NOT_FOUND")
                status = 404 if code == "PLAN_TASK_NOT_FOUND" else 409
                raise TutorTurnError(code, status) from None
    # 画像注入 (G9, P2-7 脱敏口径同问答): 读画像失败一律降级为"无画像"继续辅导
    profile = ProfileContext()
    band = ""
    try:
        profile = await build_profile_context(
            ctx.tenant_id,
            ctx.user_id,
            redis=redis,
            role="tutor",
            org_ids=ctx.org_ids,
        )
    except Exception:  # noqa: BLE001
        log.exception("tutor_profile_summary_failed")
    try:
        band = await problem_mastery_band(
            ctx.tenant_id,
            ctx.user_id,
            problem,
            org_ids=ctx.org_ids,
        )
    except Exception:  # noqa: BLE001
        # 与画像同样的降级口径: 算不出档位就按无画像走原有起始层级, 不拖垮辅导主链路
        log.exception("tutor_mastery_band_failed")
    payload = {
        "tenant_id": str(ctx.tenant_id),
        "user_id": str(ctx.user_id),
        "request_id": request_id,
        "problem": problem,
        "_memory_source_at": memory_source_at,
        "tutor_draft_id": draft_id,
        "attachment_id": attachment_id,
        "problem_page_no": problem_page_no,
        "messages": [{"role": "user", "content": body.message}],
        "check_solution": body.check_solution,
        # 画像摘要进 respond 的 system prompt; 薄弱 KC 名供开场关联卡点 (仅 KC 名, 无数值)
        "profile_summary": profile.summary,
        "profile_weak_points": profile.weak_points,
        # 掌握度档只决定起始 hint_level, 不进 prompt (P2-7: 数值与档位都不出境)
        "mastery_band": band,
    }
    if plan_id:
        payload["plan_id"] = plan_id
        payload["task_id"] = task_id
    try:
        record = await runtime.run_task("tutor", thread_id, payload)
    except BudgetExceeded:
        raise
    except GatewayError as exc:
        if exc.code == "HARNESS_OWNER_MISMATCH":
            raise TutorTurnError("NOT_FOUND", 404) from None
        status = _TUTOR_GATEWAY_ERRORS.get(exc.code)
        code = exc.code if status is not None else "GENERATION_FAILED"
        log.warning("tutor_turn_gateway_failed", code=code)
        raise TutorTurnError(code, status or 502) from None
    state = record.state
    # F4→F8 联动: 仅当本轮走了 summarize (trace 末项) 才把小结写入画像 —
    # trace/session_summary 会随 checkpointer 跨轮保留, 不能只看非空, 否则同 thread 续聊会重复计分。
    learner_insights: list[dict] = []
    plan_task_completion = None
    summary_raw = state.get("session_summary", "")
    trace = state.get("trace") or []
    if summary_raw and trace and trace[-1].get("node") == "summarize":
        try:
            summary = json.loads(summary_raw)
        except ValueError:
            summary = None
        if isinstance(summary, dict):
            learner_insights = await apply_tutor_summary(
                ctx, summary, session_id=local_id,
                observed_at=datetime.fromisoformat(memory_source_at) if memory_source_at else None,
                memory_revision=(state.get("_memory_context") or {}).get("revision"),
                source_event_id=f"{local_id}:{payload['request_id']}",
                kb_id=state.get("kb_id") or None,
            )
        if plan_id and task_id:
            try:
                async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
                    plan_task_completion = await complete_plan_task(
                        session,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        plan_id=uuid.UUID(plan_id),
                        task_id=task_id,
                        source_type="tutor_summary",
                        source_id=local_id,
                    )
            except (ValueError, PlanTaskAttributionError) as exc:
                code = getattr(exc, "code", "PLAN_TASK_NOT_FOUND")
                log.warning(
                    "tutor_plan_task_completion_failed",
                    plan_id=plan_id,
                    task_id=task_id,
                    code=code,
                )
                plan_task_completion = {"completed": False, "error_code": code}
    # 会话列表混排（UI 重构阶段 6 方案 A）：辅导首轮落一行 kind='tutor' 的
    # ChatSession（id=thread_local_id，与 checkpoint 同键），后续轮次仅刷新
    # updated_at 维持排序；标题只在创建时写入，用户重命名不被覆盖。
    title = " ".join((problem or body.message or "辅导解题").split())[:60] or "辅导解题"
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        row = await session.scalar(
            select(ChatSession).where(
                ChatSession.id == uuid.UUID(local_id),
                ChatSession.user_id == ctx.user_id,
            )
        )
        if row is None:
            session.add(
                ChatSession(
                    id=uuid.UUID(local_id),
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    title=title,
                    kind="tutor",
                )
            )
        else:
            row.updated_at = func.now()
        await session.commit()
    return {
        "thread_local_id": local_id,
        "reply": state.get("reply", ""),
        "hint_level": state.get("hint_level", 0),
        "stuck_type": state.get("stuck_type", ""),
        "session_summary": summary_raw,
        "learner_insights": learner_insights,
        "plan_task_completion": plan_task_completion,
    }
