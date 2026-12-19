"""Real PostgreSQL fences around real DSH provider and tool activities."""

import asyncio
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.harness_runtime import HarnessRuntime
from eduagents_api.learner_memory import LearnerMemoryService, lock_memory, revise_memory
from eduagents_api.memory_context import ensure_context, register_dependencies
from eduagents_api.models import (
    ChatMessage,
    ChatSession,
    HarnessContextAudit,
    HarnessSession,
    LearnerInsight,
    Plan,
    Quiz,
)
from eduagents_api.profile_summary import ProfileContext
from eduagents_api.routers.chat_stream import _persist_assistant
from eduagents_api.services import finalize_plan, finalize_quiz
from eduagents_core.gateway.base import ChatMessage as ModelMessage
from eduagents_core.gateway.base import ChatRequest, ChatResult, GatewayError
from sqlalchemy import select

from ..unit.test_native_agent_tasks import ScriptedModel
from .conftest import requires_services
from .test_insights_flow import _ctx, _register_login

pytestmark = requires_services
SECRET = "撤销前的学习记忆 SENTINEL"


async def seed_memories(user):
    uid = uuid.UUID(user)
    async with tenant_session(user) as session:
        chat = ChatSession(tenant_id=uid, user_id=uid, title="原业务历史")
        session.add(chat)
        await session.flush()
        message = ChatMessage(tenant_id=uid, session_id=chat.id, role="assistant", content=SECRET)
        rows = [LearnerInsight(tenant_id=uid, user_id=uid, source="chat_reflection",
                              kind="confused", text=SECRET if i == 0 else f"独立观察 {i}",
                              user_corrected=True) for i in range(3)]
        session.add_all([message, *rows])
        await session.flush()
        return [str(row.id) for row in rows], str(message.id)


class ExactMemory(LearnerMemoryService):
    def __init__(self, memories):
        super().__init__()
        self.memories = memories

    async def search(self, state, query, kc_names, limit=4):
        memory = self.memories.get(query)
        return {"memories": [memory] if memory else []}


def observation(identity, text=SECRET, **extra):
    return {"id": identity, "revision": 1, "text": text, **extra}


def payload(user, request="first", **extra):
    return {"user_id": user, "tenant_id": user, "request_id": request,
            "query": "解释定义", "messages": [{"role": "user", "content": "解释定义"}], **extra}


def answer_model(query=None):
    return ScriptedModel(([('search_learning_memories', {"query": query})] if query else []) + [
        ("submit_answer", {"answer": "从定义开始。", "source_ids": []}), "finished"])


async def runtime_for(client, memory, model, **settings):
    original = client._transport.app.state.harness
    deps = replace(original.deps, memory=memory, gateway=model,
                   settings=original.settings.model_copy(update=settings))
    runtime = HarnessRuntime(deps.settings, deps)
    await runtime.start()
    return runtime


async def test_outer_chat_answer_persistence_rejects_the_revoked_runtime_generation(client):
    user, headers = await _register_login(client, "context-chat-persist")
    ids, original_message = await seed_memories(user)
    memory = ExactMemory({"selected": observation(ids[0])})
    runtime = await runtime_for(client, memory, answer_model("selected"))
    thread = runtime.thread_id("qa", user, str(uuid.uuid4()))
    try:
        record = await runtime.run_task("qa", thread, payload(user))
        async with tenant_session(user) as session:
            chat_id = (await session.get(ChatMessage, uuid.UUID(original_message))).session_id
        context = SimpleNamespace(ctx=_ctx(uuid.UUID(user)), profile=ProfileContext(),
            session_id=chat_id, chat_mode="fast", kb_ids=[], memory_context={
                key: record.state[key] for key in ("_context_thread_id", "_context_generation", "user_id", "tenant_id")})
        assert (await client.delete(f"/api/profile/insights/{ids[0]}", headers=headers)).status_code == 204
        with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
            await _persist_assistant(context, "过期运行的最终回答", None, [])
        async with tenant_session(user) as session:
            assert await session.scalar(select(ChatMessage.id).where(ChatMessage.session_id == chat_id,
                ChatMessage.content == "过期运行的最终回答")) is None
    finally:
        await runtime.stop()


