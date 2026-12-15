"""Real PostgreSQL legacy backfill, RLS and conservative rollback."""

import asyncio
import os
import uuid

import pytest

from .test_migration_0012 import _alembic, _fetch, _run_in_database
from .test_migration_0036_0037 import _connect_as_app, _execute_as_migration, _set_context

pytestmark = pytest.mark.skipif(os.environ.get("MIGRATION_TESTS") != "1", reason="MIGRATION_TESTS=1 required")


def test_memory_backfill_null_head_and_context_rollback_keep_business_state():
    def run(url):
        _alembic(url, "upgrade", "head")
        _alembic(url, "downgrade", "0043")
        owner, outsider, kb, kc, old, current = [str(uuid.uuid4()) for _ in range(6)]
        thread = f"plan:{owner}:{uuid.uuid4()}"

        async def seed():
            await _execute_as_migration(url, "INSERT INTO users(id,email,password_hash,role,status,guardian_consent,plan) VALUES($1,$2,'hash','student','active',false,'free')", owner, f"{owner}@test.invalid")
            await _execute_as_migration(url, "INSERT INTO knowledge_bases(id,tenant_id,name,subject,kb_version,config_json) VALUES($1,$2,'教材','math',1,'{}')", kb, owner)
            await _execute_as_migration(url, "INSERT INTO knowledge_components(id,tenant_id,kb_id,canonical_name,aliases,description) VALUES($1,$2,$3,'导数定义','[]','')", kc, owner, kb)
            for mid, kind, at in ((old, "confused", "2026-11-20"), (current, "understood", "2026-11-21")):
                await _execute_as_migration(url, "INSERT INTO learner_insights(id,tenant_id,user_id,kc_id,source,kind,text,observed_at,created_at) VALUES($1,$2,$2,$3,'chat_reflection',$4,'历史观察',$5::text::timestamptz,$5::text::timestamptz)", mid, owner, kc, kind, at)
            await _execute_as_migration(url, "INSERT INTO learner_memory_policies(user_id,tenant_id,blocked_fingerprints) VALUES($1,$1,'[\"old-fingerprint\"]')", owner)
            await _execute_as_migration(url, "INSERT INTO harness_sessions(thread_id,tenant_id,user_id,kind,status,pending,state,native_session_id,native_archive) VALUES($1,$2,$2,'plan','awaiting_confirmation','{\"goal\":\"合法草案\"}','{\"plan_draft\":{\"goal\":\"合法草案\"}}','legacy-id','{\"sessions/opaque\":\"bGVnYWN5\"}')", thread, owner)

        asyncio.run(seed())
        _alembic(url, "upgrade", "head")

        async def verify():
            conn = await _connect_as_app(url)
            try:
                await _set_context(conn, owner)
                head = await conn.fetchrow("SELECT current_id,observation_id FROM learner_memory_heads WHERE scope_key=$1", f"kc:{kc}")
                assert str(head["current_id"]) == current
                assert await conn.fetchval("SELECT status FROM learner_insights WHERE id=$1", uuid.UUID(old)) == "obsolete"
                assert str(await conn.fetchval("SELECT kb_id FROM learner_insights WHERE id=$1", uuid.UUID(current))) == kb
                assert await conn.fetchval("SELECT count(*) FROM learner_memory_events") == 2
                assert not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='learner_memory_policies' AND column_name='blocked_fingerprints')")
                assert await conn.fetchval("SELECT dependency_tracking FROM harness_sessions WHERE thread_id=$1", thread) is False
                await conn.execute("DELETE FROM learner_insights WHERE id=$1", uuid.UUID(current))
                assert await conn.fetchval("SELECT current_id FROM learner_memory_heads WHERE scope_key=$1", f"kc:{kc}") is None
                assert await conn.fetchval("SELECT count(*) FROM learner_memory_events") == 2
                await _set_context(conn, outsider)
                assert await conn.fetchval("SELECT count(*) FROM learner_memory_heads") == 0
                assert await conn.fetchval("SELECT count(*) FROM learner_memory_events") == 0
            finally:
                await conn.close()

        asyncio.run(verify())
        _alembic(url, "downgrade", "0043")
        rows = asyncio.run(_fetch(url, "SELECT state,pending,status,native_archive FROM harness_sessions WHERE thread_id=$1", thread))
        assert rows[0]["status"] == "awaiting_confirmation" and "合法草案" in rows[0]["pending"]
        assert rows[0]["native_archive"] == "{}"
        policy = asyncio.run(_fetch(url, "SELECT extraction_after,revision FROM learner_memory_policies WHERE user_id=$1", uuid.UUID(owner)))[0]
        assert policy["extraction_after"] is not None and policy["revision"] > 0
        assert asyncio.run(_fetch(url, "SELECT status FROM learner_insights WHERE id=$1", uuid.UUID(old)))[0]["status"] == "obsolete"
        _alembic(url, "upgrade", "head")

    _run_in_database(run)
