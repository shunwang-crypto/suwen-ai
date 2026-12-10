"""Memory embeddings can be added to an existing learner without changing history."""

import asyncio
import os
import uuid

import pytest

from .test_migration_0012 import _alembic, _fetch, _run_in_database
from .test_migration_0036_0037 import _connect_as_app, _execute_as_migration, _set_context

pytestmark = pytest.mark.skipif(os.environ.get("MIGRATION_TESTS") != "1", reason="MIGRATION_TESTS=1 required")


def test_memory_embedding_upgrade_preserves_history_and_isolation():
    def run(url):
        owner, other, insight = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        _alembic(url, "upgrade", "head")
        _alembic(url, "downgrade", "0042")

        async def seed():
            await _execute_as_migration(
                url, "INSERT INTO users(id,email,password_hash,role) VALUES($1,$2,'hash','student')",
                owner, f"{owner}@test.invalid",
            )
            await _execute_as_migration(
                url,
                "INSERT INTO learner_insights(id,tenant_id,user_id,source,kind,text) "
                "VALUES($1,$2,$2,'chat_reflection','confused','工具结果的 ID 如何配对')",
                insight, owner,
            )

        asyncio.run(seed())
        _alembic(url, "upgrade", "head")

        async def verify():
            conn = await _connect_as_app(url)
            try:
                await _set_context(conn, str(owner))
                row = await conn.fetchrow(
                    "SELECT text,embedding_key,embedding FROM learner_insights WHERE id=$1", insight,
                )
                assert tuple(row) == ("工具结果的 ID 如何配对", None, None)
                await conn.execute(
                    "UPDATE learner_insights SET embedding_key=$1,embedding=$2 WHERE id=$3",
                    "a" * 64, [0.5, -0.25], insight,
                )
                assert await conn.fetchval("SELECT embedding FROM learner_insights WHERE id=$1", insight) == [0.5, -0.25]
                await _set_context(conn, str(other))
                assert await conn.fetchval("SELECT embedding FROM learner_insights WHERE id=$1", insight) is None
            finally:
                await conn.close()

        asyncio.run(verify())
        _alembic(url, "downgrade", "0042")
        row = asyncio.run(_fetch(url, "SELECT text FROM learner_insights WHERE id=$1", insight))
        assert row[0]["text"] == "工具结果的 ID 如何配对"

    _run_in_database(run)
