"""Real PostgreSQL publication ordering and replay after confirmation."""

import uuid

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.deps import AuthContext
from eduagents_api.harness_runtime import HarnessRuntime
from eduagents_api.models import Plan
from eduagents_api.routers import threads
from eduagents_api.services import finalize_plan
from eduagents_core.config import get_settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.gateway import OpenAIGateway
from sqlalchemy import select

from .conftest import requires_services
from .test_harness_recovery import _event

pytestmark = requires_services


async def account(client):
    credentials = {"email": f"plan-order-{uuid.uuid4().hex[:12]}@test.eduagents.cn", "password": "pass-12345"}
    response = await client.post("/api/auth/register", json=credentials)
    assert response.status_code == 201
    owner = uuid.UUID(response.json()["id"])
    response = await client.post("/api/auth/login", json=credentials)
    return owner, {"Authorization": f"Bearer {response.json()['access_token']}"}


async def draft(client, headers, goal):
    return _event(await client.post("/api/plans", headers=headers, json={
        "goal": goal, "plan_mode": "goal_only", "total_days": 1, "budget_hours_per_day": 1,
    }), "interrupt")


async def test_late_retry_of_an_older_confirmation_cannot_replace_the_latest_confirmed_plan(client, monkeypatch):
    owner, headers = await account(client)
    settings = get_settings().model_copy(update={"plan_generation_mode": "guided"})
    gateway = OpenAIGateway(settings)
    app = client._transport.app
    original = app.state.harness
    runtime = HarnessRuntime(settings, EducationDeps(settings=settings, gateway=gateway))
    await runtime.start()
    failed_id = None
    fail_once = True

    async def fail_old_once(ctx, local_id, state):
        nonlocal fail_once
        if local_id == failed_id and fail_once:
            fail_once = False
            raise ConnectionError("injected before publication transaction")
        return await finalize_plan(ctx, local_id, state)

    monkeypatch.setattr(threads, "finalize_plan", fail_old_once)
    try:
        app.state.harness = runtime
        first = await draft(client, headers, "练习单位换算")
        failed_id = first["thread_id"].rsplit(":", 1)[-1]
        response = await client.post(first["resume_url"], headers=headers, json={"value": {"approved": True}})
        assert _event(response, "error")["code"] == "PLAN_SAVE_FAILED"
        second = await draft(client, headers, "练习分数换算")
        response = await client.post(second["resume_url"], headers=headers, json={"value": {"approved": True}})
        latest = _event(response, "done")["result"]["plan_id"]
        response = await client.post(first["resume_url"], headers=headers, json={"value": {"approved": True}})
        async with tenant_session(owner) as session:
            active = await session.scalar(select(Plan.id).where(Plan.user_id == owner, Plan.status == "active"))
        assert str(active) == latest, "delayed publication must not replace a newer confirmation"
        assert _event(response, "error")["code"] == "PLAN_CONFIRMATION_SUPERSEDED"
    finally:
        app.state.harness = original
        await runtime.stop()


def approved(goal="确认的计划"):
    return {"goal": goal, "plan_mode": "goal_only", "budget_hours_per_day": 1,
            "plan": {"stages": [{"name": "学习", "days": [{"day": 1, "tasks": [{
                "task_id": str(uuid.uuid4()), "title": "写出单位换算的步骤", "minutes": 20,
                "action_type": "practice", "kc_names": ["单位换算"], "status": "pending",
            }]}]}]}}


