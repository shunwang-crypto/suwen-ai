"""S1: controlled interleavings against isolated PostgreSQL and Redis."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from eduagents_api.db import plain_session, tenant_session
from eduagents_api.models import Org, OrgMember, PasswordResetToken, RefreshToken, User
from eduagents_api.security import new_password_reset_token
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import requires_services

pytestmark = requires_services


async def account(client):
    email = f"final-security-{uuid.uuid4().hex}@test.eduagents.cn"
    response = await client.post("/api/auth/register", json={"email": email, "password": "pass-12345"})
    assert response.status_code == 201, response.text
    identity = uuid.UUID(response.json()["id"])
    response = await client.post("/api/auth/login", json={"email": email, "password": "pass-12345"})
    assert response.status_code == 200, response.text
    return identity, {"Authorization": f"Bearer {response.json()['access_token']}"}, client.cookies.get("edu_refresh")


def synchronize_unlocked_reads(monkeypatch, table):
    original = AsyncSession.scalar
    arrived = 0
    ready = asyncio.Event()

    async def scalar(self, statement, *args, **kwargs):
        nonlocal arrived
        result = await original(self, statement, *args, **kwargs)
        if f"FROM {table}" in str(statement) and getattr(statement, "_for_update_arg", None) is None and arrived < 2:
            arrived += 1
            if arrived == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), 5)
        return result

    monkeypatch.setattr(AsyncSession, "scalar", scalar)


async def test_refresh_consumes_once_and_does_not_issue_two_successors(client, monkeypatch):
    _, _, raw = await account(client)
    synchronize_unlocked_reads(monkeypatch, "refresh_tokens")
    responses = await asyncio.gather(*(client.post("/api/auth/refresh", headers={"Cookie": f"edu_refresh={raw}"}) for _ in range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert next(response for response in responses if response.status_code == 409).json()["code"] == "REFRESH_ALREADY_ROTATED"


async def reset_source(identity):
    raw, hashed = new_password_reset_token()
    async with plain_session() as session:
        await session.execute(text("SELECT set_config('app.billing_service','true',true)"))
        session.add(PasswordResetToken(user_id=identity, token_hash=hashed, expires_at=datetime.now(UTC) + timedelta(minutes=5)))
    return raw


async def test_reset_token_is_consumed_once_under_concurrent_password_changes(client, monkeypatch):
    identity, _, _ = await account(client)
    raw = await reset_source(identity)
    synchronize_unlocked_reads(monkeypatch, "password_reset_tokens")
    responses = await asyncio.gather(*(client.post("/api/auth/reset", json={"token": raw, "new_password": password})
                                      for password in ("new-pass-one", "new-pass-two")))
    assert sorted(response.status_code for response in responses) == [204, 400]


async def test_password_reset_revokes_previously_issued_access_token(client):
    identity, headers, _ = await account(client)
    response = await client.post("/api/auth/reset", json={"token": await reset_source(identity), "new_password": "new-pass-one"})
    assert response.status_code == 204
    response = await client.get("/api/auth/me", headers=headers)
    assert response.status_code == 401 and response.json()["code"] == "TOKEN_REVOKED"


async def test_org_mutations_wait_for_the_org_lock_and_keep_a_last_admin(client):
    owner, owner_headers, _ = await account(client)
    response = await client.post("/api/orgs", headers=owner_headers, json={"name": "Concurrent org"})
    org = uuid.UUID(response.json()["id"])
    invite = response.json()["invite_code"]
    second, second_headers, _ = await account(client)
    third, third_headers, _ = await account(client)
    for headers in (second_headers, third_headers):
        response = await client.post("/api/orgs/join", headers=headers, json={"invite_code": invite})
        assert response.status_code == 200, response.text
    async with tenant_session(owner, org_ids=(str(org),), is_admin=True) as session:
        member = await session.get(OrgMember, (org, second))
        member.role = "admin"
    tasks = []
    try:
        async with tenant_session(owner, org_ids=(str(org),), is_admin=True) as session:
            await session.get(Org, org, with_for_update=True)
            tasks = [asyncio.create_task(client.post(f"/api/orgs/{org}/leave", headers=headers))
                     for headers in (owner_headers, second_headers)]
            await asyncio.sleep(0.08)
            assert all(not task.done() for task in tasks), "Membership mutations must honor the same org lock"
        responses = await asyncio.gather(*tasks)
        assert sorted(response.status_code for response in responses) == [204, 400]
        async with tenant_session(owner, org_ids=(str(org),), is_admin=True) as session:
            assert len((await session.scalars(select(OrgMember).where(OrgMember.org_id == org, OrgMember.role == "admin"))).all()) == 1
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_current_role_overrides_stale_privileged_jwt_claim(client):
    identity, _, _ = await account(client)
    async with plain_session() as session:
        user = await session.get(User, identity)
        user.role = "admin"
        email = user.email
    response = await client.post("/api/auth/login", json={"email": email, "password": "pass-12345"})
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    async with plain_session() as session:
        (await session.get(User, identity)).role = "student"
    response = await client.get("/api/admin/runtime-metrics", headers=headers)
    assert response.status_code == 403


async def test_removed_membership_cannot_be_reintroduced_from_the_redis_cache(client):
    owner, headers, _ = await account(client)
    response = await client.post("/api/orgs", headers=headers, json={"name": "Scope org"})
    org = uuid.UUID(response.json()["id"])
    response = await client.post(f"/api/orgs/{org}/kb", headers=headers, json={"name": "Shared course"})
    assert response.status_code == 201, response.text
    kb = response.json()["id"]
    assert kb in {item["id"] for item in (await client.get("/api/kb", headers=headers)).json()}
    await client._transport.app.state.redis.setex(f"orgs:{owner}", 60, json.dumps([[str(org), "admin"]]))
    async with tenant_session(owner, is_admin=True) as session:
        await session.delete(await session.get(OrgMember, (org, owner)))
    assert kb not in {item["id"] for item in (await client.get("/api/kb", headers=headers)).json()}


async def test_account_deletion_keeps_the_last_admin_when_other_members_remain(client):
    owner, headers, _ = await account(client)
    response = await client.post("/api/orgs", headers=headers, json={"name": "Retained organization"})
    invite = response.json()["invite_code"]
    _, member_headers, _ = await account(client)
    assert (await client.post("/api/orgs/join", headers=member_headers, json={"invite_code": invite})).status_code == 200
    response = await client.request("DELETE", "/api/account", headers=headers, json={"password": "pass-12345"})
    assert response.status_code == 409 and response.json()["code"] == "LAST_ADMIN"
    async with plain_session() as session:
        assert await session.get(User, owner) is not None


async def test_account_deletion_cancels_real_native_sdk_and_rejects_old_checkpoint(client):
    from eduagents_core.gateway.base import GatewayError

    from ..unit.test_native_agent_tasks import ScriptedModel
    from .test_memory_context import payload, runtime_for

    owner, headers, _ = await account(client)
    started, cancelled = asyncio.Event(), asyncio.Event()

    class Blocked(ScriptedModel):
        async def chat(self, request):
            self.requests.append(request)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    runtime = await runtime_for(client, None, Blocked([]))
    thread = runtime.thread_id("qa", str(owner), str(uuid.uuid4()))
    task = asyncio.create_task(runtime.run_task("qa", thread, payload(str(owner))))
    try:
        await asyncio.wait_for(started.wait(), 10)
        record = await runtime.load_task(thread)
        response = await asyncio.wait_for(client.request("DELETE", "/api/account", headers=headers,
                                                         json={"password": "pass-12345"}), 3)
        assert response.status_code == 204, response.text
        await asyncio.wait_for(cancelled.wait(), 3)
        with pytest.raises(GatewayError):
            await asyncio.wait_for(task, 10)
        with pytest.raises(GatewayError):
            await runtime._store.save(thread, record)
        from eduagents_api.models import HarnessSession
        async with tenant_session(owner) as session:
            assert await session.get(HarnessSession, thread) is None
        missing = await runtime.load_task(thread)
        assert not missing.state and not missing.native_archive
    finally:
        await runtime.stop()
        await asyncio.gather(task, return_exceptions=True)


async def test_export_written_after_account_deletion_is_cleaned_and_not_published(client, monkeypatch):
    from eduagents_core import storage as storage_module
    from eduagents_worker.export import export_user_data

    owner, headers, _ = await account(client)
    written, released = asyncio.Event(), asyncio.Event()
    real = client._transport.app.state.storage
    paths = []

    class ControlledStorage:
        async def save_file(self, path, source):
            paths.append(path)
            await real.save_file(path, source)
            written.set()
            await released.wait()

        async def delete_prefix(self, path):
            await real.delete_prefix(path)

        async def load(self, path):
            return await real.load(path)

    monkeypatch.setattr(storage_module, "create_storage", lambda _settings: ControlledStorage())
    task = asyncio.create_task(export_user_data({"redis": client._transport.app.state.redis}, str(owner)))
    try:
        await asyncio.wait_for(written.wait(), 5)
        assert (await client.request("DELETE", "/api/account", headers=headers,
                                     json={"password": "pass-12345"})).status_code == 204
        released.set()
        with pytest.raises(RuntimeError, match="EXPORT_ACCOUNT_INACTIVE"):
            await task
        with pytest.raises(FileNotFoundError):
            await real.load(paths[0])
        assert await client._transport.app.state.redis.get(f"export:{owner}") is None
    finally:
        released.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_refresh_successor_failure_rolls_back_old_token_consumption(client, monkeypatch):
    from eduagents_api.routers import auth
    from eduagents_api.security import hash_refresh_token

    owner, _, raw = await account(client)
    original = auth._issue_refresh

    async def failed(*args, **kwargs):
        await original(*args, **kwargs)
        raise ConnectionError("controlled failure after successor insertion")

    with monkeypatch.context() as fault:
        fault.setattr(auth, "_issue_refresh", failed)
        assert (await client.post("/api/auth/refresh", headers={"Cookie": f"edu_refresh={raw}"})).status_code == 500
    async with plain_session() as session:
        old = await session.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(raw)))
        assert not old.revoked and old.revoked_at is None
        assert len((await session.scalars(select(RefreshToken).where(RefreshToken.user_id == owner))).all()) == 1
    assert (await client.post("/api/auth/refresh", headers={"Cookie": f"edu_refresh={raw}"})).status_code == 200


async def test_refresh_and_password_reset_share_the_user_lock(client):
    from eduagents_api.auth_lifecycle import lock_auth_user

    owner, headers, raw = await account(client)
    reset = await reset_source(owner)
    tasks = []
    try:
        async with plain_session() as session:
            await lock_auth_user(session, owner)
            tasks = [asyncio.create_task(client.post("/api/auth/refresh", headers={"Cookie": f"edu_refresh={raw}"})),
                     asyncio.create_task(client.post("/api/auth/reset", json={"token": reset, "new_password": "new-pass-one"}))]
            await asyncio.sleep(0.08)
            assert all(not task.done() for task in tasks)
        refresh, reset_response = await asyncio.gather(*tasks)
        assert reset_response.status_code == 204 and refresh.status_code in {200, 401}
        assert (await client.get("/api/auth/me", headers=headers)).status_code == 401
        if refresh.status_code == 200:
            assert (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {refresh.json()['access_token']}"})).status_code == 401
        async with plain_session() as session:
            assert not (await session.scalars(select(RefreshToken).where(RefreshToken.user_id == owner,
                                                                        RefreshToken.revoked.is_(False)))).all()
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_logout_revokes_a_competing_refresh_successor_and_preserves_other_logins(client):
    from eduagents_api.auth_lifecycle import lock_auth_user
    from eduagents_api.security import hash_refresh_token

    owner, headers, raw = await account(client)
    async with plain_session() as session:
        email = (await session.get(User, owner)).email
    second = await client.post("/api/auth/login", json={"email": email, "password": "pass-12345"})
    unrelated = second.cookies.get("edu_refresh")
    tasks = []
    try:
        async with plain_session() as session:
            await lock_auth_user(session, owner)
            tasks = [asyncio.create_task(client.post("/api/auth/refresh", headers={"Cookie": f"edu_refresh={raw}"})),
                     asyncio.create_task(client.post("/api/auth/logout", headers={**headers, "Cookie": f"edu_refresh={raw}"}))]
            await asyncio.sleep(0.08)
            assert all(not task.done() for task in tasks)
        refresh, logout = await asyncio.gather(*tasks)
        assert logout.status_code == 204 and refresh.status_code in {200, 401}
        async with plain_session() as session:
            other = await session.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(unrelated)))
            assert not other.revoked
            if refresh.status_code == 200:
                successor = refresh.cookies.get("edu_refresh")
                changed = await session.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(successor)))
                assert changed.revoked and changed.revocation_reason == "logout"
        assert (await client.post("/api/auth/refresh", headers={"Cookie": f"edu_refresh={unrelated}"})).status_code == 200
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)