async def test_delete_fences_only_dependent_session_and_recovery_keeps_chat_history(client):
    user, headers = await _register_login(client, "context-precision")
    ids, message_id = await seed_memories(user)
    memory = ExactMemory({"a": observation(ids[0]), "b": observation(ids[1], "独立观察")})
    runtime = await runtime_for(client, memory, answer_model("a"))
    threads = [runtime.thread_id("qa", user, str(uuid.uuid4())) for _ in range(3)]
    try:
        events = [event async for event in runtime.stream_task("qa", threads[0], payload(user))]
        assert events[0]["kind"] == "context" and events[0]["state"]["_context_generation"] == 1
        first = await runtime.load_task(threads[0])
        runtime.deps.gateway = answer_model("b")
        independent = await runtime.run_task("qa", threads[1], payload(user))
        runtime.deps.gateway = answer_model()
        empty = await runtime.run_task("qa", threads[2], payload(user))
        assert all(record.native_archive for record in (first, independent, empty))
        response = await client.delete(f"/api/profile/insights/{ids[0]}", headers=headers)
        assert response.status_code == 204, response.text
        async with tenant_session(user) as session:
            affected, untouched, no_memory = [await session.get(HarnessSession, thread) for thread in threads]
            assert affected.context_generation == 2 and not affected.native_archive
            assert untouched.context_generation == no_memory.context_generation == 1
            assert untouched.native_archive == independent.native_archive and no_memory.native_archive == empty.native_archive
            assert (await session.get(ChatMessage, uuid.UUID(message_id))).content == SECRET
            [audit] = (await session.scalars(select(HarnessContextAudit))).all()
            assert audit.thread_id == threads[0] and audit.memory_ids == [ids[0]]
        # A global extraction revision by itself cannot reset either archive.
        async with tenant_session(user) as session:
            await lock_memory(session, user)
            await revise_memory(session, _ctx(uuid.UUID(user)))
        runtime.deps.gateway = answer_model()
        repeated = await runtime.run_task("qa", threads[1], payload(user, "second"))
        assert repeated.native_session_id == independent.native_session_id
        safe_model = answer_model()
        runtime.deps.gateway = safe_model
        recovered = await runtime.run_task("qa", threads[0], payload(user, "second",
            conversation_context=[{"role": "assistant", "content": SECRET}], profile_summary=SECRET))
        assert recovered.native_session_id != first.native_session_id
        assert SECRET not in json.dumps([message.content for request in safe_model.requests for message in request.messages])
        assert recovered.state["_context_generation"] == 2
        # A checkpoint from the first activity cannot replace the recovered state.
        first.status, first.pending = "completed", {"old": SECRET}
        with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
            await runtime._store.save(threads[0], first)
        newest = await runtime.load_task(threads[0])
        assert newest.state == recovered.state and newest.pending is None
    finally:
        await runtime.stop()


async def test_memory_removed_between_search_and_model_is_never_admitted(client):
    user, headers = await _register_login(client, "context-search-race")
    ids, _ = await seed_memories(user)
    started, release = asyncio.Event(), asyncio.Event()

    class DelayedMemory(ExactMemory):
        async def search(self, *args, **kwargs):
            result = await super().search(*args, **kwargs)
            started.set()
            await release.wait()
            return result

    model = answer_model("a")
    runtime = await runtime_for(client, DelayedMemory({"a": observation(ids[0])}), model)
    thread = runtime.thread_id("qa", user, str(uuid.uuid4()))
    job = asyncio.create_task(runtime.run_task("qa", thread, payload(user)))
    try:
        await asyncio.wait_for(started.wait(), 10)
        assert (await client.delete(f"/api/profile/insights/{ids[0]}", headers=headers)).status_code == 204
        release.set()
        with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
            await asyncio.wait_for(job, 10)
        assert len(model.requests) == 1
        assert SECRET not in json.dumps([message.content for request in model.requests for message in request.messages])
        failed = await runtime.load_task(thread)
        assert failed.status == "failed" and failed.state["failure_code"] == "HARNESS_CONTEXT_INVALIDATED"
    finally:
        release.set()
        await runtime.stop()
        await asyncio.gather(job, return_exceptions=True)