async def test_transaction_failure_rolls_back_active_replacement_and_outbox_recovers_without_a_client(client, monkeypatch):
    from datetime import UTC, datetime

    from eduagents_api import services
    from eduagents_api.models import PlanPublicationIntent
    from eduagents_worker.plan_publication import reconcile_plan_publications

    owner, _headers = await account(client)
    ctx = AuthContext(owner, owner, "student", "test")
    old_id, new_id = str(uuid.uuid4()), str(uuid.uuid4())
    await finalize_plan(ctx, old_id, approved("原来的正式计划"))
    state = approved("新确认计划")
    collect = services.collect_plan_concepts

    def fail_after_insert(*_args):
        raise ConnectionError("injected after insert/flush inside plan transaction")

    with monkeypatch.context() as patch:
        patch.setattr(services, "collect_plan_concepts", fail_after_insert)
        with pytest.raises(ConnectionError):
            await finalize_plan(ctx, new_id, state)
    async with tenant_session(owner) as session:
        assert await session.get(Plan, uuid.UUID(new_id)) is None
        assert (await session.get(Plan, uuid.UUID(old_id))).status == "active"
        intent = await session.get(PlanPublicationIntent, uuid.UUID(new_id))
        assert intent.status == "pending" and intent.attempts == 1 and intent.state_json["plan"]
        intent.next_attempt_at = datetime.now(UTC)
    result = await reconcile_plan_publications({})
    assert result["published"] == 1
    async with tenant_session(owner) as session:
        assert (await session.get(Plan, uuid.UUID(new_id))).status == "active"
        assert (await session.get(Plan, uuid.UUID(old_id))).status == "archived"
        intent = await session.get(PlanPublicationIntent, uuid.UUID(new_id))
        assert intent.status == "published" and intent.state_json == {}
    assert services.collect_plan_concepts is collect


async def test_committed_result_survives_response_loss_and_duplicate_publication(client):
    from eduagents_api.models import PlanPublicationHead, PlanPublicationIntent

    owner, _headers = await account(client)
    ctx = AuthContext(owner, owner, "student", "test")
    identity, state = str(uuid.uuid4()), approved()
    first = await finalize_plan(ctx, identity, state)
    # Simulate loss after the transaction committed: the client never sees first.
    replay = await finalize_plan(ctx, identity, state)
    assert replay == first
    async with tenant_session(owner) as session:
        assert (await session.get(PlanPublicationHead, owner)).generation == 1
        assert (await session.get(PlanPublicationIntent, uuid.UUID(identity))).status == "published"
        assert len((await session.scalars(select(Plan).where(Plan.user_id == owner))).all()) == 1


async def test_archived_or_deleted_plan_is_never_reactivated_by_old_confirmation(client):
    from fastapi import HTTPException

    owner, headers = await account(client)
    ctx = AuthContext(owner, owner, "student", "test")
    old_id, next_id = str(uuid.uuid4()), str(uuid.uuid4())
    old_state = approved()
    await finalize_plan(ctx, old_id, old_state)
    assert (await client.post(f"/api/plans/{old_id}/archive", headers=headers)).status_code == 200
    await finalize_plan(ctx, next_id, approved("现在的计划"))
    await finalize_plan(ctx, old_id, old_state)
    async with tenant_session(owner) as session:
        old = await session.get(Plan, uuid.UUID(old_id))
        assert old.status == "archived"
        await session.delete(old)
    with pytest.raises(HTTPException, match="PLAN_DELETED"):
        await finalize_plan(ctx, old_id, old_state)
    async with tenant_session(owner) as session:
        assert (await session.get(Plan, uuid.UUID(next_id))).status == "active"


