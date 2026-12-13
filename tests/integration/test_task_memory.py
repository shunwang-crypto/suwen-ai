"""Real PostgreSQL recall, provenance, user controls and concurrent reflection."""

import asyncio
import json
import uuid
from datetime import UTC, datetime

from eduagents_api.db import tenant_session
from eduagents_api.learner_memory import LearnerMemoryService
from eduagents_api.memory_work import request_reflection
from eduagents_api.models import (
    ChatMessage,
    KnowledgeComponent,
    LearnerInsight,
    LearnerMemoryPolicy,
)
from eduagents_api.services import persist_learner_insights
from eduagents_core.gateway.base import ChatResult
from eduagents_worker.reflection import reflect_session
from sqlalchemy import select

from .conftest import requires_services
from .test_insights_flow import _ctx, _FakeGateway, _register_login, _seed_kc_and_chat
from .test_research_chat import events

pytestmark = requires_services


async def test_task_recall_is_cross_session_but_scoped_to_user_and_course(client):
    user, headers = await _register_login(client, "memory-recall")
    other, _ = await _register_login(client, "memory-other")
    first_kc, first_session = await _seed_kc_and_chat(uuid.UUID(user))
    second_kc, second_session = await _seed_kc_and_chat(uuid.UUID(user))
    _, other_session = await _seed_kc_and_chat(uuid.UUID(other))
    for owner, sid in [(user, first_session), (user, second_session), (other, other_session)]:
        await reflect_session({}, owner, owner, sid, gateway=_FakeGateway())
    service = LearnerMemoryService()
    state = {"tenant_id": user, "user_id": user}
    result = await service.search(state, "导数定义", [], 4)
    assert {row["kc_id"] for row in result["memories"]} == {first_kc, second_kc}
    assert all(row["source_message_id"] and row["observed_at"] for row in result["memories"])
    async with tenant_session(user) as session:
        first = await session.get(KnowledgeComponent, uuid.UUID(first_kc))
        course = str(first.kb_id)
    scoped = await service.search({**state, "kb_ids": [course]}, "导数定义", [], 4)
    assert [row["kc_id"] for row in scoped["memories"]] == [first_kc]
    assert not (await service.search(state, "细胞分裂", [], 4))["memories"]
    toggle = await client.post("/api/preferences/personalization", headers=headers, json={"enabled": False})
    assert toggle.status_code == 200
    assert (await service.search(state, "导数定义", [], 4)) == {"memories": [], "disabled": True}


async def test_correction_revision_obsolescence_and_delete_block_reextraction(client):
    user, headers = await _register_login(client, "memory-controls")
    other, other_headers = await _register_login(client, "memory-controls-other")
    kc_id, sid = await _seed_kc_and_chat(uuid.UUID(user))
    await reflect_session({}, user, user, sid, gateway=_FakeGateway())
    item = (await client.get("/api/profile/insights", headers=headers)).json()["insights"][0]
    path = f"/api/profile/insights/{item['id']}"
    original = item["text"]
    assert (await client.patch(path, headers=other_headers, json={"text": "foreign"})).status_code == 404
    corrected = await client.patch(path, headers=headers, json={
        "text": "已经理解导数定义，之前只是没看清题", "kind": "understood", "expected_revision": 1,
    })
    assert corrected.status_code == 200
    assert corrected.json()["user_corrected"] and corrected.json()["revision"] == 2
    assert corrected.json()["source_message_id"] == item["source_message_id"]
    stale = await client.patch(path, headers=headers, json={"suppressed": True, "expected_revision": 1})
    assert stale.status_code == 409
    assert await reflect_session({}, user, user, sid, gateway=_FakeGateway()) == "recorded:0"
    service = LearnerMemoryService()
    state = {"tenant_id": user, "user_id": user}
    memories = (await service.search(state, "导数定义", [], 4))["memories"]
    assert len(memories) == 1 and memories[0]["kind"] == "understood"
    assert (await client.patch(path, headers=headers, json={"status": "obsolete", "expected_revision": 2})).status_code == 200
    assert not (await service.search(state, "导数定义", [], 4))["memories"]
    assert (await client.delete(path, headers=headers)).status_code == 204
    async with tenant_session(user) as session:
        policy = await session.get(LearnerMemoryPolicy, uuid.UUID(user))
        assert policy.extraction_after is None and policy.blocked_fingerprints == []
        report = {}
        await persist_learner_insights(session, _ctx(uuid.UUID(user)), [
            {"kc_id": kc_id, "kind": "confused", "text": original,
             "source_message_id": item["source_message_id"],
             "source_event_id": f"{item['source_message_id']}:0", "observed_at": datetime.now(UTC)},
        ], source="chat_reflection", session_id=sid, report=report)
        assert report["inserted"] == 0  # The deleted source event stays handled; a genuinely new message remains legal.
    assert not (await service.search(state, "导数定义", [], 4))["memories"]
    assert (await client.get("/api/profile/insights", headers=headers)).json()["insights"] == []


