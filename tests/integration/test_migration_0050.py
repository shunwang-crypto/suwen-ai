"""Usage status upgrade/rollback preserves audit and wallet rows."""
import os
import uuid

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.models import UsageLog
from eduagents_api.usage import persist_usage
from eduagents_core.gateway import UsageEvent
from sqlalchemy import text

from .test_migration_0048 import migrate

pytestmark = pytest.mark.skipif(os.getenv("INTEGRATION") != "1" or os.getenv("MIGRATION_TESTS") != "1",
                             reason="Explicit isolated PostgreSQL migration required")


async def test_usage_status_upgrade_and_rollback_preserve_existing_costs(client):
    response = await client.post("/api/auth/register", json={"email":f"usage-migration-{uuid.uuid4().hex}@test.eduagents.cn","password":"StrongPass123!"})
    user, identity = response.json()["id"], uuid.uuid4()
    event = UsageEvent("migration", user, user, "chat", "controlled", "standard", 2, 1, 0, 0, 0, "stub", settlement_id=identity.hex)
    assert await persist_usage(event)
    try:
        await migrate("downgrade", "0049")
        async with tenant_session(user) as session:
            assert await session.scalar(text("SELECT id FROM usage_log WHERE id=:id"), {"id":identity}) == identity
        await migrate("upgrade", "0050")
        async with tenant_session(user) as session:
            row = await session.get(UsageLog, identity)
            assert row.usage_status == "legacy" and row.provider_attempt_number == 0
            assert row.request_id == "migration" and row.cost_cny == 0
        await migrate("downgrade", "0049")
        async with tenant_session(user) as session:
            assert await session.scalar(text("SELECT count(*) FROM usage_log")) == 1
    finally:
        await migrate("upgrade", "head")