async def test_revoked_org_membership_rejects_publication_even_with_a_stale_auth_scope(client):
    from eduagents_api.models import KnowledgeBase, Org, OrgMember, PlanPublicationIntent
    from fastapi import HTTPException

    owner, _headers = await account(client)
    org_id = uuid.uuid4()
    async with tenant_session(owner, is_admin=True) as session:
        org = Org(id=org_id, name="共享课程", invite_code=uuid.uuid4().hex[:8].upper(), created_by=owner)
        session.add(org)
        await session.flush()
        session.add(OrgMember(org_id=org_id, user_id=owner, role="member"))
    async with tenant_session(org_id) as session:
        kb = KnowledgeBase(tenant_id=org_id, owner_type="org", name="共享课程")
        session.add(kb)
        await session.flush()
        course = str(kb.id)
    async with tenant_session(owner) as session:
        await session.delete(await session.get(OrgMember, (org_id, owner)))
    stale_ctx = AuthContext(owner, owner, "student", "test", org_ids=(str(org_id),))
    identity = str(uuid.uuid4())
    state = {**approved(), "plan_mode": "course_bound", "kb_id": course}
    with pytest.raises(HTTPException, match="KB_NOT_FOUND"):
        await finalize_plan(stale_ctx, identity, state)
    async with tenant_session(owner) as session:
        assert await session.get(Plan, uuid.UUID(identity)) is None
        assert (await session.get(PlanPublicationIntent, uuid.UUID(identity))).status == "rejected"


@pytest.mark.parametrize("newer_confirmation", [False, True])
async def test_manual_retry_after_permission_repair_preserves_the_original_confirmation_order(client, newer_confirmation):
    from eduagents_api.models import KnowledgeBase, Org, OrgMember, PlanPublicationHead
    from fastapi import HTTPException

    owner, _headers = await account(client)
    org_id = uuid.uuid4()
    async with tenant_session(owner, is_admin=True) as session:
        session.add(Org(id=org_id, name="恢复权限课程", invite_code=uuid.uuid4().hex[:8].upper(), created_by=owner))
    async with tenant_session(org_id) as session:
        course = KnowledgeBase(tenant_id=org_id, owner_type="org", name="课程")
        session.add(course)
        await session.flush()
        course_id = str(course.id)
    context = AuthContext(owner, owner, "student", "test", org_ids=(str(org_id),))
    identity = str(uuid.uuid4())
    state = {**approved(), "plan_mode": "course_bound", "kb_id": course_id}
    with pytest.raises(HTTPException, match="KB_NOT_FOUND"):
        await finalize_plan(context, identity, state)
    latest_id = None
    if newer_confirmation:
        latest_id = str(uuid.uuid4())
        await finalize_plan(context, latest_id, approved("更新的确认"))
    async with tenant_session(owner) as session:
        session.add(OrgMember(org_id=org_id, user_id=owner, role="member"))
    if newer_confirmation:
        with pytest.raises(HTTPException, match="PLAN_CONFIRMATION_SUPERSEDED"):
            await finalize_plan(context, identity, state)
    else:
        await finalize_plan(context, identity, state)
    async with tenant_session(owner) as session:
        assert str(await session.scalar(select(Plan.id).where(Plan.user_id == owner, Plan.status == "active"))) == (latest_id or identity)
        assert (await session.get(PlanPublicationHead, owner)).generation == (2 if newer_confirmation else 1)