async def test_delete_during_provider_cancels_without_waiting_and_blocks_business_writes(client):
    user, headers = await _register_login(client, "context-provider-race")
    ids, _ = await seed_memories(user)
    started, cancelled = asyncio.Event(), asyncio.Event()

    class BlockedProvider(ScriptedModel):
        async def chat(self, req):
            if len(self.requests) == 1:
                self.requests.append(req)
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            return await super().chat(req)

    model = BlockedProvider([("search_learning_memories", {"query": "a"})])
    runtime = await runtime_for(client, ExactMemory({"a": observation(ids[0])}), model)
    thread = runtime.thread_id("qa", user, str(uuid.uuid4()))
    job = asyncio.create_task(runtime.run_task("qa", thread, payload(user)))
    try:
        await asyncio.wait_for(started.wait(), 10)
        stale = await runtime.load_task(thread)
        assert stale.state["_memory_dependencies"] == {ids[0]: 1}
        assert (await asyncio.wait_for(client.delete(f"/api/profile/insights/{ids[0]}", headers=headers), 2)).status_code == 204
        await asyncio.wait_for(cancelled.wait(), 2)
        with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
            await asyncio.wait_for(job, 10)
        stale.native_archive = {"sessions/old": "stale"}
        stale.state["plan_confirmed"] = True
        with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
            await runtime._store.save(thread, stale)
        ctx = _ctx(uuid.UUID(user))
        plan_id, quiz_id = str(uuid.uuid4()), str(uuid.uuid4())
        with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
            await finalize_plan(ctx, plan_id, {**stale.state, "plan_mode": "goal_only", "plan": {"stages": []}})
        with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
            await finalize_quiz(ctx, quiz_id, {**stale.state, "questions": [{"stem": "stale"}]})
        async with tenant_session(user) as session:
            row = await session.get(HarnessSession, thread)
            assert row.context_generation == 2 and row.state["failure_code"] == "HARNESS_CONTEXT_INVALIDATED"
            assert not row.native_archive and row.pending is None and not row.state.get("plan_confirmed")
            assert await session.get(Plan, uuid.UUID(plan_id)) is None
            assert await session.get(Quiz, uuid.UUID(quiz_id)) is None
    finally:
        await runtime.stop()
        await asyncio.gather(job, return_exceptions=True)