async def test_delete_during_reflection_prevents_stale_write(client):
    user, headers = await _register_login(client, "memory-race")
    _, sid = await _seed_kc_and_chat(uuid.UUID(user))
    await reflect_session({}, user, user, sid, gateway=_FakeGateway())
    item = (await client.get("/api/profile/insights", headers=headers)).json()["insights"][0]
    started, release = asyncio.Event(), asyncio.Event()
    # Queue a genuinely new range; an already completed duplicate should never
    # call the model merely to exercise a race.
    async with tenant_session(user) as session:
        source = await session.get(ChatMessage, uuid.UUID(item["source_message_id"]))
        session.add(ChatMessage(tenant_id=uuid.UUID(user), session_id=uuid.UUID(sid), role="user",
                               content=source.content, meta_json=source.meta_json))
    assert await request_reflection(user, user, sid)

    class SlowGateway(_FakeGateway):
        async def chat(self, req):
            started.set()
            await release.wait()
            return await super().chat(req)

    job = asyncio.create_task(reflect_session({}, user, user, sid, gateway=SlowGateway()))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        assert (await client.delete(f"/api/profile/insights/{item['id']}", headers=headers)).status_code == 204
    finally:
        release.set()
    assert await asyncio.wait_for(job, timeout=10) == "recorded:0"
    async with tenant_session(user) as session:
        assert (await session.scalars(select(LearnerInsight))).all() == []


async def test_hybrid_recall_falls_back_and_discards_results_after_concurrent_control_change(client):
    user, headers = await _register_login(client, "hybrid-memory")
    _, sid = await _seed_kc_and_chat(uuid.UUID(user))
    await reflect_session({}, user, user, sid, gateway=_FakeGateway())
    state = {"user_id": user, "tenant_id": user}

    class Embedder:
        async def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    service = LearnerMemoryService(Embedder(), semantic_enabled=True)
    # A paraphrase with no lexical match is found semantically.
    result = await service.search(state, "瞬间的变化快慢", [], 4)
    assert result["retrieval_mode"] == "hybrid" and result["memories"]

    class BrokenEmbedder:
        async def embed(self, texts):
            raise ValueError("embedding unavailable")

    fallback = await LearnerMemoryService(BrokenEmbedder(), semantic_enabled=True).search(state, "导数定义", [], 4)
    assert fallback["retrieval_mode"] == "lexical" and fallback["memories"]
    started, release = asyncio.Event(), asyncio.Event()

    class SlowEmbedder(Embedder):
        async def embed(self, texts):
            started.set()
            await release.wait()
            return await super().embed(texts)

    pending = asyncio.create_task(LearnerMemoryService(SlowEmbedder(), semantic_enabled=True,
        embedding_namespace=Embedder.__qualname__).search(state, "导数定义", [], 4))
    try:
        await asyncio.wait_for(started.wait(), 10)
        assert (await client.post("/api/preferences/personalization", headers=headers, json={"enabled": False})).status_code == 200
    finally:
        release.set()
    result = await asyncio.wait_for(pending, 10)
    assert result["memory_changed"] and not result["memories"]