async def test_lost_thread_lock_fences_the_previous_owner_and_preserves_new_task_state(client):
    import asyncio

    import asyncpg
    from eduagents_core.gateway.base import GatewayError
    from sqlalchemy.engine import make_url

    owner, _headers = await account(client)
    settings = get_settings()
    first = HarnessRuntime(settings, EducationDeps(settings, OpenAIGateway(settings)))
    second = HarnessRuntime(settings, EducationDeps(settings, OpenAIGateway(settings)))
    await first.start()
    await second.start()
    thread = first.thread_id("qa", str(owner), str(uuid.uuid4()))
    ready, release = asyncio.Event(), asyncio.Event()
    stale = None

    async def activity():
        nonlocal stale
        async with first._store.lock(thread):
            stale = await first.load_task(thread)
            stale.status = "running"
            stale.state.update(user_id=str(owner), tenant_id=str(owner), value="old")
            await first._store.save(thread, stale)
            ready.set()
            await release.wait()

    task = asyncio.create_task(activity())
    url = make_url(settings.migration_database_url or settings.database_url)
    connection = await asyncpg.connect(user=url.username, password=url.password, host=url.host,
                                      port=url.port or 5432, database=url.database)
    try:
        await asyncio.wait_for(ready.wait(), 5)
        pid = await connection.fetchval("""SELECT l.pid FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid
            WHERE l.locktype='advisory' AND l.granted AND a.datname=current_database()
                AND a.usename='edu_app' LIMIT 1""")
        assert pid
        assert await connection.fetchval("SELECT state FROM pg_stat_activity WHERE pid=$1", pid) != "idle in transaction"
        assert await connection.fetchval("SELECT pg_terminate_backend($1)", pid)
        async with second._store.lock(thread):
            current = await second.load_task(thread)
            assert current.state["_thread_lock_owner"] != stale.state["_thread_lock_owner"]
            current.status = "completed"
            current.pending = {"draft": "new"}
            current.state["value"] = "new"
            await second._store.save(thread, current)
            with pytest.raises(GatewayError, match="HARNESS_THREAD_LOCK_LOST"):
                await first._store.save(thread, stale)
        with pytest.raises(GatewayError, match="HARNESS_THREAD_LOCK_LOST"):
            await asyncio.wait_for(task, 5)
        recovered = await second.load_task(thread)
        assert recovered.state["value"] == "new" and recovered.pending == {"draft": "new"}
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await connection.close()
        await first.stop()
        await second.stop()


async def test_cancelled_thread_lock_releases_the_connection_and_can_be_reacquired(client):
    import asyncio

    from eduagents_core.runtime_resources import metrics

    owner, _headers = await account(client)
    settings = get_settings()
    runtime = HarnessRuntime(settings, EducationDeps(settings, OpenAIGateway(settings)))
    await runtime.start()
    thread = runtime.thread_id("qa", str(owner), str(uuid.uuid4()))
    ready = asyncio.Event()

    async def activity():
        async with runtime._store.lock(thread):
            ready.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(activity())
    try:
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with asyncio.timeout(5), runtime._store.lock(thread):
            assert (await runtime.load_task(thread)).state["_thread_lock_owner"]
        assert metrics.gauges["thread_lock_active"] == metrics.gauges["thread_lock_waiting"] == 0
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.stop()


async def test_expired_publication_claim_cannot_publish_or_overwrite_a_new_claim(client, monkeypatch):
    import asyncio
    from datetime import UTC, datetime, timedelta

    from eduagents_api import services
    from eduagents_api.models import PlanPublicationIntent
    from eduagents_api.plan_publication import prepare_publication
    from fastapi import HTTPException

    owner, _headers = await account(client)
    ctx = AuthContext(owner, owner, "student", "test")
    identity, state = str(uuid.uuid4()), approved()
    await prepare_publication(ctx, identity, state)
    old_token, new_token = uuid.uuid4(), uuid.uuid4()
    async with tenant_session(owner) as session:
        intent = await session.get(PlanPublicationIntent, uuid.UUID(identity))
        intent.claim_token, intent.lease_until = old_token, datetime.now(UTC) - timedelta(seconds=1)
    entered, release = asyncio.Event(), asyncio.Event()
    publish = services._publish_plan

    async def pause_old(ctx, local_id, payload):
        if payload.get("_plan_publication_claim") == str(old_token):
            entered.set()
            await release.wait()
        return await publish(ctx, local_id, payload)

    monkeypatch.setattr(services, "_publish_plan", pause_old)
    stale = asyncio.create_task(finalize_plan(ctx, identity, {**state, "_plan_publication_claim": str(old_token)}))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with tenant_session(owner) as session:
            intent = await session.get(PlanPublicationIntent, uuid.UUID(identity))
            intent.claim_token, intent.lease_until = new_token, datetime.now(UTC) + timedelta(minutes=5)
        release.set()
        with pytest.raises(HTTPException, match="PLAN_PUBLICATION_LEASE_LOST"):
            await stale
        async with tenant_session(owner) as session:
            intent = await session.get(PlanPublicationIntent, uuid.UUID(identity))
            assert intent.status == "pending" and intent.claim_token == new_token
            assert await session.get(Plan, uuid.UUID(identity)) is None
        await finalize_plan(ctx, identity, {**state, "_plan_publication_claim": str(new_token)})
        async with tenant_session(owner) as session:
            assert (await session.get(Plan, uuid.UUID(identity))).status == "active"
    finally:
        release.set()
        await asyncio.gather(stale, return_exceptions=True)


