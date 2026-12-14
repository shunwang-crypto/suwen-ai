"""0049 preserves old submissions/evidence, RLS, and grants the new identity sequence."""

import os
import uuid

import pytest
from eduagents_api.db import plain_session, tenant_session
from eduagents_api.models import MasteryLog
from sqlalchemy import text

from .test_assessment_submissions import Grader, seed
from .test_migration_0048 import migrate

pytestmark = pytest.mark.skipif(os.getenv("INTEGRATION") != "1" or os.getenv("MIGRATION_TESTS") != "1",
                             reason="Explicit isolated PG migration run required")


async def test_grading_upgrade_and_rollback_preserve_source_rows_and_rls(client):
    uid, headers, quiz, answers, _ = await seed(client)
    client._transport.app.state.gateway = Grader()
    result = await client.post(f"/api/quiz/{quiz}/attempts", headers=headers, json={"answers": answers})
    assert result.status_code == 200
    identity = uuid.UUID(result.json()["submission_id"])
    try:
        await migrate("downgrade", "0048")
        async with plain_session() as session:
            await session.execute(text("SELECT set_config('app.tenant_id', :uid, true)"), {"uid": str(uid)})
            assert await session.scalar(text("SELECT request_json->'answers' FROM assessment_submissions WHERE id=:id"), {"id": identity}) == answers
            await session.execute(text("INSERT INTO mastery_log(id,tenant_id,user_id,kc_id,old_p,new_p,evidence_type,evidence_id,weight) VALUES(:id,:uid,:uid,:kc,0.3,0.5,'quiz_attempt',:event,1)"),
                {"id": uuid.uuid4(), "uid": uid, "kc": uuid.uuid4(), "event": uuid.uuid4()})
        await migrate("upgrade", "0049")
        async with tenant_session(uid) as session:
            row = (await session.execute(text("SELECT grading_context, grading_claim_token FROM assessment_submissions WHERE id=:id"), {"id": identity})).one()
            assert row == ({}, None)
            old = (await session.execute(text("SELECT event_order,is_correct,params_json FROM mastery_log WHERE user_id=:uid"), {"uid": uid})).one()
            assert old[0] > 0 and old[1:] == (None, {})
            session.add(MasteryLog(tenant_id=uid, user_id=uid, kc_id=uuid.uuid4(), old_p=0.3,
                new_p=0.7, evidence_type="quiz_attempt", evidence_id=uuid.uuid4(), is_correct=True,
                params_json={"p_l0":0.3,"p_t":0.2,"slip":0.1,"guess":0.2}))
            await session.flush()  # Uses the real low-privilege identity sequence.
            flags = (await session.execute(text("SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE relname='mastery_log'"))).one()
            assert flags == (True, True)
        await migrate("downgrade", "0048")
        async with tenant_session(uid) as session:
            assert await session.scalar(text("SELECT count(*) FROM mastery_log")) == 2
            assert await session.scalar(text("SELECT id FROM assessment_submissions WHERE id=:id"), {"id": identity}) == identity
    finally:
        await migrate("upgrade", "head")