async def test_chat_entry_points_recall_the_same_memory_and_ratings_keep_original_style(client):
    user, headers = await _register_login(client, "memory-chat-rating")
    kc_id, old_session = await _seed_kc_and_chat(uuid.UUID(user))
    await reflect_session({}, user, user, old_session, gateway=_FakeGateway())
    async with tenant_session(user) as session:
        course = (await session.get(KnowledgeComponent, uuid.UUID(kc_id))).kb_id
        legacy = ChatMessage(tenant_id=uuid.UUID(user), session_id=uuid.UUID(old_session),
                             role="assistant", content="旧版回答", meta_json={})
        session.add(legacy)
        await session.flush()
        legacy_id = str(legacy.id)

    class Gateway:
        def __init__(self, steps):
            self.steps = iter(steps)
            self.requests = []

        async def chat(self, req):
            self.requests.append(req)
            step = next(self.steps)
            calls = ()
            if isinstance(step, tuple):
                name, arguments = step
                calls = ({"id": f"test-{len(self.requests)}", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(arguments, ensure_ascii=False),
                }},)
            return ChatResult(step if isinstance(step, str) else "", "fixture", "standard", 1, 1, 0, 0,
                              "stub", tool_calls=calls, finish_reason="tool_calls" if calls else "stop")

    app = client._transport.app
    question = "上次关于导数定义，我卡在哪里？"
    assert (await client.put("/api/preferences", headers=headers, json={
        "explanation_style": "rigorous", "verbosity": "detailed",
    })).status_code == 200
    direct = Gateway([("search_learning_memories", {}), "请先看极限定义。"])
    app.state.gateway = direct
    response = await client.post("/api/chat", headers=headers, json={"message": question})
    assert response.status_code == 200
    [done] = [data for event, data in events(response) if event == "done"]
    assert done["session_id"] != old_session
    assert all("严谨、详尽" not in m.content for m in direct.requests[0].messages if m.role == "system")
    profile = next(json.loads(m.content)["profile_context"] for m in direct.requests[0].messages
                   if m.role == "user" and isinstance(m.content, str)
                   and m.content.startswith('{"data_type":'))
    assert "严谨、详尽" in profile["summary"]

    assert (await client.put("/api/preferences", headers=headers, json={
        "explanation_style": "analogy", "verbosity": "concise",
    })).status_code == 200
    course_gateway = Gateway([
        ("search_learning_memories", {}),
        ("search_knowledge_base", {"queries": ["导数定义"]}),
        ("submit_answer", {"answer": "请先看极限定义。"}),
        "finished",
    ])
    app.state.harness.deps.gateway = course_gateway
    course_response = await client.post("/api/chat", headers=headers, json={
        "message": question, "kb_ids": [str(course)], "mode": "fast",
    })
    assert course_response.status_code == 200
    assert any(event == "done" for event, _ in events(course_response)), course_response.text
    for gateway in (direct, course_gateway):
        [recalled] = [json.loads(msg.content)["memories"][0] for msg in gateway.requests[1].messages
                      if msg.role == "tool" and "memories" in msg.content]
        assert recalled["session_id"] == old_session and recalled["kc_id"] == kc_id
        assert recalled["source_message_id"] and "直接把 x=1" in recalled["text"]

    async def rate(message_id):
        result = await client.post("/api/profile/answer-ratings", headers=headers, json={
            "message_id": message_id, "rating": "bad", "reason": "confusing",
        })
        assert result.status_code == 201, result.text
        return result.json()

    first, second = await asyncio.gather(rate(done["message_id"]), rate(done["message_id"]))
    assert first["id"] == second["id"]
    assert first["fingerprint"]["explanation_style"] == "rigorous"
    assert first["fingerprint"]["verbosity"] == "detailed"
    assert (await rate(legacy_id))["fingerprint"]["explanation_style"] is None


async def test_embeddings_survive_a_new_service_and_only_changed_memory_is_encoded_again(client):
    user, headers = await _register_login(client, "memory-embeddings")
    uid = uuid.UUID(user)
    async with tenant_session(user) as session:
        session.add_all(LearnerInsight(tenant_id=uid, user_id=uid, source="chat_reflection",
                                      kind="confused", text=f"第 {i} 个学习观察") for i in range(100))

    class Embedder:
        def __init__(self):
            self.batch_sizes = []

        async def embed(self, texts):
            self.batch_sizes.append(len(texts))
            return [[1.0, 0.0] for _ in texts]

    state = {"tenant_id": user, "user_id": user}
    cold = Embedder()
    result = await LearnerMemoryService(cold, semantic_enabled=True).search(state, "学习观察", [], 4)
    assert result["retrieval_mode"] == "lexical"
    assert cold.batch_sizes == []  # Useful lexical results do not block on cold vector generation.
    # ARQ precomputation uses this same leased operation; finish the durable
    # outbox before measuring a fully warm service.
    async with tenant_session(user) as session:
        pending_ids = (await session.scalars(select(LearnerInsight.id).where(LearnerInsight.user_id == uid))).all()
    warm = Embedder()
    service = LearnerMemoryService(warm, semantic_enabled=True)
    for memory_id in pending_ids:
        await service.precompute_memory(user, user, memory_id)
    warm.batch_sizes.clear()
    assert (await service.search(state, "复习一下", []))["retrieval_mode"] == "hybrid"
    assert warm.batch_sizes == [1]

    insight_id = result["memories"][0]["id"]
    patched = await client.patch(f"/api/profile/insights/{insight_id}", headers=headers, json={"text": "我现在需要看例题"})
    assert patched.status_code == 200
    # Content updates are encoded by the durable worker, independently of an
    # unrelated query that already has useful lexical candidates.
    assert await service.precompute_memory(user, user, insight_id, 2) == "ready"
    await service.search(state, "学习观察", [])
    assert warm.batch_sizes == [1, 1, 1]
