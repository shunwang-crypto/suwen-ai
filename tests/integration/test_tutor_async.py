from __future__ import annotations

import uuid

import pytest
from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker
from eduagents_api.db import tenant_session
from eduagents_api.harness_runtime import HarnessRuntime
from eduagents_api.models import HarnessSession
from eduagents_core.config import get_settings
from eduagents_worker import tutor_turns
from eduagents_worker.main import WorkerSettings
from sqlalchemy import text

from .conftest import requires_services

pytestmark = requires_services


async def _login(client):
    credentials = {"email": f"async-tutor-{uuid.uuid4().hex[:12]}@test.eduagents.cn", "password": "pass-12345"}
    created = await client.post("/api/auth/register", json=credentials)
    assert created.status_code == 201
    response = await client.post("/api/auth/login", json=credentials)
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
async def tutor_worker(client, monkeypatch):
    # Other integration tests leave real jobs on the session's default queue.
    queue_name = f"test:tutor:{uuid.uuid4().hex}"
    monkeypatch.setattr(client._transport.app.state.arq, "default_queue_name", queue_name)
    settings = get_settings()
    pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    worker = Worker(
        functions=WorkerSettings.functions, redis_pool=pool, queue_name=queue_name,
        burst=True, max_burst_jobs=1, handle_signals=False,
        on_shutdown=tutor_turns.stop_tutor_runtime, ctx={"settings": settings},
    )
    try:
        yield worker
    finally:
        await worker.close()


async def test_tutor_turn_survives_request_replay_and_runs_once(client, monkeypatch, tutor_worker):
    owner = await _login(client)
    other = await _login(client)
    thread_id, turn_id = uuid.uuid4(), uuid.uuid4()
    path = f"/api/tutor/turns/{turn_id}"
    body = {"thread_local_id": str(thread_id), "problem": "求复合函数的导数", "message": "我使用链式法则"}
    calls = []

    async def start_runtime(settings, redis):
        return object()

    async def run_turn(turn, ctx, runtime, redis, request_id):
        calls.append((turn.thread_local_id, request_id))
        return {"thread_local_id": str(thread_id), "reply": "继续核对内层导数"}

    monkeypatch.setattr(tutor_turns, "_start_tutor_runtime", start_runtime)
    monkeypatch.setattr(tutor_turns, "run_tutor_turn", run_turn)
    for _ in range(2):
        submitted = await client.post(path, headers=owner, json=body)
        assert submitted.status_code == 202, submitted.text
        assert submitted.json() == {"turn_id": str(turn_id)}
    pending = await client.get(path, headers=owner)
    assert pending.status_code == 200 and pending.json() == {"status": "pending"}
    mismatch = await client.post(path, headers=owner, json={**body, "message": "另一个答案"})
    assert mismatch.status_code == 409
    assert (await client.get(path, headers=other)).status_code == 404
    assert calls == []

    await tutor_worker.async_run()

    assert calls == [(thread_id, turn_id.hex)]
    assert (await client.post(path, headers=owner, json=body)).status_code == 202
    result = await client.get(path, headers=owner)
    assert result.status_code == 200
    assert result.json()["status"] == "completed"
    assert result.json()["result"]["reply"] == "继续核对内层导数"
    assert calls == [(thread_id, turn_id.hex)]


async def test_tutor_session_distinguishes_active_writer_from_interrupted_checkpoint(client):
    headers = await _login(client)
    owner = uuid.UUID((await client.get("/api/auth/me", headers=headers)).json()["id"])
    local_id = str(uuid.uuid4())
    thread = HarnessRuntime.thread_id("tutor", str(owner), local_id)
    messages = [{"role": "user", "content": "我使用链式法则"}]
    async with tenant_session(owner) as session:
        session.add(HarnessSession(
            thread_id=thread, tenant_id=owner, user_id=owner, kind="tutor", status="running",
            state={"problem": "求复合函数的导数", "messages": messages},
        ))

    path = f"/api/tutor/{local_id}"
    async with tenant_session(owner) as writer:
        await writer.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:id, 0))"), {"id": thread},
        )
        active = await client.get(path, headers=headers)
        assert active.status_code == 200, active.text
        assert active.json()["pending"] and not active.json()["interrupted"]

    lost_writer = await client.get(path, headers=headers)
    assert lost_writer.status_code == 200, lost_writer.text
    assert lost_writer.json()["interrupted"] and not lost_writer.json()["pending"]
    assert lost_writer.json()["messages"] == messages


async def test_tutor_service_rejects_unknown_draft_for_http_and_worker(client, tutor_worker):
    headers = await _login(client)
    body = {
        "thread_local_id": str(uuid.uuid4()),
        "tutor_draft_id": str(uuid.uuid4()),
        "problem": "求复合函数的导数",
        "message": "我使用链式法则",
    }
    direct = await client.post("/api/tutor", headers=headers, json=body)
    assert direct.status_code == 404 and direct.json()["code"] == "TUTOR_DRAFT_NOT_FOUND"
    path = f"/api/tutor/turns/{uuid.uuid4()}"
    assert (await client.post(path, headers=headers, json=body)).status_code == 202

    await tutor_worker.async_run()

    background = await client.get(path, headers=headers)
    assert background.status_code == 200, background.text
    assert background.json() == {
        "status": "failed", "code": "TUTOR_DRAFT_NOT_FOUND", "http_status": 404,
    }