async def test_compaction_keeps_nested_dependencies_and_global_disable_spares_empty_session(client):
    user, headers = await _register_login(client, "context-compaction")
    ids, _ = await seed_memories(user)
    memory = ExactMemory({"a": observation(ids[0], newer_observation=observation(ids[1], "后来已经理解"))})

    class LongProvider:
        def __init__(self):
            self.requests = []

        async def chat(self, req):
            self.requests.append(req)
            calls = ()
            if len(self.requests) == 1:
                calls = ({"id": "recall", "type": "function", "function": {
                    "name": "search_learning_memories", "arguments": '{"query":"a"}'}},)
            text = "older turns summarized" if req.feature == "harness_compaction" else "a" * 4000
            return ChatResult(text, "fake", req.tier.value, 2000, 1000, 0, 0, "stub", tool_calls=calls)

    model = LongProvider()
    runtime = await runtime_for(client, memory, model, harness_context_window_tokens=8192)
    thread = runtime.thread_id("chat", user, str(uuid.uuid4()))
    empty_thread = runtime.thread_id("chat", user, str(uuid.uuid4()))
    try:
        for turn in range(5):
            request = ChatRequest(messages=(ModelMessage("system", "policy"), ModelMessage("user", f"turn {turn}:" + "x" * 2500)),
                                  user_id=user, tenant_id=user, request_id=str(turn), max_tokens=1000)
            _ = [item async for item in runtime.stream_chat(request, thread_id=thread)]
        assert any(request.feature == "harness_compaction" for request in model.requests)
        compacted = await runtime.load_task(thread)
        assert compacted.state["_memory_dependencies"] == {ids[0]: 1, ids[1]: 1}
        request = ChatRequest(messages=(ModelMessage("user", "empty context"),), user_id=user, tenant_id=user, request_id="empty")
        _ = [item async for item in runtime.stream_chat(request, thread_id=empty_thread)]
        empty = await runtime.load_task(empty_thread)
        assert not empty.state["_memory_dependencies"]
        assert (await client.patch(f"/api/profile/insights/{ids[1]}", headers=headers, json={"suppressed": True})).status_code == 200
        changed = await runtime.load_task(thread)
        assert changed.state["_context_generation"] == 2 and not changed.native_archive
        # Register a remaining dependency to test the wider memory-off scope.
        state = {"user_id": user, "tenant_id": user, "_context_thread_id": thread,
                 "_thread_lock_owner": changed.state["_thread_lock_owner"]}
        await ensure_context(state)
        await register_dependencies(state, {"memories": [observation(ids[2])]})
        assert (await client.post("/api/preferences/personalization", headers=headers, json={"enabled": False})).status_code == 200
        disabled = await runtime.load_task(thread)
        untouched = await runtime.load_task(empty_thread)
        assert disabled.state["_context_generation"] == 3
        assert untouched.native_session_id == empty.native_session_id and untouched.native_archive == empty.native_archive
        assert untouched.state["_context_generation"] == 1
    finally:
        await runtime.stop()


async def test_legacy_unknown_and_plan_artifacts_rebuild_without_losing_confirmation(client):
    user, headers = await _register_login(client, "context-artifacts")
    ids, _ = await seed_memories(user)
    uid = uuid.UUID(user)
    threads = [f"{kind}:{user}:{uuid.uuid4()}" for kind in ("plan", "plan", "chat")]
    plan = {"stages": [], "legal_draft": SECRET}
    pending = {"kind": "plan_confirm", "plan": plan}
    accepted_result = {"plan_id": str(uuid.uuid4()), "plan": plan}
    async with tenant_session(user) as session:
        for index, thread in enumerate(threads):
            session.add(HarnessSession(thread_id=thread, tenant_id=uid, user_id=uid, kind=thread.split(":")[0],
                status="awaiting_confirmation" if index == 0 else "completed",
                state={"user_id": user, "tenant_id": user, "plan": plan, "plan_confirmed": index == 1,
                       "result": accepted_result, "conversation_context": [{"role": "assistant", "content": SECRET}],
                       "profile_summary": SECRET}, pending=pending if index == 0 else None,
                native_session_id=uuid.uuid4().hex, native_archive={"sessions/opaque": "opaque"},
                dependency_tracking=index != 2, memory_dependencies={ids[0]: 1} if index != 2 else {}))
    assert (await client.delete(f"/api/profile/insights/{ids[0]}", headers=headers)).status_code == 204
    async with tenant_session(user) as session:
        draft, accepted, legacy = [await session.get(HarnessSession, thread) for thread in threads]
        assert draft.status == "awaiting_confirmation" and draft.pending == pending and draft.state["plan"] == plan
        assert accepted.status == "completed" and accepted.state["plan_confirmed"] and accepted.state["result"] == accepted_result
        assert all(row.context_generation == 2 and not row.native_archive for row in (draft, accepted, legacy))
        assert all(not row.state["conversation_context"] and not row.state["profile_summary"] for row in (draft, accepted, legacy))


