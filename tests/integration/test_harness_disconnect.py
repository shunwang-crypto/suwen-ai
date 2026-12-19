"""Real PostgreSQL locks plus the real SSE/SDK cancellation boundary."""

import asyncio
import copy
import uuid

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.deps import AuthContext
from eduagents_api.harness_runtime import HarnessRuntime
from eduagents_api.routers.threads import stream_task_run
from eduagents_core.config import get_settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.gateway.base import GatewayError
from eduagents_core.harness.task import TaskRecord
from sqlalchemy import text

from .conftest import requires_services

pytestmark = requires_services


async def owner(client):
    credentials = {"email": f"disconnect-{uuid.uuid4().hex[:10]}@test.eduagents.cn", "password": "pass-12345"}
    response = await client.post("/api/auth/register", json=credentials)
    assert response.status_code == 201
    uid = response.json()["id"]
    login = await client.post("/api/auth/login", json=credentials)
    return uid, {"Authorization": f"Bearer {login.json()['access_token']}"}


async def test_real_sse_disconnect_checkpoints_and_releases_pg_lock(client):
    from ..unit.test_native_agent_tasks import BLUEPRINT, QUESTION, ScriptedModel

    uid, headers = await owner(client)
    settings = get_settings().model_copy(update={"harness_native_extensions_enabled": False})
    model = ScriptedModel([("submit_blueprint", {"blueprint": BLUEPRINT}), "finished"])
    runtime = HarnessRuntime(settings, EducationDeps(settings, model))
    await runtime.start()
    thread = runtime.thread_id("quiz", uid, str(uuid.uuid4()))
    app = client._transport.app
    original_runtime = app.state.harness
    app.state.harness = runtime
    try:
        await runtime.run_task("quiz", thread, {"user_id": uid, "tenant_id": uid,
            "topic": "加法", "num_questions": 1, "confirmation_mode": "required"})
        entered = asyncio.Event()

        class BlockedModel:
            async def chat(self, _req):
                entered.set()
                await asyncio.Event().wait()

        runtime.deps.gateway = BlockedModel()
        ctx = AuthContext(uuid.UUID(uid), uuid.UUID(uid), "student", "test")
        response = await stream_task_run(runtime, "quiz", thread, ctx, None, resume={"approved": True})
        sent = []

        async def receive():
            await entered.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        await asyncio.wait_for(response({"type": "http", "method": "POST", "path": "/resume", "headers": [],
                                              "asgi": {"version": "3.0"}}, receive, send), 20)
        record = await runtime.load_task(thread)
        assert record.status == "failed" and record.state["failure_code"] == "HARNESS_INTERRUPTED"
        assert record.state["blueprint_confirmed"] and record.native_archive
        async with tenant_session(uid) as session:
            assert await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:id,0))"), {"id": thread})
        status = await client.get(f"/api/threads/{thread}/agents", headers=headers)
        assert status.json()["status"] == "failed"
        resumed = await client.post(f"/api/threads/{thread}/resume", headers=headers, json={"value": {"approved": True}})
        assert "HARNESS_INTERRUPTED" in resumed.text and "HARNESS_NOT_PAUSED" not in resumed.text
        runtime.deps.gateway = ScriptedModel([("submit_quiz", {"questions": [QUESTION]}), "finished"])
        retry = await client.post(f"/api/threads/{thread}/retry", headers=headers)
        assert 'event: done' in retry.text and '"outcome":"succeeded"' in retry.text
        finished = await runtime.load_task(thread)
        assert finished.status == "completed"
        replay = await client.post(f"/api/threads/{thread}/resume", headers=headers, json={"value": {"approved": True}})
        assert 'event: done' in replay.text
        assert sent[0]["type"] == "http.response.start"
    finally:
        app.state.harness = original_runtime
        await runtime.stop()


async def test_orphaned_running_poll_is_durable_and_active_owner_is_untouched(client):
    uid, headers = await owner(client)
    runtime = client._transport.app.state.harness
    thread = runtime.thread_id("quiz", uid, str(uuid.uuid4()))
    record = TaskRecord({"user_id": uid, "tenant_id": uid, "sentinel": "preserved"}, "running",
                        {"kind": "blueprint_confirm"}, "session", {"opaque": "preserved"})
    await runtime._store.save(thread, record)
    async with runtime._store.lock(thread):
        record = await runtime.load_task(thread)
        record.status = "running"
        await runtime._store.save(thread, record)
        active = await runtime.load_task(thread, check_running=True)
        assert active.status == "running"
    result = await client.get(f"/api/threads/{thread}/agents", headers=headers)
    assert result.status_code == 200 and result.json()["failure_code"] == "HARNESS_INTERRUPTED"
    durable = await runtime.load_task(thread)
    assert durable.status == "failed" and durable.pending == record.pending
    assert durable.native_archive == record.native_archive and durable.state["sentinel"] == "preserved"
    # Polling fences the previous owner before a new execution starts.
    with pytest.raises(GatewayError, match="HARNESS_THREAD_LOCK_LOST"):
        await runtime._store.save(thread, record)
    stale = copy.deepcopy(durable)
    async with runtime._store.lock(thread):
        current = await runtime.load_task(thread)
        current.state["sentinel"] = "new-owner"
        await runtime._store.save(thread, current)
    with pytest.raises(GatewayError, match="HARNESS_THREAD_LOCK_LOST"):
        await runtime._store.save(thread, stale)
    assert (await runtime.load_task(thread)).state["sentinel"] == "new-owner"
    cancelled = await client.post(f"/api/threads/{thread}/cancel", headers=headers)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert not (await runtime.load_task(thread)).state.get("failure_code")


async def test_interrupted_pending_can_confirm_existing_native_blueprint(client):
    from ..unit.test_native_agent_tasks import BLUEPRINT, QUESTION, ScriptedModel

    uid, headers = await owner(client)
    settings = get_settings().model_copy(update={"harness_native_extensions_enabled": False})
    model = ScriptedModel([("submit_blueprint", {"blueprint": BLUEPRINT}), "finished"])
    runtime = HarnessRuntime(settings, EducationDeps(settings, model))
    await runtime.start()
    app = client._transport.app
    original = app.state.harness
    app.state.harness = runtime
    thread = runtime.thread_id("quiz", uid, str(uuid.uuid4()))
    try:
        await runtime.run_task("quiz", thread, {"user_id": uid, "tenant_id": uid,
            "topic": "加法", "num_questions": 1, "confirmation_mode": "required"})
        async with runtime._store.lock(thread):
            record = await runtime.load_task(thread)
            record.status = "running"
            await runtime._store.save(thread, record)
        status = await client.get(f"/api/threads/{thread}/agents", headers=headers)
        assert status.json()["failure_code"] == "HARNESS_INTERRUPTED" and status.json()["pending"]
        runtime.deps.gateway = ScriptedModel([("submit_quiz", {"questions": [QUESTION]}), "finished"])
        response = await client.post(f"/api/threads/{thread}/resume", headers=headers, json={"value": {"approved": True}})
        assert 'event: done' in response.text and '"outcome":"succeeded"' in response.text
        assert not (await runtime.load_task(thread)).state.get("failure_code")
    finally:
        app.state.harness = original
        await runtime.stop()
