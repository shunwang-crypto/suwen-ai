"""A real SDK activity resumes a PostgreSQL confirmation after runtime restart."""

import asyncio
import json
import uuid

import pytest
from eduagents_api.harness_runtime import HarnessRuntime
from eduagents_core.config import get_settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.gateway.base import GatewayError

from .conftest import requires_services

pytestmark = requires_services


class FakeGateway:
    def __init__(self):
        self.features = []

    async def chat(self, req):
        if req.feature.startswith("agent_"):
            from native_model import native_fixture_reply
            return await native_fixture_reply(self, req)
        from eduagents_core.gateway.base import ChatResult

        self.features.append(req.feature)
        if req.feature == "quiz_blueprint":
            data = {
                "items": [{"kc_name": "加法", "type": "single", "difficulty": "easy"}],
                "summary": "基础练习",
            }
        elif req.feature == "quiz_verify":
            data = {"issues": []}
        else:
            data = {
                "questions": [
                    {
                        "type": "single",
                        "stem": "1+1=?",
                        "options": ['2', '3', '选项三', '选项四'],
                        "answer": "A",
                        "explanation": "两个一相加得二",
                        "kc_names": ["加法"],
                        "difficulty": "easy",
                        "source_hint": None,
                    }
                ]
            }
        return ChatResult(json.dumps(data), "fake", req.tier.value, 1, 1, 0, 0, "stub")


async def test_restart_and_duplicate_resume_do_not_recreate_quiz(client):
    from eduagents_api.db import tenant_session
    from eduagents_api.deps import AuthContext
    from eduagents_api.models import Question
    from eduagents_api.services import finalize_quiz
    from sqlalchemy import func, select

    # Register through the same authenticated lifecycle as production.
    email = f"harness-recovery-{uuid.uuid4().hex[:12]}@test.eduagents.cn"
    registered = await client.post(
        "/api/auth/register", json={"email": email, "password": "pass-12345"}
    )
    assert registered.status_code == 201
    owner = registered.json()["id"]
    local_id = str(uuid.uuid4())
    thread = HarnessRuntime.thread_id("quiz", owner, local_id)
    settings = get_settings()
    gateway = FakeGateway()
    deps = EducationDeps(settings=settings, gateway=gateway)
    first = HarnessRuntime(settings, deps)
    await first.start()
    try:
        events = [
            event
            async for event in first.stream_task(
                "quiz",
                thread,
                {
                    "tenant_id": owner,
                    "user_id": owner,
                    "request_id": uuid.uuid4().hex,
                    "topic": "导数",
                    "num_questions": 1,
                    "difficulty_mix": {"easy": 1},
                    "confirmation_mode": "required",
                    "evidence_policy": "mastery_eligible",
                },
            )
        ]
        assert events[-1]["kind"] == "interrupt"
        assert gateway.features.count("quiz_blueprint") == 1
    finally:
        await first.stop()
    second = HarnessRuntime(settings, deps)
    await second.start()
    try:
        events = [
            event
            async for event in second.stream_task(
                "quiz", thread, None, resume={"approved": True}
            )
        ]
        assert events[-1]["kind"] == "end"
        state = events[-1]["state"]
        assert state["blueprint_confirmed"] and len(state["questions"]) == 1
        assert gateway.features.count("quiz_blueprint") == 1
        model_calls = len(gateway.features)
        replay = [
            event
            async for event in second.stream_task(
                "quiz", thread, None, resume={"approved": True}
            )
        ]
        assert len(replay) == 1 and replay[0]["kind"] == "end"
        assert {key: value for key, value in replay[0]["state"].items() if key != "_thread_lock_owner"} == {
            key: value for key, value in state.items() if key != "_thread_lock_owner"}
        assert replay[0]["state"]["_thread_lock_owner"] != state["_thread_lock_owner"]
        assert len(gateway.features) == model_calls
        ctx = AuthContext(
            user_id=uuid.UUID(owner), tenant_id=uuid.UUID(owner), role="student", jti="test"
        )
        with pytest.raises(GatewayError, match="HARNESS_THREAD_LOCK_LOST"):
            await finalize_quiz(ctx, local_id, state)
        current_state = replay[0]["state"]
        saved = await finalize_quiz(ctx, local_id, current_state)
        assert await finalize_quiz(ctx, local_id, current_state) == saved
        async with tenant_session(owner) as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(Question)
                    .where(Question.quiz_id == uuid.UUID(local_id))
                )
                == 1
            )
    finally:
        await second.stop()