async def test_host_generation_exists_when_memory_service_is_absent(client):
    user, headers = await _register_login(client, "context-no-service")
    runtime = await runtime_for(client, None, ScriptedModel(["first answer", "second answer"]))
    thread = runtime.thread_id("chat", user, str(uuid.uuid4()))
    state = {}
    try:
        request = ChatRequest(messages=(ModelMessage("user", "hello"),), user_id=user, tenant_id=user, request_id="first")
        _ = [item async for item in runtime.stream_chat(request, thread_id=thread, context_state=state)]
        first = await runtime.load_task(thread)
        assert state["_context_generation"] == first.state["_context_generation"] == 1
        assert (await client.post("/api/preferences/personalization", headers=headers, json={"enabled": False})).status_code == 200
        second = await runtime.load_task(thread)
        assert second.native_session_id == first.native_session_id and second.native_archive == first.native_archive
    finally:
        await runtime.stop()


async def test_old_goal_only_memory_archive_rebuilds_without_reinjecting_course_observations(client, monkeypatch):
    from eduagents_core.education.guided_plan import GuidedPlanTools
    from eduagents_core.education.plan import PlanTools
    from eduagents_core.education.toolkit import EducationTools

    from eval.capture_plan_memory_messages import CaptureModel

    user, _ = await _register_login(client, "context-old-goal-only")
    ids, _ = await seed_memories(user)
    memory = ExactMemory({"selected": observation(ids[0])})
    old_model = ScriptedModel([("search_learning_memories", {"query": "selected"}), "finished"])
    runtime = await runtime_for(client, memory, old_model, plan_generation_mode="guided")
    thread = runtime.thread_id("plan", user, str(uuid.uuid4()))
    plan_input = {"user_id": user, "tenant_id": user, "request_id": "old",
        "plan_mode": "goal_only", "kb_id": "", "goal": "两天学会导数定义",
        "total_days": 2, "budget_hours_per_day": 0.5}

    async def old_prepare(_tools):
        return None

    try:
        # Reproduce the previous domain registration with a real SDK turn.
        # The SDK creates the opaque archive; its files are never synthesized.
        with monkeypatch.context() as previous:
            previous.setattr(PlanTools, "add_memory_search", EducationTools.add_memory_search)
            previous.setattr(GuidedPlanTools, "prepare_context", old_prepare)
            with pytest.raises(GatewayError, match="HARNESS_RESULT_REQUIRED"):
                await runtime.run_task("plan", thread, plan_input)
        old = await runtime.load_task(thread)
        assert old.native_archive and old.state["_memory_dependencies"] == {ids[0]: 1}
        assert any("SENTINEL" in message.content for request in old_model.requests for message in request.messages)
        current_model = CaptureModel()
        runtime.deps.gateway = current_model
        rebuilt = await runtime.run_task("plan", thread, {**plan_input, "request_id": "current",
            "conversation_context": [{"role": "assistant", "content": SECRET}]})
        assert rebuilt.status == "awaiting_confirmation" and rebuilt.state["_context_generation"] == 2
        assert rebuilt.native_session_id != old.native_session_id
        assert rebuilt.state["_memory_dependencies"] == {}
        assert all("SENTINEL" not in message.content for request in current_model.requests for message in request.messages)
        first_input = next(json.loads(message.content)["input"] for message in current_model.requests[0].messages if message.role == "user")
        assert first_input["historical_memories"] == [] and first_input["historical_memory_status"] == "not_applicable"
    finally:
        await runtime.stop()


