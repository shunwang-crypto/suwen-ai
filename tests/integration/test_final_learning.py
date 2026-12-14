"""Controlled provider waits expose long transactions and evidence corruption."""

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.deps import AuthContext
from eduagents_api.models import ErrorItem, MasteryRecord, Question
from eduagents_api.services import apply_mastery_evidence, correct_mastery_evidence
from eduagents_core.mastery.bkt import bkt_update
from sqlalchemy import select, text

from .conftest import requires_services
from .test_assessment_submissions import seed

pytestmark = requires_services


class WaitingGrader:
    def __init__(self):
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.calls = 0

    async def chat(self, request):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return SimpleNamespace(text='{"score":0.9,"reason":"controlled"}')


@pytest.mark.parametrize("review", [False, True])
async def test_provider_wait_has_no_submission_or_review_row_lock(client, review):
    uid, headers, quiz, answers, error = await seed(client, review=review)
    model = WaitingGrader()
    client._transport.app.state.gateway = model
    key = "outside-transaction"
    request = asyncio.create_task(client.post(
        f"/api/reviews/{error}/answer" if review else f"/api/quiz/{quiz}/attempts",
        headers={**headers, "Idempotency-Key": key},
        json={"response": "学生原话"} if review else {"answers": answers},
    ))
    try:
        await asyncio.wait_for(model.started.wait(), 3)
        async with tenant_session(uid) as session:
            kind = "review" if review else "quiz"
            free = await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:identity, 0))"), {"identity": f"assessment:{uid}:{kind}:{key}"})
            assert free, "A provider wait must not retain the submission transaction lock"
            if review:
                assert await session.scalar(select(ErrorItem).where(ErrorItem.id == uuid.UUID(error)).with_for_update(nowait=True))
    finally:
        model.release.set()
        await request


@pytest.mark.parametrize("invalid", ["duplicate", "foreign"])
async def test_quiz_rejects_invalid_question_sets_without_partial_evidence(client, invalid):
    uid, headers, quiz, answers, _ = await seed(client)
    if invalid == "duplicate":
        answers = [answers[0], answers[0]]
    else:
        answers = [{"question_id": str(uuid.uuid4()), "response": "foreign"}]
    result = await client.post(f"/api/quiz/{quiz}/attempts", headers=headers, json={"answers": answers})
    assert result.status_code == 422
    from .test_assessment_submissions import counts

    assert all(value == 0 for value in (await counts(uid)).values())


async def test_appeal_replays_subsequent_learning_evidence(client):
    uid, _, _, answers, _ = await seed(client)
    ctx = AuthContext(uid, uid, "student", "controlled")
    async with tenant_session(uid) as session:
        question = await session.get(Question, uuid.UUID(answers[0]["question_id"]))
        kc = uuid.UUID(question.kc_ids[0])
    original, later = uuid.uuid4(), uuid.uuid4()
    async with tenant_session(uid) as session:
        await apply_mastery_evidence(session, ctx, [str(kc)], False, 0.5, original)
    async with tenant_session(uid) as session:
        await apply_mastery_evidence(session, ctx, [str(kc)], True, 1.0, later)
    async with tenant_session(uid) as session:
        await correct_mastery_evidence(session, ctx, original_evidence_type="quiz_attempt", original_evidence_id=original, corrected_evidence_type="appeal_regrade", correct=True, weight=0.5)
        record = await session.scalar(select(MasteryRecord).where(MasteryRecord.kc_id == kc))
        assert record.p_mastery == pytest.approx(bkt_update(bkt_update(0.3, True, weight=0.5), True))


@pytest.mark.parametrize("change", ["edit", "delete", "disable"])
async def test_delayed_quiz_grade_cannot_publish_changed_or_revoked_data(client, change):
    from eduagents_api.models import User

    from .test_assessment_submissions import counts

    uid, headers, quiz, answers, _ = await seed(client)
    model = WaitingGrader()
    client._transport.app.state.gateway = model
    pending = asyncio.create_task(client.post(f"/api/quiz/{quiz}/attempts", headers={**headers, "Idempotency-Key": "delayed"}, json={"answers": answers}))
    try:
        await asyncio.wait_for(model.started.wait(), 3)
        async with tenant_session(uid) as session:
            if change == "disable":
                user = await session.get(User, uid)
                user.status = "disabled"
            else:
                question = await session.get(Question, uuid.UUID(answers[0]["question_id"]))
                if change == "edit":
                    question.answer = "new reference answer"
                else:
                    await session.delete(question)
    finally:
        model.release.set()
    result = await pending
    if change == "disable":
        assert result.status_code == 403
    else:
        assert result.status_code == 200, result.text
        assert result.json()["grading_error"] == "QUESTION_CHANGED"
        assert result.json()["grading_status"] == "pending" and not result.json()["retry_available"]
    summary = await counts(uid)
    assert summary["mastery_log"] == summary["learning_events"] == summary["error_items"] == 0


async def test_expired_grading_owner_cannot_overwrite_retry_results(client):
    from datetime import UTC, datetime, timedelta

    from eduagents_api.models import AssessmentSubmission

    from .test_assessment_submissions import Grader, counts

    uid, headers, quiz, answers, _ = await seed(client)
    original = WaitingGrader()
    client._transport.app.state.gateway = original
    path = f"/api/quiz/{quiz}/attempts"
    headers = {**headers, "Idempotency-Key": "expired-owner"}
    old = asyncio.create_task(client.post(path, headers=headers, json={"answers": answers}))
    try:
        await asyncio.wait_for(original.started.wait(), 3)
        async with tenant_session(uid) as session:
            row = await session.scalar(select(AssessmentSubmission))
            row.grading_claimed_at = datetime.now(UTC) - timedelta(minutes=16)
            identity = row.id
        fresh = Grader('{"score":0.2,"reason":"new owner"}')
        client._transport.app.state.gateway = fresh
        result = await client.post(f"/api/quiz/{quiz}/submissions/{identity}/retry-grading", headers=headers, json={"expected_revision": 1})
        assert result.status_code == 200 and result.json()["grading_revision"] == 2
        assert result.json()["results"][0]["llm_score"] == 0.2
    finally:
        original.release.set()
    late = await old
    assert late.json()["results"][0]["llm_score"] == 0.2
    summary = await counts(uid)
    assert summary["attempts"] == summary["mastery_log"] == summary["learning_events"] == 1
    assert original.calls == fresh.calls == 1