@pytest.mark.parametrize("delete_before_confirmation_commit", [True, False])
async def test_memory_revocation_fences_old_confirmation_but_keeps_a_committed_intent(client, delete_before_confirmation_commit):
    from eduagents_api.learner_memory import LearnerMemoryService
    from eduagents_api.models import (
        HarnessSession,
        KnowledgeBase,
        LearnerInsight,
        PlanPublicationIntent,
    )
    from eduagents_core.gateway.base import GatewayError
    from eduagents_worker.plan_publication import reconcile_plan_publications

    from .test_memory_context import seed_memories

    owner, headers = await account(client)
    memories, _ = await seed_memories(str(owner))
    async with tenant_session(owner) as session:
        course = KnowledgeBase(tenant_id=owner, name="单位换算课程")
        session.add(course)
        await session.flush()
        course_id = str(course.id)
        (await session.get(LearnerInsight, uuid.UUID(memories[0]))).kb_id = course.id
    settings = get_settings()
    gateway = OpenAIGateway(settings)
    calls = []

    async def forbid_model(request):
        calls.append(request)
        raise AssertionError("publication recovery must not call a model")

    gateway.chat = forbid_model
    memory = LearnerMemoryService()
    runtime = HarnessRuntime(settings, EducationDeps(settings, gateway, memory=memory))
    await runtime.start()
    identity = str(uuid.uuid4())
    thread = runtime.thread_id("plan", str(owner), identity)
    try:
        async with runtime._store.lock(thread):
            record = await runtime.load_task(thread)
            record.state.update(user_id=str(owner), tenant_id=str(owner), plan_confirmed=True,
                                **{**approved(), "plan_mode": "course_bound", "kb_id": course_id})
            recalled = await memory.search(record.state, "撤销前的学习记忆 SENTINEL", [], 1)
            assert [item["id"] for item in recalled["memories"]] == [memories[0]]
            await memory.register_dependencies(record.state, recalled)
            record.status = "completed"
            if not delete_before_confirmation_commit:
                await runtime._store.save(thread, record)
            response = await client.delete(f"/api/profile/insights/{memories[0]}", headers=headers)
            assert response.status_code == 204
            if delete_before_confirmation_commit:
                with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
                    await runtime._store.save(thread, record)
                async with tenant_session(owner) as session:
                    assert await session.get(PlanPublicationIntent, uuid.UUID(identity)) is None
            else:
                result = await reconcile_plan_publications({})
                assert result["published"] == 1
                async with tenant_session(owner) as session:
                    assert (await session.get(Plan, uuid.UUID(identity))).status == "active"
                    assert (await session.get(HarnessSession, thread)).context_generation == 2
            assert calls == []
    finally:
        await runtime.stop()


