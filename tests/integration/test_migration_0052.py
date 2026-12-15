"""Real PostgreSQL retirement, transactional refusal and an old writer race."""

import asyncio
import os
import subprocess
import sys
import uuid

import pytest
from eduagents_api.db import dispose_engine
from eduagents_core.config import get_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from .test_insights_flow import _register_login, _seed_kc_and_chat
from .test_migration_0048 import migrate

pytestmark = pytest.mark.skipif(os.getenv("INTEGRATION") != "1" or os.getenv("MIGRATION_TESTS") != "1",
                              reason="Explicit isolated PostgreSQL migration required")

TABLES = ("organizations", "chat_threads", "metacognition_calibrations", "checkpoints",
          "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations")
COLUMNS = (("users", "org_id"), ("chat_messages", "thread_id"),
           ("mastery_records", "stability"), ("learner_memory_policies", "blocked_fingerprints"))


async def execute(sql, params=None):
    engine = create_async_engine(get_settings().migration_database_url)
    try:
        async with engine.begin() as connection:
            result = await connection.execute(text(sql), params or {})
            return result.scalar() if result.returns_rows else None
    finally:
        await engine.dispose()


async def legacy_schema():
    await migrate("downgrade", "0051")
    for name in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        await execute(f"CREATE TABLE {name}(thread_id text PRIMARY KEY, payload jsonb)")
    await execute("CREATE TABLE checkpoint_migrations(v integer PRIMARY KEY)")
    await execute("INSERT INTO checkpoint_migrations SELECT generate_series(0,9)")
    await execute("CREATE TABLE chat_threads(id uuid PRIMARY KEY)")
    await execute("ALTER TABLE chat_messages ADD COLUMN thread_id uuid REFERENCES chat_threads(id) ON DELETE CASCADE")
    await execute("CREATE TABLE metacognition_calibrations(id uuid PRIMARY KEY, tenant_id uuid)")
    await execute("ALTER TABLE mastery_records ADD COLUMN stability double precision")


async def run_upgrade():
    await dispose_engine()
    return await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "alembic", "upgrade", "head"],
                                   capture_output=True, text=True)


async def absent():
    for name in TABLES:
        assert await execute("SELECT to_regclass(:name) IS NULL", {"name": name})
    for table, column in COLUMNS:
        assert not await execute("SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name=:t AND column_name=:c)", {"t": table, "c": column})


async def snapshot(owner):
    return await execute("""SELECT jsonb_build_object(
        'user',(SELECT to_jsonb(u)-'org_id' FROM users u WHERE id=:uid),
        'sessions',(SELECT jsonb_agg(to_jsonb(s) ORDER BY id) FROM chat_sessions s WHERE user_id=:uid),
        'messages',(SELECT jsonb_agg(to_jsonb(m)-'thread_id' ORDER BY id) FROM chat_messages m WHERE tenant_id=:uid),
        'wallet',(SELECT to_jsonb(w) FROM wallet_accounts w WHERE user_id=:uid))""", {"uid": uuid.UUID(owner)})


async def test_retirement_preserves_business_rows_and_0051_application_rollback(client):
    owner, headers = await _register_login(client, "schema-retirement")
    await _seed_kc_and_chat(uuid.UUID(owner))
    before = await snapshot(owner)
    await absent()
    try:
        await legacy_schema()
        result = await run_upgrade()
        assert result.returncode == 0, "isolated retirement failed"
        await absent()
        assert await snapshot(owner) == before
        assert (await client.get("/api/auth/me", headers=headers)).status_code == 200
        assert await execute("SELECT version_num FROM alembic_version") == "0052"
        await migrate("downgrade", "0051")
        assert await execute("SELECT to_regclass('organizations') IS NOT NULL")
        assert await execute("SELECT count(*) FROM organizations") == 0
        assert await execute("SELECT org_id IS NULL FROM users WHERE id=:id", {"id": uuid.UUID(owner)})
        assert await snapshot(owner) == before
        await migrate("upgrade", "head")
        await absent()
    finally:
        await migrate("upgrade", "head")


@pytest.mark.parametrize("blocked", ["checkpoint", "fingerprint", "metadata"])
async def test_populated_or_unknown_legacy_data_aborts_all_ddl(client, blocked):
    owner, _ = await _register_login(client, "schema-refusal")
    before = await snapshot(owner)
    marker = str(uuid.uuid4())
    try:
        await legacy_schema()
        if blocked == "checkpoint":
            await execute("INSERT INTO checkpoints VALUES(:id,'{\"quote\":\"owned historical data\"}')", {"id": marker})
        elif blocked == "fingerprint":
            await execute("INSERT INTO learner_memory_policies(user_id,tenant_id,blocked_fingerprints) VALUES(:id,:id,'[\"old-event-fingerprint\"]')", {"id": uuid.UUID(owner)})
        else:
            await execute("ALTER TABLE checkpoint_migrations ADD COLUMN unknown_content text")
        result = await run_upgrade()
        assert result.returncode != 0 and "SCHEMA_RETIREMENT_BLOCKED" in result.stderr
        assert await execute("SELECT version_num FROM alembic_version") == "0051"
        assert await execute("SELECT to_regclass('organizations') IS NOT NULL")
        assert await snapshot(owner) == before
        if blocked == "checkpoint":
            assert await execute("SELECT count(*) FROM checkpoints WHERE thread_id=:id", {"id": marker}) == 1
    finally:
        await execute("DELETE FROM checkpoints WHERE thread_id=:id", {"id": marker})
        await execute("UPDATE learner_memory_policies SET blocked_fingerprints='[]' WHERE user_id=:id", {"id": uuid.UUID(owner)})
        await execute("ALTER TABLE checkpoint_migrations DROP COLUMN IF EXISTS unknown_content")
        await migrate("upgrade", "head")


async def test_old_writer_committed_during_retirement_is_never_lost():
    await legacy_schema()
    marker = str(uuid.uuid4())
    engine = create_async_engine(get_settings().migration_database_url)
    staged, release = asyncio.Event(), asyncio.Event()

    async def writer():
        async with engine.begin() as connection:
            await connection.execute(text("INSERT INTO checkpoints VALUES(:id,'{}')"), {"id": marker})
            staged.set()
            await release.wait()

    task = asyncio.create_task(writer())
    upgrade = None
    try:
        await asyncio.wait_for(staged.wait(), 5)
        upgrade = asyncio.create_task(run_upgrade())
        async with engine.connect() as connection:
            async with asyncio.timeout(4):
                while not await connection.scalar(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation='checkpoints'::regclass AND mode='AccessExclusiveLock' AND NOT granted)")):
                    await asyncio.sleep(0.05)
        release.set()
        await task
        result = await upgrade
        assert result.returncode != 0 and "SCHEMA_RETIREMENT_BLOCKED" in result.stderr
        assert await execute("SELECT count(*) FROM checkpoints WHERE thread_id=:id", {"id": marker}) == 1
        assert await execute("SELECT version_num FROM alembic_version") == "0051"
    finally:
        release.set()
        await task
        if upgrade is not None:
            await upgrade
        await engine.dispose()
        await execute("DELETE FROM checkpoints WHERE thread_id=:id", {"id": marker})
        await migrate("upgrade", "head")
