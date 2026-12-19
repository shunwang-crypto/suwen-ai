from __future__ import annotations

import uuid
from typing import Any

import orjson
from eduagents_core.gateway.base import GatewayError
from eduagents_core.logging import get_logger
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sse_starlette.sse import EventSourceResponse

from ..db import tenant_session
from ..deps import AuthContext, api_rate_limited, status_poll_rate_limited
from ..models import Plan
from ..services import QuizKCError, finalize_plan, finalize_quiz

router = APIRouter(prefix="/api/threads", tags=["threads"])
log = get_logger("threads")

_QUIZ_OUTCOMES = {
    "succeeded",
    "cancelled_by_user",
    "generation_failed",
    "validation_failed",
}


class QuizFinalizeError(RuntimeError):
    """Raised when a quiz cannot produce a persisted, non-empty result."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def _quiz_outcome(state: dict) -> str:
    outcome = state.get("terminal_outcome")
    if outcome in _QUIZ_OUTCOMES:
        return outcome
    if (
        state.get("blueprint_confirmed")
        and isinstance(state.get("questions"), list)
        and state.get("questions")
        and not state.get("validation_errors")
    ):
        # Compatibility for a checkpoint created just before outcome v2. This
        # uses the graph's explicit confirmation flag, never question count,
        # to decide whether the blueprint was approved.
        return "succeeded"
    # Older checkpoints have no terminal_outcome. Never infer user
    # cancellation from an empty result.
    return "validation_failed" if state.get("ever_generated_nonempty") else "generation_failed"


def _quiz_failure(outcome: str, state: dict) -> dict:
    if outcome == "cancelled_by_user":
        return {
            "code": "QUIZ_CANCELLED_BY_USER",
            "message": "已取消本次出题",
            "stage": "confirm",
            "retryable": False,
            "attempts": 0,
        }
    if outcome == "validation_failed":
        return {
            "code": "QUIZ_VALIDATION_FAILED",
            "message": "题目质量检查未通过",
            "stage": "validate",
            "retryable": True,
            "attempts": max(0, int(state.get("retry_count") or 0)),
        }
    return {
        "code": "QUIZ_GENERATION_EMPTY",
        "message": "这次没有生成出可用题目，请重试。",
        "stage": "generate",
        "retryable": True,
        "attempts": max(0, int(state.get("retry_count") or 0)),
    }


def _is_persisted_quiz_result(result: Any) -> bool:
    return (
        isinstance(result, dict)
        and bool(result.get("quiz_id"))
        and isinstance(result.get("questions"), list)
        and bool(result["questions"])
    )


class ResumeIn(BaseModel):
    value: dict[str, Any] = Field(max_length=20)  # interrupt 决策 payload


def _sse(data: dict) -> str:
    return orjson.dumps(data).decode()


async def stream_task_run(
    runtime,
    kind: str,
    thread_id: str,
    ctx: AuthContext,
    payload: dict | None,
    resume=None,
    trace_prelude: list[dict] | None = None,
    retry=False,
):
    """原生任务 → SSE 事件流 (§6 协议): node_update/trace_event/interrupt/done。
    quiz/plan 完成时在 done 前落库并回传结果。M3-D2 的 interrupt→resume 协议载体。

    trace_prelude: 任务开始前由路由层决策产生的 trace 事件 (如画像定向出题选中的薄弱点),
    原样先行下发, 让"这卷题为什么是这些知识点"在前端时间线里可核对。
    """

    async def gen():
        yield {"event": "task_started", "data": _sse({"thread_id": thread_id, "status": "running"})}
        for tr in trace_prelude or []:
            yield {"event": "trace_event", "data": _sse(tr)}
        try:
            options = {"resume": resume}
            if retry:
                options["retry"] = True
            async for ev in runtime.stream_task(kind, thread_id, payload, **options):
                if ev["kind"] == "context":
                    # Admission identity is host metadata. Only an end event
                    # carries a completed task eligible for business writes.
                    continue
                elif ev["kind"] == "token":
                    # 图内真流式 token (目前 qa generate 写出; 其余图无 writer 即无此事件)
                    yield {
                        "event": "token",
                        "data": _sse(
                            {"text": ev["text"], "attempt": ev.get("attempt", 0)}
                        ),
                    }
                elif ev["kind"] == "tool":
                    yield {"event": "node_update", "data": _sse({"node": ev["tool"], "status": ev["status"], "source": ev.get("source", "Host")})}
                elif ev["kind"] == "compaction":
                    yield {"event": "node_update", "data": _sse({"node": "compaction", "status": ev["status"]})}
                elif ev["kind"] == "trace":
                    yield {"event": "trace_event", "data": _sse(ev["payload"])}
                elif ev["kind"] == "custom":
                    continue  # 未知自定义流事件: 向前兼容忽略
                elif ev["kind"] == "node":
                    delta = ev["delta"]
                    yield {
                        "event": "node_update",
                        "data": _sse({"node": ev["node"], "status": "done"}),
                    }
                    for tr in delta.get("trace") or []:
                        yield {"event": "trace_event", "data": _sse(tr)}
                elif ev["kind"] == "interrupt":
                    yield {
                        "event": "interrupt",
                        "data": _sse(
                            {
                                **ev["payload"],
                                "thread_id": thread_id,
                                "resume_url": f"/api/threads/{thread_id}/resume",
                            }
                        ),
                    }
                    return
                else:  # end
                    state = ev["state"]
                    if kind != "quiz" and state.get("failure_code"):
                        raise GatewayError(state["failure_code"], state.get("failure_message") or "任务未完成，请查看审查问题后重试")
                    _kind, _uid, local_id = runtime.parse_thread_id(thread_id)
                    result: dict | None = None
                    outcome: str | None = None
                    error: dict | None = None
                    if kind == "quiz":
                        outcome = _quiz_outcome(state)
                        if outcome == "succeeded":
                            # Only a successful transaction with a non-empty
                            # persisted result is allowed to emit succeeded.
                            if not isinstance(state.get("questions"), list) or not state.get(
                                "questions"
                            ):
                                raise QuizFinalizeError(
                                    "QUIZ_FINALIZE_INVALID",
                                    "题目保存结果无效，请重试",
                                )
                            try:
                                result = await finalize_quiz(ctx, local_id, state)
                            except QuizKCError as exc:
                                # KC readiness is a safe, actionable business
                                # error. Preserve its stable code over the
                                # generic finalize-failed infrastructure code.
                                raise QuizFinalizeError(
                                    exc.code,
                                    "练习知识点尚未准备好，请稍后重试",
                                ) from exc
                            except GatewayError:
                                raise
                            except Exception as exc:  # noqa: BLE001 - convert DB/UoW failures to SSE code
                                log.exception("quiz_finalize_failed", kind=kind)
                                raise QuizFinalizeError(
                                    "QUIZ_FINALIZE_FAILED",
                                    "题目保存失败，请重试",
                                ) from exc
                            if not _is_persisted_quiz_result(result):
                                log.error("quiz_finalize_invalid_result", kind=kind)
                                raise QuizFinalizeError(
                                    "QUIZ_FINALIZE_INVALID",
                                    "题目保存结果无效，请重试",
                                )
                        else:
                            error = _quiz_failure(outcome, state)
                    elif kind == "plan" and state.get("plan_confirmed"):
                        try:
                            result = await finalize_plan(ctx, local_id, state)
                        except GatewayError:
                            raise
                        except HTTPException as exc:
                            if exc.status_code < 500:
                                publication_codes = {"PLAN_CONFIRMATION_SUPERSEDED", "PLAN_CONFIRMATION_REQUIRED",
                                                     "PLAN_CONFIRMATION_CONFLICT", "PLAN_DELETED"}
                                raise GatewayError(
                                    exc.detail if isinstance(exc.detail, str) and exc.detail in publication_codes else "PLAN_SAVE_REJECTED",
                                    "确认意图或课程已变更，请检查当前计划后重新制定"
                                ) from exc
                            raise GatewayError("PLAN_SAVE_FAILED", "计划已确认，暂时无法保存") from exc
                        except Exception as exc:
                            raise GatewayError("PLAN_SAVE_FAILED", "计划已确认，暂时无法保存") from exc
                    elif kind == "qa":
                        result = {
                            "answer": state.get("answer", ""),
                            "refused": state.get("refused", False),
                            "route": state.get("route", ""),
                        }
                    done_data = {"thread_id": thread_id}
                    if kind == "quiz":
                        done_data.update(
                            {
                                "schema_version": 2,
                                "outcome": outcome,
                                "result": result,
                                "error": error,
                            }
                        )
                    else:
                        done_data["result"] = result or {}
                    yield {
                        "event": "done",
                        "data": _sse(done_data),
                    }
        except QuizFinalizeError as exc:
            yield {
                "event": "error",
                "data": _sse({"code": exc.code, "message": exc.message}),
            }
        except Exception as exc:
            log.exception("agent_task_stream_failed", kind=kind)
            # GatewayError/BudgetExceeded already carry a safe public code;
            # unknown exceptions stay behind the generic infrastructure code.
            code = getattr(exc, "code", None)
            message = getattr(exc, "message", None)
            yield {
                "event": "error",
                "data": _sse(
                    {
                        "code": code if isinstance(code, str) and code else "GRAPH_FAILED",
                        "message": message
                        if isinstance(message, str) and message
                        else "执行失败，请重试",
                    }
                ),
            }

    return EventSourceResponse(gen())


@router.post("/{thread_id}/resume")
async def resume_thread(
    thread_id: str,
    body: ResumeIn,
    request: Request,
    ctx: AuthContext = Depends(api_rate_limited),
):
    runtime = getattr(request.app.state, "harness", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="GRAPHS_UNAVAILABLE")
    try:
        kind, user_id, _local = runtime.parse_thread_id(thread_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="NOT_FOUND") from None
    if user_id != str(ctx.user_id):
        raise HTTPException(status_code=404, detail="NOT_FOUND")  # 不泄漏存在性
    if kind not in {"plan", "quiz", "qa", "tutor", "chat"}:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    await runtime.load_task(thread_id, check_running=True)
    if kind == "plan" and body.value.get("approved") is True:
        from ..models import PlanPublicationIntent
        from ..plan_publication import prepare_publication

        async with tenant_session(ctx.tenant_id) as session:
            intent = await session.get(PlanPublicationIntent, uuid.UUID(_local))
        if intent is not None and intent.status == "needs_confirmation":
            record = await runtime.load_task(thread_id, check_running=True)
            await prepare_publication(ctx, _local, record.state, reaffirm_legacy=True)
    return await stream_task_run(runtime, kind, thread_id, ctx, None, resume=body.value)


def _owned_root(runtime, thread_id, ctx):
    try:
        kind, uid, _ = runtime.parse_thread_id(thread_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="NOT_FOUND") from None
    if uid != str(ctx.user_id) or kind not in {"plan", "quiz", "qa", "tutor", "chat"}:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    return kind


@router.get("/{thread_id}/agents")
async def task_agents(thread_id: str, request: Request, ctx: AuthContext = Depends(status_poll_rate_limited)):
    runtime = getattr(request.app.state, "harness", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="HARNESS_UNAVAILABLE")
    kind = _owned_root(runtime, thread_id, ctx)
    record = await runtime.load_task(thread_id, check_running=True)
    if not record.state:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    fields = ("id", "name", "role", "status", "input_task_ids", "summary", "error_code", "duration_ms", "native_session_id")
    children = await runtime.learning_children(thread_id) if hasattr(runtime, "learning_children") else []
    child_events = [{"type": "agent", "node": "agent_collaboration", "event": "started" if v["status"] == "running" else v["status"],
                     "agent_name": v["name"], "agent_role": v["role"], "task_id": v["id"], "parent_task_id": thread_id, "summary": v["summary"]} for v in children]
    result = {"thread_id": thread_id, "status": record.status,
            "agents": [{k: v.get(k) for k in fields} for v in (record.state.get("team_tasks") or {}).values() if v["role"] != "user"] + children,
            "events": (record.state.get("agent_events") or []) + child_events, "budget": record.state.get("team_budget") or {},
            "review": record.state.get("plan_review"), "failure_code": record.state.get("failure_code"), "pending": record.pending}
    if kind == "plan" and record.status == "completed" and record.state.get("plan_confirmed"):
        _, _, local_id = runtime.parse_thread_id(thread_id)
        plan_id = uuid.UUID(local_id)
        async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
            saved = (await session.execute(
                select(Plan.id, Plan.kb_id)
                .where(Plan.id == plan_id, Plan.user_id == ctx.user_id)
            )).one_or_none()
        result["plan_delivery"] = (
            {"status": "saved", "plan_id": str(saved.id), "kb_id": str(saved.kb_id) if saved.kb_id else None}
            if saved else {"status": "pending"}
        )
        if saved is None:
            from ..models import PlanPublicationIntent

            async with tenant_session(ctx.tenant_id) as session:
                intent = await session.get(PlanPublicationIntent, plan_id)
            if intent is not None and intent.status == "needs_confirmation":
                result["plan_delivery"] = {"status": "pending", "confirmation_required": True}
            elif intent is not None and intent.status in {"superseded", "rejected"}:
                result["plan_delivery"] = {"status": intent.status, "error_code": intent.error_code}
    return result


@router.post("/{thread_id}/cancel")
async def cancel_task(thread_id: str, request: Request, ctx: AuthContext = Depends(api_rate_limited)):
    runtime = getattr(request.app.state, "harness", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="HARNESS_UNAVAILABLE")
    _owned_root(runtime, thread_id, ctx)
    if not (await runtime.load_task(thread_id)).state:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    record = await runtime.cancel_task(thread_id)
    return {"thread_id": thread_id, "status": record.status}


@router.post("/{thread_id}/retry")
async def retry_task(thread_id: str, request: Request, ctx: AuthContext = Depends(api_rate_limited)):
    runtime = getattr(request.app.state, "harness", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="HARNESS_UNAVAILABLE")
    kind = _owned_root(runtime, thread_id, ctx)
    record = await runtime.load_task(thread_id, check_running=True)
    if record.status not in {"failed", "cancelled"}:
        raise HTTPException(status_code=409, detail="TASK_NOT_FAILED")
    # Original host-admitted inputs and completed children survive; the caller
    # cannot replace task ownership, evidence scope, or the pinned prompt bundle.
    return await stream_task_run(runtime, kind, thread_id, ctx, {}, retry=True)