async def test_cancelling_provider_leaves_recoverable_pending_without_learning_evidence(client):
    from eduagents_api.models import AssessmentSubmission
    from eduagents_api.services import record_attempts

    from .test_assessment_submissions import counts

    uid, _, quiz, answers, _ = await seed(client)
    ctx, model = AuthContext(uid, uid, "student", "controlled"), WaitingGrader()
    pending = asyncio.create_task(record_attempts(ctx, model, uuid.UUID(quiz), answers, idempotency_key="cancelled-grader"))
    await asyncio.wait_for(model.started.wait(), 3)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    async with tenant_session(uid) as session:
        row = await session.scalar(select(AssessmentSubmission))
        assert row.grading_claim_token is None and row.result_json["retry_available"]
        assert row.result_json["grading_status"] == "pending"
    summary = await counts(uid)
    assert summary["attempts"] == 1 and summary["mastery_log"] == summary["learning_events"] == 0


async def test_late_bkt_evidence_preserves_latest_observation_time_and_replay_order(client):
    from datetime import UTC, datetime, timedelta

    uid, _, _, answers, _ = await seed(client)
    ctx = AuthContext(uid, uid, "student", "controlled")
    async with tenant_session(uid) as session:
        question = await session.get(Question, uuid.UUID(answers[0]["question_id"]))
        kc = question.kc_ids[0]
    latest = datetime.now(UTC)
    first, second = uuid.uuid4(), uuid.uuid4()
    async with tenant_session(uid) as session:
        await apply_mastery_evidence(session, ctx, [kc], False, 1, first, now_dt=latest)
    async with tenant_session(uid) as session:
        await apply_mastery_evidence(session, ctx, [kc], True, 1, second, now_dt=latest-timedelta(days=1))
        record = await session.scalar(select(MasteryRecord).where(MasteryRecord.kc_id == uuid.UUID(kc)))
        assert record.last_seen == latest
    async with tenant_session(uid) as session:
        await correct_mastery_evidence(session, ctx, original_evidence_type="quiz_attempt", original_evidence_id=first, corrected_evidence_type="appeal_regrade", correct=True, weight=1)
        record = await session.scalar(select(MasteryRecord).where(MasteryRecord.kc_id == uuid.UUID(kc)))
        assert record.p_mastery == pytest.approx(bkt_update(bkt_update(0.3, True), True))
        assert record.last_seen == latest


async def test_same_transaction_bkt_observations_have_stable_replay_order(client):
    from eduagents_api.models import MasteryLog

    uid, _, _, answers, _ = await seed(client)
    ctx = AuthContext(uid, uid, "student", "controlled")
    async with tenant_session(uid) as session:
        question = await session.get(Question, uuid.UUID(answers[0]["question_id"]))
        kc = question.kc_ids[0]
        first, second = uuid.uuid4(), uuid.uuid4()
        await apply_mastery_evidence(session, ctx, [kc], False, 1, first)
        await apply_mastery_evidence(session, ctx, [kc], True, 1, second)
        await session.flush()
        rows = (await session.scalars(select(MasteryLog).order_by(MasteryLog.event_order))).all()
        assert rows[0].at == rows[1].at and rows[0].event_order < rows[1].event_order
    async with tenant_session(uid) as session:
        await correct_mastery_evidence(session, ctx, original_evidence_type="quiz_attempt", original_evidence_id=first, corrected_evidence_type="appeal_regrade", correct=True, weight=1)
        record = await session.scalar(select(MasteryRecord).where(MasteryRecord.kc_id == uuid.UUID(kc)))
        assert record.p_mastery == pytest.approx(bkt_update(bkt_update(0.3, True), True))


@pytest.mark.parametrize("review", [False, True])
async def test_grading_status_is_owned_read_only_and_does_not_call_model(client, review):
    from eduagents_api.models import AssessmentSubmission

    from .test_assessment_submissions import counts

    uid, headers, quiz, answers, error = await seed(client, review=review)
    model = WaitingGrader()
    client._transport.app.state.gateway = model
    source = f"/api/reviews/{error}" if review else f"/api/quiz/{quiz}"
    task = asyncio.create_task(client.post(source + ("/answer" if review else "/attempts"),
        headers={**headers, "Idempotency-Key": "status"}, json={"response": "原文"} if review else {"answers": answers}))
    try:
        await asyncio.wait_for(model.started.wait(), 3)
        async with tenant_session(uid) as session:
            identity = await session.scalar(select(AssessmentSubmission.id))
        response = await client.get(f"{source}/submissions/{identity}", headers=headers)
        assert response.status_code == 200 and response.json()["grading_in_progress"]
        _, foreign, _, _, _ = await seed(client)
        assert (await client.get(f"{source}/submissions/{identity}", headers=foreign)).status_code == 404
    finally:
        model.release.set()
        await task
    before = await counts(uid)
    response = await client.get(f"{source}/submissions/{identity}", headers=headers)
    assert response.status_code == 200 and response.json()["grading_status"] == "scored"
    assert await counts(uid) == before and model.calls == 1