async def test_expired_memory_archive_rebuilds_at_admission_without_a_control_operation(client):
    user, _ = await _register_login(client, "context-expired-archive")
    ids, _ = await seed_memories(user)
    async with tenant_session(user) as session:
        item = await session.get(LearnerInsight, uuid.UUID(ids[0]))
        item.user_corrected = False
        item.expires_at = datetime.now(UTC) + timedelta(days=1)
    first_model = answer_model("selected")
    runtime = await runtime_for(client, ExactMemory({"selected": observation(ids[0])}), first_model)
    thread = runtime.thread_id("qa", user, str(uuid.uuid4()))
    try:
        old = await runtime.run_task("qa", thread, payload(user))
        assert old.native_archive and old.state["_memory_dependencies"] == {ids[0]: 1}
        assert any("SENTINEL" in message.content for request in first_model.requests for message in request.messages)
        # Passage of the TTL does not issue a user control or increment revision.
        async with tenant_session(user) as session:
            item = await session.get(LearnerInsight, uuid.UUID(ids[0]))
            item.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            assert item.revision == 1
            assert (await session.get(HarnessSession, thread)).context_generation == 1
        current_model = answer_model()
        runtime.deps.gateway = current_model
        rebuilt = await runtime.run_task("qa", thread, payload(user, "second",
            conversation_context=[{"role": "assistant", "content": SECRET}], profile_summary=SECRET))
        assert rebuilt.status == "completed" and rebuilt.state["_context_generation"] == 2
        assert rebuilt.native_session_id != old.native_session_id and rebuilt.state["_memory_dependencies"] == {}
        assert all("SENTINEL" not in message.content for request in current_model.requests for message in request.messages)
    finally:
        await runtime.stop()


async def test_tutor_display_survives_disable_and_never_reenters_rebuilt_sdk_context(client):
    user, headers = await _register_login(client, "tutor-display-rebuild")
    summary = {"misconceptions": [], "review_suggestions": [SECRET]}

    class VerifiedTutor(ScriptedModel):
        async def chat(self, req):
            if req.feature == "tutor_verify_solution":
                return ChatResult(json.dumps({"complete": True, "correct": True, "independent": True}),
                                  "controlled", req.tier.value, 1, 1, 0, 0, "stub")
            return await super().chat(req)

    model = VerifiedTutor([("assess_student_turn", {"stuck_type": "unknown"}),
        ("submit_tutor_reply", {"reply": SECRET, "summary": summary}), "finished"])
    runtime = await runtime_for(client, None, model)
    local = str(uuid.uuid4())
    thread = runtime.thread_id("tutor", user, local)
    try:
        first = await runtime.run_task("tutor", thread, {"tenant_id": user, "user_id": user,
            "request_id": "first", "problem": "计算 1+1", "profile_summary": SECRET,
            "check_solution": True, "messages": [{"role": "user", "content": "1+1=2，把两个一合在一起得到二。"}]})
        assert first.native_archive and json.loads(first.state["session_summary"]) == summary
        before = await client.get(f"/api/tutor/{local}", headers=headers)
        assert before.status_code == 200
        assert (await client.post("/api/preferences/personalization", headers=headers,
                                  json={"enabled": False})).status_code == 200
        after = await client.get(f"/api/tutor/{local}", headers=headers)
        assert after.status_code == 200
        assert after.json()["messages"] == before.json()["messages"]
        assert json.loads(after.json()["session_summary"]) == summary
        clean = await runtime.load_task(thread)
        assert not clean.native_archive and clean.state["messages"] == []
        assert clean.state["display_messages"]

        fresh = ScriptedModel([("assess_student_turn", {"stuck_type": "unknown"}),
            ("submit_tutor_reply", {"reply": "从本轮问题开始。"}), "finished"])
        runtime.deps.gateway = fresh
        await runtime.run_task("tutor", thread, {"request_id": "second", "check_solution": False,
            "profile_summary": "", "messages": [{"role": "user", "content": "请从这轮重新提示。"}]})
        assert SECRET not in json.dumps([m.to_wire() for req in fresh.requests for m in req.messages], ensure_ascii=False)
        result = await client.get(f"/api/tutor/{local}", headers=headers)
        assert len(result.json()["messages"]) == len(before.json()["messages"]) + 2
        another, other_headers = await _register_login(client, "tutor-display-other")
        assert another != user
        assert (await client.get(f"/api/tutor/{local}", headers=other_headers)).status_code == 404
    finally:
        await runtime.stop()