async def test_migration_backfills_published_ids_and_reconfirms_legacy_pending_without_model_calls(client):
    import json
    import os
    import subprocess
    import sys

    from eduagents_api.db import dispose_engine
    from eduagents_api.models import PlanPublicationIntent
    from eduagents_worker.plan_publication import reconcile_plan_publications
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from .conftest import REPO_ROOT, _create_database, _drop_database, _redact_connection_text

    original_settings = get_settings()
    migration_source = make_url(original_settings.migration_database_url or original_settings.database_url)
    database_name = f"eduagents_plan_migration_{uuid.uuid4().hex[:18]}"
    previous = {name: os.environ.get(name) for name in ("DATABASE_URL", "MIGRATION_DATABASE_URL")}
    await _create_database(database_name, migration_source)
    engine = None
    runtime = None
    original_runtime = client._transport.app.state.harness

    def migrate(*args):
        result = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=REPO_ROOT,
                                capture_output=True, text=True)
        assert result.returncode == 0, _redact_connection_text(result.stderr)

    try:
        await dispose_engine()
        os.environ["DATABASE_URL"] = make_url(original_settings.database_url).set(database=database_name).render_as_string(hide_password=False)
        os.environ["MIGRATION_DATABASE_URL"] = migration_source.set(database=database_name).render_as_string(hide_password=False)
        get_settings.cache_clear()
        migrate("upgrade", "0045")
        owner, headers = await account(client)
        settings = get_settings()
        source = make_url(settings.migration_database_url or settings.database_url).set(drivername="postgresql+asyncpg")
        engine = create_async_engine(source, poolclass=NullPool)
        published_id, pending_id = uuid.uuid4(), uuid.uuid4()
        thread = HarnessRuntime.thread_id("plan", str(owner), str(pending_id))
        payload = {**approved("历史确认稿"), "user_id": str(owner), "tenant_id": str(owner), "plan_confirmed": True}
        async with engine.begin() as connection:
            await connection.execute(text("""INSERT INTO plans
                (id,tenant_id,user_id,goal,budget_hours,plan_mode,grounding_status,structure_json,version)
                VALUES (:id,:uid,:uid,'已发布历史计划',1,'goal_only','unreferenced','{}'::jsonb,1)"""),
                {"id": published_id, "uid": owner})
            await connection.execute(text("""INSERT INTO harness_sessions
                (thread_id,tenant_id,user_id,kind,state,status)
                VALUES (:thread,:uid,:uid,'plan',CAST(:state AS jsonb),'completed')"""),
                {"thread": thread, "uid": owner, "state": json.dumps(payload)})
        migrate("upgrade", "0046")
        async with tenant_session(owner) as session:
            assert (await session.get(PlanPublicationIntent, published_id)).status == "published"
            intent = await session.get(PlanPublicationIntent, pending_id)
            assert intent.status == "needs_confirmation" and intent.generation == 0
        assert (await reconcile_plan_publications({}))["published"] == 0
        gateway = OpenAIGateway(settings)
        calls = []

        async def forbid_model(request):
            calls.append(request)
            raise AssertionError("legacy confirmation recovery must not invoke a model")

        gateway.chat = forbid_model
        runtime = HarnessRuntime(settings, EducationDeps(settings, gateway))
        await runtime.start()
        client._transport.app.state.harness = runtime
        response = await client.post(f"/api/threads/{thread}/resume", headers=headers,
                                    json={"value": {"approved": True}})
        assert _event(response, "done")["result"]["plan_id"] == str(pending_id)
        assert calls == []
        async with tenant_session(owner) as session:
            assert (await session.get(Plan, published_id)).status == "archived"
            assert (await session.get(Plan, pending_id)).status == "active"
        # Downgrade only the isolated publication schema, retaining formal plans.
        migrate("downgrade", "0045")
        async with engine.begin() as connection:
            assert await connection.scalar(text("SELECT count(*) FROM plans WHERE user_id=:uid"), {"uid": owner}) == 2
        migrate("upgrade", "0046")
        async with tenant_session(owner) as session:
            assert (await session.get(PlanPublicationIntent, pending_id)).status == "published"
    finally:
        client._transport.app.state.harness = original_runtime
        if runtime is not None:
            await runtime.stop()
        await dispose_engine()
        if engine is not None:
            await engine.dispose()
        for name, setting in previous.items():
            if setting is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = setting
        get_settings.cache_clear()
        await _drop_database(database_name, migration_source)