async def test_quiz_read_export_and_finalize_preserve_generated_order(client):
    from eduagents_api.db import tenant_session
    from eduagents_api.deps import AuthContext
    from eduagents_api.models import Question, Quiz
    from eduagents_api.routers.quiz import get_quiz
    from eduagents_api.routers.teacher import _load_quiz
    from eduagents_api.services import finalize_quiz

    email = f"harness-order-{uuid.uuid4().hex[:12]}@test.eduagents.cn"
    response = await client.post(
        "/api/auth/register", json={"email": email, "password": "pass-12345"}
    )
    assert response.status_code == 201
    owner = uuid.UUID(response.json()["id"])
    quiz_id = uuid.uuid4()
    # Both physical insertion and UUID order oppose the generated order.
    question_ids = sorted([uuid.uuid4(), uuid.uuid4()], reverse=True)
    async with tenant_session(owner) as session:
        session.add(
            Quiz(id=quiz_id, tenant_id=owner, user_id=owner, title="有序题卷", status="ready")
        )
        await session.flush()
        for ordinal in (1, 0):
            session.add(
                Question(
                    id=question_ids[ordinal],
                    tenant_id=owner,
                    quiz_id=quiz_id,
                    type="single",
                    stem=f"题目 {ordinal + 1}",
                    options_json=["2", "3"],
                    answer="A",
                    explanation="",
                    kc_ids=[],
                    difficulty="easy",
                    source_meta_json={"quiz_ordinal": ordinal},
                )
            )
            await session.flush()
    ctx = AuthContext(user_id=owner, tenant_id=owner, role="teacher", jti="test")
    expected = [str(question_id) for question_id in question_ids]
    detail = await get_quiz(quiz_id, ctx)
    assert [question["id"] for question in detail["questions"]] == expected
    _quiz, exported = await _load_quiz(ctx, quiz_id)
    assert [str(question.id) for question in exported] == expected
    state = {"questions": [{"type": "single", "stem": "旧快照", "answer": "A"}]}
    replay = await finalize_quiz(ctx, str(quiz_id), state)
    assert replay["questions"] == detail["questions"]

async def test_parallel_api_runtimes_share_confirmation_lock_and_native_archive(client):
    from eduagents_core.gateway.base import GatewayError
    registered = await client.post("/api/auth/register", json={
        "email": f"native-lock-{uuid.uuid4().hex[:10]}@test.eduagents.cn", "password": "pass-12345"})
    owner = registered.json()["id"]
    settings, gateway = get_settings(), FakeGateway()
    deps = EducationDeps(settings=settings, gateway=gateway)
    first, second = HarnessRuntime(settings, deps), HarnessRuntime(settings, deps)
    await first.start()
    await second.start()
    thread = first.thread_id("quiz", owner, str(uuid.uuid4()))
    try:
        await first.run_task("quiz", thread, {"user_id": owner, "tenant_id": owner,
            "request_id": "lock-request", "topic": "加法", "num_questions": 1,
            "difficulty_mix": {"easy": 1}, "confirmation_mode": "required"})
        a, b = await asyncio.gather(first.run_task("quiz", thread, resume={"approved": True}),
                                   second.run_task("quiz", thread, resume={"approved": True}))
        assert a.status == b.status == "completed"
        assert {key: value for key, value in a.state.items() if key != "_thread_lock_owner"} == {
            key: value for key, value in b.state.items() if key != "_thread_lock_owner"}
        assert a.state["_thread_lock_owner"] != b.state["_thread_lock_owner"]
        assert a.native_archive == b.native_archive
        assert gateway.features.count("quiz_generate") == 1
        with pytest.raises(GatewayError, match="HARNESS_OWNER_MISMATCH"):
            await second.run_task("quiz", thread, {"user_id": str(uuid.uuid4())})
    finally:
        await first.stop()
        await second.stop()


