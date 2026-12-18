from __future__ import annotations

import asyncio
import uuid

from eduagents_api.db import plain_session
from eduagents_api.deps import AuthContext, _ensure_account_active, _load_org_memberships
from eduagents_api.harness_runtime import HarnessRuntime
from eduagents_api.learner_memory import create_learner_memory
from eduagents_api.models import User
from eduagents_api.tutor_jobs import TutorJobInput, TutorJobResult
from eduagents_api.tutor_receipts import claim_turn, finish_turn
from eduagents_api.tutor_service import TutorTurn, TutorTurnError, run_tutor_turn
from eduagents_api.wallet import InsufficientCredits
from eduagents_core.education.context import EducationDeps
from eduagents_core.gateway import BudgetExceeded
from fastapi import HTTPException

from .enrichment import get_worker_gateway


async def _start_tutor_runtime(settings, redis):
    embedder = None
    if settings.embedding_mode in {"live", "ollama"} and settings.memory_semantic_mode == "auto":
        from eduagents_core.embedding.providers import create_embedder

        embedder = create_embedder(settings)
    memory = await create_learner_memory(settings, embedder)
    from eduagents_api.learning_data import LearningData
    runtime = HarnessRuntime(settings, EducationDeps(settings=settings, gateway=get_worker_gateway(settings),
                                                    memory=memory, learning_data=LearningData(redis=redis, settings=settings)))
    await runtime.start()
    return runtime


async def stop_tutor_runtime(worker_ctx: dict) -> None:
    startup = worker_ctx.get("tutor_runtime_state", {}).get("startup") or worker_ctx.get("tutor_runtime")
    if startup is not None:
        result, = await asyncio.gather(startup, return_exceptions=True)
        if isinstance(result, HarnessRuntime):
            await result.stop()


async def run_tutor_turn_job(worker_ctx: dict, job: TutorJobInput, request_id: str) -> TutorJobResult:
    identity = job.identity
    redis = worker_ctx["redis"]
    token = None
    turn_id = uuid.UUID(request_id)
    ctx = None
    try:
        user_id = uuid.UUID(identity["user_id"])
        await _ensure_account_active(redis, user_id)
        org_ids, admin_org_ids = await _load_org_memberships(redis, user_id)
        async with plain_session() as session:
            user = await session.get(User, user_id)
            if user is None or user.status != "active":
                raise HTTPException(status_code=401, detail="ACCOUNT_DISABLED")
            role = user.role
        ctx = AuthContext(
            user_id=user_id, tenant_id=uuid.UUID(identity["tenant_id"]), role=role, jti="",
            org_ids=org_ids, admin_org_ids=admin_org_ids,
        )
        token, previous = await claim_turn(ctx, turn_id, job.body)
        if previous is not None:
            return TutorJobResult(previous)
        runtime_state = worker_ctx.setdefault("tutor_runtime_state", {})
        startup = runtime_state.get("startup")
        if startup is None:
            startup = runtime_state["startup"] = asyncio.create_task(_start_tutor_runtime(worker_ctx["settings"], redis))
        try:
            runtime = await asyncio.shield(startup)
        except Exception:
            if runtime_state.get("startup") is startup:
                runtime_state.pop("startup", None)
            raise
        result = await run_tutor_turn(TutorTurn.model_validate(job.body), ctx, runtime, redis, request_id)
    except InsufficientCredits as error:
        outcome = TutorJobResult(status="failed", code=error.code, message=error.message, http_status=402)
    except BudgetExceeded as error:
        outcome = TutorJobResult(status="failed", code=error.code, message=error.message, http_status=429)
    except TutorTurnError as error:
        outcome = TutorJobResult(status="failed", code=error.code, http_status=error.status_code)
    except HTTPException as error:
        outcome = TutorJobResult(status="failed", code=error.detail, http_status=error.status_code)
    else:
        outcome = TutorJobResult(status="completed", result=result)
    if token is not None:
        await finish_turn(ctx, turn_id, token, outcome)
    return outcome
