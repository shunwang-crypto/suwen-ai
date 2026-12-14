"""Receipt schema upgrade/rollback preserves unrelated historical rows."""
import os
import uuid

import pytest
from eduagents_api.db import plain_session, tenant_session
from eduagents_api.deps import AuthContext
from eduagents_api.tutor_receipts import accept_turn
from sqlalchemy import text

from .test_migration_0048 import migrate

pytestmark = pytest.mark.skipif(os.getenv('INTEGRATION') != '1' or os.getenv('MIGRATION_TESTS') != '1', reason='Explicit isolated PostgreSQL migration required')


async def test_receipt_upgrade_rls_and_rollback_preserve_user(client):
    response = await client.post('/api/auth/register', json={'email':f'receipt-{uuid.uuid4().hex}@test.eduagents.cn','password':'StrongPass123!'})
    owner = uuid.UUID(response.json()['id'])
    turn = uuid.uuid4()
    try:
        await accept_turn(AuthContext(owner, owner, 'student', ''), turn, {'thread_local_id':str(uuid.uuid4()),'message':'data'})
        async with tenant_session(uuid.uuid4()) as session:
            assert await session.scalar(text('SELECT count(*) FROM tutor_turn_receipts')) == 0
        await migrate('downgrade', '0050')
        async with plain_session() as session:
            assert await session.scalar(text('SELECT id FROM users WHERE id=:id'), {'id':owner}) == owner
            assert await session.scalar(text("SELECT to_regclass('tutor_turn_receipts') IS NULL"))
        await migrate('upgrade', 'head')
        async with plain_session() as session:
            assert await session.scalar(text("SELECT relforcerowsecurity FROM pg_class WHERE relname='tutor_turn_receipts'"))
    finally:
        await migrate('upgrade', 'head')