def _event(response, name):
    assert response.status_code == 200, response.text
    lines = response.text.replace("\r\n", "\n").split("\n\n")
    return next(json.loads(block.split("data: ", 1)[1]) for block in lines
                if block.startswith(f"event: {name}\n"))


async def test_confirmed_plan_survives_failed_save_restart_and_concurrent_replay(client, monkeypatch):
    from eduagents_api.deps import AuthContext
    from eduagents_api.routers import threads
    from eduagents_api.services import finalize_plan
    from eduagents_core.gateway import OpenAIGateway

    email = f"plan-publish-{uuid.uuid4().hex[:10]}@test.eduagents.cn"
    credentials = {"email": email, "password": "pass-12345"}
    register = await client.post("/api/auth/register", json=credentials)
    assert register.status_code == 201, register.text
    owner = uuid.UUID(register.json()["id"])
    login = await client.post("/api/auth/login", json=credentials)
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    old_id = str(uuid.uuid4())
    await finalize_plan(AuthContext(owner, owner, "student", "test"), old_id, {
        "goal": "现有计划", "budget_hours_per_day": 1,
        "plan_mode": "goal_only", "plan": {"stages": []},
    })

    settings = get_settings().model_copy(update={"plan_generation_mode": "guided"})
    gateway = OpenAIGateway(settings)
    chat = gateway.chat
    model_calls = []

    async def counted(req):
        model_calls.append(req.feature)
        return await chat(req)

    monkeypatch.setattr(gateway, "chat", counted)
    attempts = []

    async def fail_once(ctx, local_id, state):
        attempts.append(local_id)
        if len(attempts) == 1:
            raise ConnectionError("injected interruption before plan transaction")
        return await finalize_plan(ctx, local_id, state)

    monkeypatch.setattr(threads, "finalize_plan", fail_once)
    deps = EducationDeps(settings=settings, gateway=gateway)
    app = client._transport.app
    original_runtime = app.state.harness
    first = HarnessRuntime(settings, deps)
    await first.start()
    try:
        app.state.harness = first
        draft = _event(await client.post("/api/plans", headers=headers, json={
            "goal": "练习单位换算", "plan_mode": "goal_only", "total_days": 1,
            "budget_hours_per_day": 1,
        }), "interrupt")
        assert draft["kind"] == "plan_confirm"
        assert model_calls
        drafted_calls = len(model_calls)
        resume_url = draft["resume_url"]
        thread = draft["thread_id"]
        plan_id = thread.rsplit(":", 1)[-1]
        first_confirmation = await client.post(resume_url, headers=headers, json={"value": {"approved": True}})
        assert _event(first_confirmation, "error")["code"] == "PLAN_SAVE_FAILED"
        assert (await client.get(f"/api/plans/{old_id}", headers=headers)).json()["status"] == "active"
        assert (await client.get(f"/api/plans/{plan_id}", headers=headers)).status_code == 404
    finally:
        app.state.harness = original_runtime
        await first.stop()

    second = HarnessRuntime(settings, deps)
    await second.start()
    try:
        app.state.harness = second
        status_url = f"/api/threads/{thread}/agents"
        pending = (await client.get(status_url, headers=headers)).json()
        assert pending["status"] == "completed" and pending["pending"] is None
        assert pending["plan_delivery"] == {"status": "pending"}
        assert attempts == [plan_id]  # polling reads the database without writing
        replies = await asyncio.gather(*(
            client.post(resume_url, headers=headers, json={"value": {"approved": True}})
            for _ in range(2)
        ))
        results = [_event(reply, "done")["result"] for reply in replies]
        assert results[0] == results[1]
        assert results[0]["plan_id"] == plan_id
        assert len(model_calls) == drafted_calls
        plans = (await client.get("/api/plans", headers=headers)).json()
        assert {row["id"]: row["status"] for row in plans} == {old_id: "archived", plan_id: "active"}
        delivered = (await client.get(status_url, headers=headers)).json()
        assert delivered["plan_delivery"] == {"status": "saved", "plan_id": plan_id, "kb_id": None}
    finally:
        app.state.harness = original_runtime
        await second.stop()
