"""Real PostgreSQL source-event idempotency, heads and scoped forgetting."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from eduagents_api.db import tenant_session
from eduagents_api.learner_memory import LearnerMemoryService
from eduagents_api.models import (
    ChatMessage,
    ChatSession,
    HarnessSession,
    KnowledgeBase,
    KnowledgeComponent,
    LearnerInsight,
    LearnerMemoryBoundary,
    LearnerMemoryEvent,
    LearnerMemoryHead,
    LearnerMemoryPolicy,
)
from eduagents_api.services import persist_learner_insights
from sqlalchemy import select, update

from .conftest import requires_services
from .test_insights_flow import _ctx, _register_login

pytestmark = requires_services


async def seed(user, course="Java", texts=None):
    uid = uuid.UUID(user)
    texts = texts or [f"我还不会{course}循环", f"现在理解{course}循环", f"我还不会{course}循环"]
    async with tenant_session(user) as session:
        kb = KnowledgeBase(tenant_id=uid, name=course, subject="programming")
        session.add(kb)
        await session.flush()
        kc = KnowledgeComponent(tenant_id=uid, kb_id=kb.id, canonical_name=f"{course}循环", aliases=[])
        chat = ChatSession(tenant_id=uid, user_id=uid, title=course)
        session.add_all([kc, chat])
        await session.flush()
        base = datetime.now(UTC) - timedelta(minutes=10)
        messages = [ChatMessage(id=uuid.uuid4(), tenant_id=uid, session_id=chat.id, role="user",
            content=text, meta_json={"kb_ids": [str(kb.id)]}, created_at=base + timedelta(minutes=i))
            for i, text in enumerate(texts)]
        session.add_all(messages)
        await session.flush()
        return kb.id, kc.id, chat.id, messages


async def write(user, kc, message, kind="confused", *, revision=None, event=None, quote=None):
    report = {}
    async with tenant_session(user) as session:
        await persist_learner_insights(session, _ctx(uuid.UUID(user)), [{"kc_id": str(kc),
            "kind": kind, "text": quote or message.content, "source_message_id": str(message.id),
            **({"source_event_id": event} if event else {})}],
            source="chat_reflection", session_id=str(message.session_id), memory_revision=revision, report=report)
    return report


async def memories(user, course=None):
    state = {"user_id": user, "tenant_id": user}
    if course:
        state["kb_ids"] = [str(course)]
    return (await LearnerMemoryService().search(state, "Java循环 Python循环", [], 4))["memories"]


async def test_identical_words_from_new_events_update_current_observation_and_retries_deduplicate(client):
    user, _ = await _register_login(client, "memory-new-event")
    kb, kc, _, messages = await seed(user)
    for message, kind in zip(messages, ["confused", "understood", "confused"], strict=True):
        assert (await write(user, kc, message, kind))["inserted"] == 1
    duplicate = await write(user, kc, messages[-1])
    assert duplicate["inserted"] == 0 and duplicate["duplicates"] == 1
    async with tenant_session(user) as session:
        rows = (await session.scalars(select(LearnerInsight))).all()
        assert len(rows) == 3 and sum(row.status == "obsolete" for row in rows) == 2
        head = await session.get(LearnerMemoryHead, (uuid.UUID(user), f"kc:{kc}"))
        assert next(row for row in rows if row.id == head.current_id).source_message_id == messages[-1].id
    current = await memories(user, kb)
    assert len(current) == 1 and current[0]["source_message_id"] == str(messages[-1].id)


async def test_deleting_latest_leaves_null_head_without_reviving_history_but_allows_future_event(client):
    user, headers = await _register_login(client, "memory-head-delete")
    kb, kc, _, messages = await seed(user)
    await write(user, kc, messages[0])
    await write(user, kc, messages[1], "understood")
    latest = (await memories(user, kb))[0]
    assert (await client.delete(f"/api/profile/insights/{latest['id']}", headers=headers)).status_code == 204
    assert await memories(user, kb) == []
    assert (await write(user, kc, messages[1], "understood"))["duplicates"] == 1
    assert (await write(user, kc, messages[1], "understood", event=f"{messages[1].id}:0"))["duplicates"] == 1
    async with tenant_session(user) as session:
        head = await session.get(LearnerMemoryHead, (uuid.UUID(user), f"kc:{kc}"))
        assert head.current_id is None
        policy = await session.get(LearnerMemoryPolicy, uuid.UUID(user))
        assert policy.extraction_after is None and policy.blocked_fingerprints == []
        receipts = (await session.scalars(select(LearnerMemoryEvent))).all()
        assert len(receipts) == 3 and not hasattr(receipts[0], "text")
    assert (await write(user, kc, messages[2]))["inserted"] == 1
    assert (await memories(user, kb))[0]["kind"] == "confused"


async def test_suppression_expiry_and_trimming_never_fallback_to_old_observation(client):
    user, headers = await _register_login(client, "memory-invalid-current")
    kb, kc, _, messages = await seed(user)
    await write(user, kc, messages[0])
    await write(user, kc, messages[1], "understood")
    latest = (await memories(user, kb))[0]
    assert (await client.patch(f"/api/profile/insights/{latest['id']}", headers=headers, json={"suppressed": True})).status_code == 200
    assert await memories(user, kb) == []
    await write(user, kc, messages[2])
    current = (await memories(user, kb))[0]
    async with tenant_session(user) as session:
        await session.execute(update(LearnerInsight).where(LearnerInsight.id == uuid.UUID(current["id"]))
            .values(expires_at=datetime.now(UTC) - timedelta(days=1)))
    assert await memories(user, kb) == []


async def test_correction_is_protected_from_ordinary_capacity_trimming(client):
    user, headers = await _register_login(client, "memory-correction-prune")
    kb, kc, _, messages = await seed(user)
    await write(user, kc, messages[0])
    original = (await memories(user, kb))[0]
    response = await client.patch(f"/api/profile/insights/{original['id']}", headers=headers,
        json={"text": "我已经理解Java循环", "kind": "understood"})
    assert response.status_code == 200
    async with tenant_session(user) as session:
        report = {}
        pruned = await persist_learner_insights(session, _ctx(uuid.UUID(user)), [
            {"kc_id": None, "kind": "misconception", "text": f"不同事件观察{i}", "source_event_id": f"event-{i}"}
            for i in range(120)], source="tutor_summary", report=report)
        assert report["inserted"] == 120 and pruned > 0
    async with tenant_session(user) as session:
        assert await session.get(LearnerInsight, uuid.UUID(original["id"])) is not None
        assert len((await session.scalars(select(LearnerInsight))).all()) <= 100
    assert (await memories(user, kb))[0]["user_corrected"]


async def test_course_forgetting_preserves_another_courses_unprocessed_source(client):
    user, headers = await _register_login(client, "memory-scoped-delete")
    java, java_kc, _, java_messages = await seed(user)
    python, python_kc, _, python_messages = await seed(user, "Python")
    await write(user, java_kc, java_messages[0])
    response = await client.delete(f"/api/profile/insights?kb_id={java}", headers=headers)
    assert response.status_code == 204
    assert (await write(user, python_kc, python_messages[0]))["inserted"] == 1
    assert (await write(user, java_kc, java_messages[1], "understood"))["rejected"] == 1
    assert await memories(user, java) == [] and await memories(user, python)
    async with tenant_session(user) as session:
        boundaries = (await session.scalars(select(LearnerMemoryBoundary))).all()
        assert [b.scope_key for b in boundaries] == [f"kb:{java}"]
        assert (await session.get(LearnerMemoryPolicy, uuid.UUID(user))).extraction_after is None


async def test_delete_during_delayed_extraction_rejects_old_revision_in_same_write_transaction(client):
    user, headers = await _register_login(client, "memory-delete-write")
    _, kc, _, messages = await seed(user)
    await write(user, kc, messages[0])
    current = (await memories(user))[0]
    async with tenant_session(user) as session:
        policy = await session.get(LearnerMemoryPolicy, uuid.UUID(user))
        revision = policy.revision if policy else 0
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        started.set()
        await release.wait()
        return await write(user, kc, messages[1], "understood", revision=revision)

    task = asyncio.create_task(delayed())
    await started.wait()
    assert (await client.delete(f"/api/profile/insights/{current['id']}", headers=headers)).status_code == 204
    release.set()
    report = await task
    assert report["stale_revision"] and report["inserted"] == 0
    assert await memories(user) == []


async def test_concurrent_same_source_event_is_once_and_cross_user_course_sources_are_rejected(client):
    user, headers = await _register_login(client, "memory-event-lock")
    other, other_headers = await _register_login(client, "memory-event-foreign")
    _, kc, _, messages = await seed(user)
    _, other_kc, _, other_messages = await seed(other)
    results = await asyncio.gather(write(user, kc, messages[0]), write(user, kc, messages[0]))
    assert sum(result["inserted"] for result in results) == 1
    assert (await write(user, kc, other_messages[0]))["rejected"] == 1
    assert (await write(user, other_kc, messages[1]))["rejected"] == 1
    current = (await memories(user))[0]
    assert (await client.delete(f"/api/profile/insights/{current['id']}", headers=other_headers)).status_code == 404
    assert (await client.post("/api/preferences/personalization", headers=headers, json={"enabled": False})).status_code == 200
    assert (await write(user, kc, messages[2]))["disabled"]


async def test_correction_capacity_is_explicit_and_never_automatically_evicts_a_user_correction(client):
    user, headers = await _register_login(client, "memory-correction-cap")
    _, kc, _, messages = await seed(user)
    await write(user, kc, messages[0])
    current = (await memories(user))[0]
    uid = uuid.UUID(user)
    async with tenant_session(user) as session:
        session.add_all(LearnerInsight(tenant_id=uid, user_id=uid, source="tutor_summary", kind="understood",
            text=f"主动纠正{i}", user_corrected=True) for i in range(20))
    response = await client.patch(f"/api/profile/insights/{current['id']}", headers=headers,
        json={"text": "新的主动纠正", "kind": "understood"})
    assert response.status_code == 409 and response.json()["code"] == "MEMORY_CORRECTION_CAPACITY"
    async with tenant_session(user) as session:
        corrected = (await session.scalars(select(LearnerInsight).where(LearnerInsight.user_corrected.is_(True)))).all()
        assert len(corrected) == 20
        assert (await session.get(LearnerInsight, uuid.UUID(current["id"])) ).text == messages[0].content


async def test_concept_and_all_forgetting_keep_no_memory_text_in_boundaries_and_allow_new_sources(client):
    user, headers = await _register_login(client, "memory-concept-clear")
    kb, kc, _, messages = await seed(user)
    await write(user, kc, messages[0])
    assert (await client.delete(f"/api/profile/insights?kc_id={kc}", headers=headers)).status_code == 204
    assert await memories(user, kb) == []
    # The server message is genuinely later, rather than stamping an old quote
    # with a fabricated observed_at in the write request.
    async with tenant_session(user) as session:
        row = await session.get(ChatMessage, messages[2].id)
        row.created_at = datetime.now(UTC)
        messages[2].created_at = row.created_at
    assert (await write(user, kc, messages[2]))["inserted"] == 1
    assert (await client.delete("/api/profile/insights", headers=headers)).status_code == 204
    async with tenant_session(user) as session:
        assert (await session.scalars(select(LearnerInsight))).all() == []
        assert (await session.scalars(select(LearnerMemoryHead))).all() == []
        assert (await session.scalars(select(LearnerMemoryEvent))).all() == []
        boundaries = (await session.scalars(select(LearnerMemoryBoundary))).all()
        assert {row.scope_key for row in boundaries} == {"user", f"kc:{kc}"}
        assert all(not hasattr(row, "text") for row in boundaries)


async def test_tutor_summary_requires_a_real_event_and_replays_it_once(client):
    from eduagents_api.services import apply_tutor_summary

    user, headers = await _register_login(client, "memory-tutor-event")
    await seed(user)
    ctx = _ctx(uuid.UUID(user))
    summary = {"misconceptions": ["我把Java循环边界搞反了"]}
    assert await apply_tutor_summary(ctx, summary) == []
    first = await apply_tutor_summary(ctx, summary, source_event_id="tutor:real-request")
    second = await apply_tutor_summary(ctx, summary, source_event_id="tutor:real-request")
    assert len(first) == 1 and second == []
    async with tenant_session(user) as session:
        assert len((await session.scalars(select(LearnerInsight))).all()) == 1
        keys = (await session.scalars(select(LearnerMemoryEvent.event_key))).all()
        assert all("tutor:real-request" not in key and summary["misconceptions"][0] not in key for key in keys)
        [item] = (await session.scalars(select(LearnerInsight))).all()
        item_id = item.id
    assert (await client.delete(f"/api/profile/insights/{item_id}", headers=headers)).status_code == 204
    # Reclassifying the same deleted business observation as unlinked cannot
    # bypass its source-event receipt.
    async with tenant_session(user) as session:
        report = {}
        await persist_learner_insights(session, ctx, [{"kc_id": None, "kind": "misconception",
            "text": summary["misconceptions"][0], "source_event_id": "tutor:real-request:0"}],
            source="tutor_summary", report=report)
        assert report["rejected"] == 1 and report["inserted"] == 0


async def test_correcting_history_invalidates_context_that_used_the_displaced_current_memory(client):
    user, headers = await _register_login(client, "memory-history-correction")
    _, kc, _, messages = await seed(user)
    await write(user, kc, messages[0])
    old = (await memories(user))[0]
    await write(user, kc, messages[1], "understood")
    current = (await memories(user))[0]
    thread = f"qa:{user}:{uuid.uuid4()}"
    uid = uuid.UUID(user)
    async with tenant_session(user) as session:
        session.add(HarnessSession(thread_id=thread, tenant_id=uid, user_id=uid, kind="qa", state={},
            memory_dependencies={current["id"]: 1}, dependency_tracking=True, context_generation=1))
    response = await client.patch(f"/api/profile/insights/{old['id']}", headers=headers,
        json={"text": "Java循环的旧误解已经修正", "kind": "understood", "status": "active"})
    assert response.status_code == 200
    async with tenant_session(user) as session:
        context = await session.get(HarnessSession, thread)
        assert context.context_generation == 2 and context.context_invalidated
        head = await session.get(LearnerMemoryHead, (uid, f"kc:{kc}"))
        assert head.current_id == uuid.UUID(old["id"])
        assert (await session.get(LearnerInsight, uuid.UUID(current["id"])) ).status == "obsolete"


async def test_deleted_source_cannot_reenter_by_changing_its_processing_offset(client):
    user, headers = await _register_login(client, "memory-retracted-segment")
    quote = "我还不会Java循环"
    text = quote + "填" * 2000 + quote
    kb, kc, _, messages = await seed(user, texts=[text])
    message = messages[0]
    assert (await write(user, kc, message, event=f"{message.id}:0", quote=quote))["inserted"] == 1
    current = (await memories(user, kb))[0]
    assert (await client.delete(f"/api/profile/insights/{current['id']}", headers=headers)).status_code == 204
    second = await write(user, kc, message, event=f"{message.id}:{len(quote)+2000}", quote=quote)
    assert second["rejected"] == 1 and second["inserted"] == 0
    assert await memories(user, kb) == []
    async with tenant_session(user) as session:
        keys = (await session.scalars(select(LearnerMemoryEvent.event_key))).all()
        assert f"chat_reflection|retracted:{message.id}|{kc}" in keys
        assert all(quote not in key for key in keys)


async def test_later_segment_of_same_message_can_update_current_before_any_control(client):
    user, _ = await _register_login(client, "memory-segment-order")
    first, last = "我还不会Java循环", "我已理解Java循环"
    text = first + "填" * 2000 + last
    kb, kc, _, messages = await seed(user, texts=[text])
    message = messages[0]
    await write(user, kc, message, event=f"{message.id}:0", quote=first)
    await write(user, kc, message, "understood", event=f"{message.id}:{len(first)+2000}", quote=last)
    assert (await memories(user, kb))[0]["kind"] == "understood"
