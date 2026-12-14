"""Real local provider transport, Redis and PostgreSQL; no paid services."""

import asyncio
import uuid

import pytest
from aiohttp import web
from eduagents_api.budget import RedisBudgetGuard, budget_key
from eduagents_api.usage import persist_usage
from eduagents_core.config import Settings
from eduagents_core.gateway import ChatMessage, ChatRequest, OpenAIGateway

from .conftest import requires_services

pytestmark = requires_services


async def test_cancel_after_request_was_received_keeps_unknown_reservation(client):
    response = await client.post("/api/auth/register", json={"email": f"billing-{uuid.uuid4().hex}@test.eduagents.cn", "password": "StrongPass123!"})
    assert response.status_code == 201
    user = response.json()["id"]
    started, release = asyncio.Event(), asyncio.Event()

    async def provider(request):
        await request.json()
        started.set()
        await release.wait()
        return web.json_response({"id": "controlled", "object": "chat.completion", "created": 0,
            "model": "test", "choices": [{"index": 0, "message": {"role": "assistant", "content": "controlled"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}})

    app = web.Application()
    app.router.add_post("/v1/chat/completions", provider)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    settings = Settings(_env_file=None, gateway_mode="live", standard_api_key="test-only",
        standard_base_url=f"http://127.0.0.1:{port}/v1", standard_model="test",
        gateway_max_retries=1, gateway_replay_fallback_stub=False,
        gateway_model_capabilities={"test": {"context_window":1000000,"max_output_tokens":4096,"default_output_tokens":1024}})
    redis = client._transport.app.state.redis
    guard = RedisBudgetGuard(redis, settings)
    gateway = OpenAIGateway(settings, budget_guard=guard, usage_sink=persist_usage)
    request = ChatRequest((ChatMessage("user", "controlled data"),), tenant_id=user, user_id=user,
                          request_id=uuid.uuid4().hex, max_tokens=16, allow_tier_fallback=False)
    task = asyncio.create_task(gateway.chat(request))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        key = budget_key(user, await guard._now_cn())
        assert float(await redis.get(key)) == 20, "A sent request with unknown usage must not be fully refunded"
        from eduagents_api.db import tenant_session
        from eduagents_api.models import UsageLog, WalletLedger
        from sqlalchemy import select

        async with tenant_session(user) as session:
            row = await session.scalar(select(UsageLog))
            assert row.usage_status == "unknown" and row.mode == "usage_unknown"
            assert row.cost_cny == row.platform_billed_cost_cny == 0
            assert (await session.scalars(select(WalletLedger).where(WalletLedger.kind == "consume"))).all() == []
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()
        for model in [*gateway._clients.values(), *gateway._candidate_clients.values()]:
            await model.close()


@pytest.mark.parametrize("failure", ["retry", "pg_failure", "pg_response_loss", "redis_failure"])
async def test_each_attempt_has_durable_id_and_recovery_charges_known_usage_once(client, monkeypatch, failure):
    from decimal import Decimal

    from eduagents_api.budget import replay_budget_usage
    from eduagents_api.db import tenant_session
    from eduagents_api.models import UsageLog, WalletAccount, WalletLedger
    from sqlalchemy import select

    response = await client.post("/api/auth/register", json={"email": f"settlement-{uuid.uuid4().hex}@test.eduagents.cn", "password": "StrongPass123!"})
    user = response.json()["id"]
    calls = 0
    async def provider(request):
        nonlocal calls
        calls += 1
        await request.json()
        if calls == 1 and failure == "retry":
            return web.json_response({"error": {"message": "controlled server failure", "type": "server_error"}}, status=500)
        return web.json_response({"id": "controlled", "object": "chat.completion", "created": 0, "model": "test",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "result"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}})
    app = web.Application()
    app.router.add_post("/v1/chat/completions", provider)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    settings = Settings(_env_file=None, gateway_mode="live", standard_api_key="test-only", standard_model="test",
        standard_base_url=f"http://127.0.0.1:{port}/v1", standard_input_price_per_m=10000, standard_output_price_per_m=20000,
        gateway_max_retries=2, gateway_retry_jitter_seconds=0, gateway_replay_fallback_stub=False,
        gateway_model_capabilities={"test": {"context_window":1000000,"max_output_tokens":4096,"default_output_tokens":1024}})
    redis = client._transport.app.state.redis
    guard = RedisBudgetGuard(redis, settings)
    missed = False
    async def sink(event):
        nonlocal missed
        if event.usage_status == "actual" and not missed and failure in {"pg_failure", "pg_response_loss"}:
            missed = True
            if failure == "pg_failure":
                return False
            assert await persist_usage(event)
            raise RuntimeError("controlled lost PG acknowledgement")
        return await persist_usage(event)
    original_eval = redis.eval
    if failure == "redis_failure":
        async def failing_eval(script, *args):
            nonlocal missed
            if "'status', 'settled'" in script and not missed:
                missed = True
                raise ConnectionError("controlled Redis settlement failure")
            return await original_eval(script, *args)
        monkeypatch.setattr(redis, "eval", failing_eval)
    gateway = OpenAIGateway(settings, budget_guard=guard, usage_sink=sink)
    request = ChatRequest((ChatMessage("user", "controlled data"),), tenant_id=user, user_id=user,
        request_id=uuid.uuid4().hex, max_tokens=16, allow_tier_fallback=False)
    try:
        result = await gateway.chat(request)
        assert result.text == "result" and len(result.provider_attempts) == calls
        assert len({item["id"] for item in result.provider_attempts}) == calls
        await replay_budget_usage({"redis": redis, "settings": settings})
        await replay_budget_usage({"redis": redis, "settings": settings})
        async with tenant_session(user) as session:
            rows = (await session.scalars(select(UsageLog).order_by(UsageLog.provider_attempt_number))).all()
            charges = (await session.scalars(select(WalletLedger).where(WalletLedger.kind == "consume"))).all()
            balance = await session.scalar(select(WalletAccount.balance))
        assert len(rows) == calls and sum(row.usage_status == "actual" for row in rows) == 1
        if failure == "retry":
            assert rows[0].usage_status == "unknown" and rows[0].cost_cny == 0
        assert len(charges) == 1 and charges[0].delta == Decimal("-0.1200")
        assert balance == Decimal("9.8800")
        assert charges[0].ref == f"attempt:{next(row.id.hex for row in rows if row.usage_status == 'actual')}"
        key = budget_key(user, await guard._now_cn())
        assert float(await redis.get(key)) == (60 if failure == "retry" else 40)
        assert all(value is None for value in await redis.hmget("budget:usage:outbox", [item["id"] for item in result.provider_attempts]))
        # Other tenants may have unresolved outbox entries; do not erase or claim them.
    finally:
        await runner.cleanup()
        for model in [*gateway._clients.values(), *gateway._candidate_clients.values()]:
            await model.close()


async def test_budget_admin_exemption_uses_current_role_and_status(client):
    from eduagents_api.budget import _lookup_is_admin
    from eduagents_api.db import plain_session
    from eduagents_api.models import User

    response = await client.post("/api/auth/register", json={"email": f"role-{uuid.uuid4().hex}@test.eduagents.cn", "password": "StrongPass123!"})
    user = uuid.UUID(response.json()["id"])
    async with plain_session() as session:
        row = await session.get(User, user)
        row.role = "admin"
    assert await _lookup_is_admin(str(user))
    async with plain_session() as session:
        row = await session.get(User, user)
        row.role = "student"
    assert not await _lookup_is_admin(str(user))
    async with plain_session() as session:
        row = await session.get(User, user)
        row.role, row.status = "admin", "disabled"
    assert not await _lookup_is_admin(str(user))


async def test_soft_wallet_allows_inflight_overdraft_then_blocks_next_request(client):
    from decimal import Decimal

    from eduagents_api.db import tenant_session
    from eduagents_api.models import WalletAccount, WalletLedger
    from eduagents_api.wallet import create_billing_guard
    from eduagents_core.gateway import BudgetExceeded
    from sqlalchemy import select, text

    response = await client.post("/api/auth/register", json={"email": f"overdraft-{uuid.uuid4().hex}@test.eduagents.cn", "password": "StrongPass123!"})
    user = response.json()["id"]
    async with tenant_session(user) as session:
        await session.execute(text("SELECT set_config('app.billing_service','true',true)"))
        row = await session.scalar(select(WalletAccount).where(WalletAccount.user_id == uuid.UUID(user)))
        row.balance = Decimal("0.0100")
    both, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async def provider(request):
        nonlocal calls
        await request.json()
        calls += 1
        if calls == 2:
            both.set()
        await release.wait()
        return web.json_response({"id":"controlled","object":"chat.completion","created":0,"model":"test",
            "choices":[{"index":0,"message":{"role":"assistant","content":"result"},"finish_reason":"stop"}],
            "usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}})
    app = web.Application()
    app.router.add_post("/v1/chat/completions", provider)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    settings = Settings(_env_file=None, gateway_mode="live", standard_api_key="test-only", standard_model="test",
        standard_base_url=f"http://127.0.0.1:{port}/v1", standard_input_price_per_m=10000, standard_output_price_per_m=20000,
        gateway_max_retries=1, gateway_replay_fallback_stub=False,
        gateway_model_capabilities={"test":{"context_window":1000000,"max_output_tokens":4096,"default_output_tokens":1024}})
    gateway = OpenAIGateway(settings, usage_sink=persist_usage, budget_guard=create_billing_guard(client._transport.app.state.redis, settings))
    request = ChatRequest((ChatMessage("user","controlled"),), tenant_id=user, user_id=user,
                          request_id=uuid.uuid4().hex, max_tokens=16, allow_tier_fallback=False)
    tasks = [asyncio.create_task(gateway.chat(request)) for _ in range(2)]
    try:
        await asyncio.wait_for(both.wait(), 3)
        release.set()
        assert all(result.text == "result" for result in await asyncio.gather(*tasks))
        async with tenant_session(user) as session:
            balance = await session.scalar(select(WalletAccount.balance))
            rows = (await session.scalars(select(WalletLedger).where(WalletLedger.kind == "consume"))).all()
        assert balance == Decimal("-0.2300") and len(rows) == 2
        with pytest.raises(BudgetExceeded):
            await gateway.chat(request)
        assert calls == 2
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runner.cleanup()
        for model in [*gateway._clients.values(), *gateway._candidate_clients.values()]:
            await model.close()


async def test_no_durable_recorder_blocks_a_paid_attempt_before_transport(client):
    from eduagents_core.gateway import GatewayError

    calls = 0
    async def provider(request):
        nonlocal calls
        calls += 1
        return web.json_response({})
    app = web.Application()
    app.router.add_post("/v1/chat/completions", provider)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    class FailedGuard:
        async def reserve(self, *args, **kwargs):
            raise ConnectionError("controlled Redis outage")
        async def settle(self, *args, **kwargs):
            raise ConnectionError("controlled Redis outage")
    async def failed_sink(event):
        return False
    settings = Settings(_env_file=None, gateway_mode="live", standard_api_key="test-only", standard_model="test",
        standard_base_url=f"http://127.0.0.1:{port}/v1", gateway_max_retries=1, gateway_replay_fallback_stub=False,
        gateway_model_capabilities={"test":{"context_window":1000000,"max_output_tokens":4096,"default_output_tokens":1024}})
    gateway = OpenAIGateway(settings, usage_sink=failed_sink, budget_guard=FailedGuard())
    try:
        with pytest.raises(GatewayError, match="BILLING_UNAVAILABLE"):
            await gateway.chat(ChatRequest((ChatMessage("user","controlled"),), user_id=str(uuid.uuid4()),
                tenant_id=str(uuid.uuid4()), max_tokens=16, allow_tier_fallback=False))
        assert calls == 0
    finally:
        await runner.cleanup()
        for model in gateway._clients.values():
            await model.close()


async def test_stream_without_usage_retains_unknown_cost(client):
    from eduagents_api.db import tenant_session
    from eduagents_api.models import UsageLog
    from eduagents_core.gateway import ChatResult
    from sqlalchemy import select

    response = await client.post("/api/auth/register", json={"email": f"stream-{uuid.uuid4().hex}@test.eduagents.cn", "password": "StrongPass123!"})
    user = response.json()["id"]
    async def provider(request):
        response = web.StreamResponse(headers={"Content-Type":"text/event-stream"})
        await response.prepare(request)
        await response.write(b'data: {"id":"controlled","object":"chat.completion.chunk","created":0,"model":"test","choices":[{"index":0,"delta":{"content":"one"},"finish_reason":null}]}\n\n')
        await response.write(b'data: [DONE]\n\n')
        await response.write_eof()
        return response
    app = web.Application()
    app.router.add_post("/v1/chat/completions", provider)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    settings = Settings(_env_file=None, gateway_mode="live", standard_api_key="test-only", standard_model="test",
        standard_base_url=f"http://127.0.0.1:{port}/v1", gateway_max_retries=1, gateway_replay_fallback_stub=False,
        gateway_model_capabilities={"test":{"context_window":1000000,"max_output_tokens":4096,"default_output_tokens":1024}})
    redis = client._transport.app.state.redis
    guard = RedisBudgetGuard(redis, settings)
    gateway = OpenAIGateway(settings, usage_sink=persist_usage, budget_guard=guard)
    try:
        chunks = [chunk async for chunk in gateway.stream_chat(ChatRequest((ChatMessage("user","controlled"),),
            user_id=user, tenant_id=user, request_id=uuid.uuid4().hex, max_tokens=16, allow_tier_fallback=False))]
        result = next(chunk for chunk in chunks if isinstance(chunk, ChatResult))
        assert result.text == "one" and result.usage_status == "unknown"
        assert float(await redis.get(budget_key(user, await guard._now_cn()))) == 20
        async with tenant_session(user) as session:
            row = await session.scalar(select(UsageLog))
            assert row.usage_status == "unknown" and row.cost_cny == 0
    finally:
        await runner.cleanup()
        for model in gateway._clients.values():
            await model.close()


async def test_deleted_account_cannot_start_a_new_provider_attempt_or_revive_usage(client):
    from eduagents_api.db import plain_session, tenant_session
    from eduagents_api.models import UsageLog, User
    from eduagents_core.gateway import GatewayError
    from sqlalchemy import func, select

    response = await client.post("/api/auth/register", json={"email":f"erased-{uuid.uuid4().hex}@test.eduagents.cn","password":"StrongPass123!"})
    user = response.json()["id"]
    async with plain_session() as session:
        row = await session.get(User, uuid.UUID(user))
        await session.delete(row)
    calls = 0
    async def provider(request):
        nonlocal calls
        calls += 1
        return web.json_response({})
    app = web.Application()
    app.router.add_post("/v1/chat/completions", provider)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    settings = Settings(_env_file=None, gateway_mode="live", standard_api_key="test-only", standard_model="test",
        standard_base_url=f"http://127.0.0.1:{port}/v1", gateway_max_retries=1, gateway_replay_fallback_stub=False,
        gateway_model_capabilities={"test":{"context_window":1000000,"max_output_tokens":4096,"default_output_tokens":1024}})
    guard = RedisBudgetGuard(client._transport.app.state.redis, settings)
    gateway = OpenAIGateway(settings, budget_guard=guard, usage_sink=persist_usage)
    try:
        with pytest.raises(GatewayError, match="ACCOUNT_DISABLED"):
            await gateway.chat(ChatRequest((ChatMessage("user","controlled"),), user_id=user, tenant_id=user,
                request_id=uuid.uuid4().hex, max_tokens=16, allow_tier_fallback=False))
        assert calls == 0
        async with tenant_session(user) as session:
            assert await session.scalar(select(func.count()).select_from(UsageLog)) == 0
    finally:
        await runner.cleanup()
        for model in gateway._clients.values():
            await model.close()
