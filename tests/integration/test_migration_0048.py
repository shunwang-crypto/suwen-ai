"""Auth upgrade/rollback preserves legacy identities in a disposable database."""

import os
import subprocess
import sys
import uuid

import pytest
from eduagents_api.db import dispose_engine, plain_session
from eduagents_core.config import get_settings
from sqlalchemy import text
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.skipif(os.getenv("INTEGRATION") != "1" or os.getenv("MIGRATION_TESTS") != "1",
                             reason="explicit isolated PostgreSQL migration run required")


async def migrate(*arguments):
    assert make_url(get_settings().database_url).database.startswith("eduagents_test_")
    await dispose_engine()
    result = subprocess.run([sys.executable, "-m", "alembic", *arguments], capture_output=True, text=True)
    assert result.returncode == 0, "isolated migration failed"


async def test_auth_columns_upgrade_and_rollback_preserve_legacy_rows():
    owner, identity, disabled = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        await migrate("downgrade", "0047")
        async with plain_session() as session:
            await session.execute(text("""INSERT INTO users(id,email,password_hash,role,status)
                VALUES(:id,:email,'unused-test-hash','student','active')"""),
                {"id": owner, "email": f"migration-{owner}@test.eduagents.cn"})
            await session.execute(text("""INSERT INTO users(id,email,password_hash,role,status)
                VALUES(:id,:email,'unused-test-hash','student','disabled')"""),
                {"id": disabled, "email": f"migration-{disabled}@test.eduagents.cn"})
            await session.execute(text("""INSERT INTO refresh_tokens(id,user_id,token_hash,expires_at,revoked)
                VALUES(:id,:owner,:hash,now()+interval '1 day',false)"""),
                {"id": identity, "owner": owner, "hash": "a" * 64})
        await migrate("upgrade", "0048")
        async with plain_session() as session:
            assert await session.scalar(text("SELECT auth_revision FROM users WHERE id=:id"), {"id": owner}) == 1
            assert await session.scalar(text("SELECT auth_revision FROM users WHERE id=:id"), {"id": disabled}) == 2
            row = (await session.execute(text("SELECT id,token_hash,revoked_at,revocation_reason FROM refresh_tokens WHERE id=:id"), {"id": identity})).one()
            assert row == (identity, "a" * 64, None, None)
            assert await session.scalar(text("SELECT to_regclass('ix_refresh_tokens_rotated_from') IS NOT NULL"))
        await migrate("downgrade", "0047")
        async with plain_session() as session:
            assert await session.scalar(text("SELECT count(*) FROM users WHERE id=:id"), {"id": owner}) == 1
            assert await session.scalar(text("SELECT token_hash FROM refresh_tokens WHERE id=:id"), {"id": identity}) == "a" * 64
    finally:
        await migrate("upgrade", "head")
