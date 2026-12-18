"""Actual task compaction through SSE, and ARQ MCP tools using the shared clock."""
import json
import uuid
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from eduagents_api import timectl
from eduagents_api.db import tenant_session
from eduagents_api.deps import AuthContext
from eduagents_api.harness_runtime import HarnessRuntime
from eduagents_api.models import Chunk, Document, Plan
from eduagents_api.routers.threads import stream_task_run
from eduagents_core.education.qa import QuestionAnswerTools
from eduagents_core.gateway.base import ChatResult
from eduagents_core.retrieval.base import RetrievalResult, RetrievedChunk
from eduagents_worker import tutor_turns

from ..unit.test_native_agent_tasks import ScriptedModel
from .conftest import requires_services
from .test_insights_flow import _register_login
from .test_tutor_async import tutor_worker  # noqa: F401 -- expose real ARQ fixture

pytestmark = requires_services


def events(response):
    current = None
    for line in response.text.splitlines():
        if line.startswith("event: "):
            current = line[7:]
        elif line.startswith("data: "):
            yield current, json.loads(line[6:])


class CompactionModel:
    def __init__(self):
        self.requests = []
        self.turn_calls = Counter()

    async def chat(self, req):
        self.requests.append(req)
        if req.feature == "harness_compaction":
            return ChatResult("internal compact summary", "controlled", req.tier.value, 2000, 100, 0, 0, "stub")
        self.turn_calls[req.request_id] += 1
        step = self.turn_calls[req.request_id]
        calls = ()
        if step <= 2:
            name, args = ("search_knowledge_base", {"queries": ["missing " + req.request_id]}) if step == 1 else (
                "submit_answer", {"answer": "资料不足", "insufficient_evidence": True})
            calls = ({"id": f"call-{len(self.requests)}", "type": "function", "function": {
                "name": name, "arguments": json.dumps(args)}},)
        return ChatResult("" if calls else "a" * 4000, "controlled", req.tier.value,
                          2000, 1000, 0, 0, "stub", tool_calls=calls)


class EmptyRetrieval:
    async def retrieve(self, *_args, **_kwargs):
        return RetrievalResult([])


@pytest.mark.parametrize("consumer", ["chat", "threads"])
async def test_native_task_compaction_keeps_admission_state_and_reaches_sse_done(client, monkeypatch, consumer):
    user, headers = await _register_login(client, "compaction-sse")
    created = await client.post("/api/kb", headers=headers, json={"name": "教材", "subject": "math"})
    assert created.status_code == 201
    kb_id = created.json()["id"]
    app = client._transport.app
    original = app.state.harness
    settings = original.settings.model_copy(update={"harness_context_window_tokens": 8192})
    monkeypatch.setattr(QuestionAnswerTools, "max_tokens", 1000)
    monkeypatch.setattr(app.state, "answer_cache", None)
    model = CompactionModel()
    runtime = HarnessRuntime(settings, replace(original.deps, settings=settings, gateway=model,
                                               retrieval=EmptyRetrieval(), memory=None))
    await runtime.start()
    statuses = []
    local_id = str(uuid.uuid4())
    thread = runtime.thread_id("qa", user, local_id)
    try:
        app.state.harness = runtime
        for index in range(6):
            question = f"turn {index}:" + "x" * 2500
            if consumer == "chat":
                response = await client.post("/api/chat", headers=headers, json={
                    "message": question, "kb_ids": [kb_id], "mode": "fast",
                    **({"session_id": local_id} if index else {})})
                assert response.status_code == 200
                emitted = list(events(response))
                done = [data for event, data in emitted if event == "done"]
                assert done, response.text
                local_id = done[0]["session_id"]
                thread = runtime.thread_id("chat", user, local_id)
                assert "internal compact summary" not in "".join(
                    data.get("text", "") for event, data in emitted if event == "token")
            else:
                ctx = AuthContext(uuid.UUID(user), uuid.UUID(user), "student", "test")
                response = await stream_task_run(runtime, "qa", thread, ctx, {
                    "query": question, "messages": [{"role": "user", "content": question}],
                    "user_id": user, "tenant_id": user, "request_id": str(uuid.uuid4()),
                    "kb_ids": [kb_id], "owner_ids": [user], "requested_route": "kb"})
                emitted = [(event["event"], json.loads(event["data"])) async for event in response.body_iterator]
                assert any(event == "done" for event, _data in emitted), emitted
            assert not any(event == "error" for event, _data in emitted), emitted
            statuses.extend(data["status"] for event, data in emitted
                            if event == "node_update" and data["node"] == "compaction")
            saved = await runtime.load_task(thread)
            assert saved.state["_context_generation"] == 1 and saved.native_archive
        assert "compacting" in statuses and "done" in statuses
        compact = [req for req in model.requests if req.feature == "harness_compaction"]
        assert compact and all(not req.tools for req in compact)
    finally:
        app.state.harness = original
        await runtime.stop()


async def test_real_arq_tutor_mcp_tools_share_virtual_clock(client, monkeypatch, tutor_worker):  # noqa: F811 -- imported pytest fixture
    user, headers = await _register_login(client, "worker-mcp-clock")
    model = ScriptedModel([
        ("mcp__education__get_due_reviews", {}), ("mcp__education__get_study_schedule", {}),
        ("assess_student_turn", {"stuck_type": "unknown"}),
        ("submit_tutor_reply", {"reply": "你能说出下一步需要的条件吗？"}), "finished",
    ])
    monkeypatch.setattr(tutor_turns, "get_worker_gateway", lambda _settings: model)
    redis = client._transport.app.state.redis
    prior = await redis.get(timectl.OFFSET_KEY)
    async with tenant_session(user) as session:
        session.add(Plan(tenant_id=uuid.UUID(user), user_id=uuid.UUID(user), goal="复习",
                         plan_mode="goal_only", grounding_status="unreferenced", structure_json={"stages": []}))
    try:
        await timectl.set_offset(redis, 60 * 86400)
        path = f"/api/tutor/turns/{uuid.uuid4()}"
        submitted = await client.post(path, headers=headers, json={
            "thread_local_id": str(uuid.uuid4()), "problem": "MCP 初始化", "message": "我还不理解协议"})
        assert submitted.status_code == 202, submitted.text
        await tutor_worker.async_run()
        response = await client.get(path, headers=headers)
        assert response.json()["status"] == "completed", response.text
        assert response.json()["result"]["reply"] == "你能说出下一步需要的条件吗？"
        due = next(json.loads(message.content) for message in model.requests[1].messages if message.role == "tool")
        assert datetime.fromisoformat(due["now"]) > datetime.now(UTC) + timedelta(days=59)
        schedule = json.loads([message.content for message in model.requests[2].messages if message.role == "tool"][-1])
        assert schedule["plans"][0]["schedule"]["current_day"] >= 60
        assert "MCP_UNAVAILABLE" not in str([req.messages for req in model.requests])
    finally:
        if prior is None:
            await redis.delete(timectl.OFFSET_KEY)
        else:
            await redis.set(timectl.OFFSET_KEY, prior)


async def test_native_mcp_search_emits_one_node_and_keeps_checked_sse_citation(client, monkeypatch):
    user, headers = await _register_login(client, "mcp-evidence-delta")
    created = await client.post("/api/kb", headers=headers, json={"name": "协议教材", "subject": "cs"})
    kb_id = created.json()["id"]
    text = "MCP 初始化使用 initialize 方法。"
    async with tenant_session(user) as session:
        doc = Document(tenant_id=uuid.UUID(user), kb_id=uuid.UUID(kb_id), filename="MCP.txt",
                       content_hash="d" * 64, status="ready", published_version=1)
        session.add(doc)
        await session.flush()
        parent = Chunk(tenant_id=uuid.UUID(user), doc_id=doc.id, text=text,
                       content_hash="a" * 64, heading_path="MCP")
        session.add(parent)
        await session.flush()
        child = Chunk(tenant_id=uuid.UUID(user), doc_id=doc.id, parent_id=parent.id, text=text,
                      content_hash="b" * 64, heading_path="MCP", page_start=1)
        session.add(child)
        await session.flush()
        source_id, doc_id = str(child.id), str(doc.id)

    class Retrieval:
        async def retrieve(self, *_args, **_kwargs):
            return RetrievalResult([RetrievedChunk(source_id, text, "MCP", doc_id, 1, 1, 1, "fused",
                payload={"tenant_id": user, "kb_id": kb_id, "document_version": 1})], confident=True)

    model = ScriptedModel([
        ("mcp__education__search_course", {"queries": ["MCP 初始化"]}),
        ("submit_answer", {"answer": text + " [来源 1]", "source_ids": [source_id]}), "finished",
    ])
    app = client._transport.app
    app.state.harness.deps.gateway = model
    app.state.harness.deps.retrieval = Retrieval()
    monkeypatch.setattr(app.state, "answer_cache", None)
    response = await client.post("/api/chat", headers=headers, json={
        "message": "MCP 初始化使用什么方法？", "kb_ids": [kb_id], "mode": "fast"})
    emitted = list(events(response))
    nodes = [data for event, data in emitted if event == "node_update"]
    search_nodes = [node for node in nodes if node["node"] in {"mcp__education__search_course", "search_knowledge_base"}]
    assert [(node["node"], node["source"], node["status"]) for node in search_nodes] == [
        ("mcp__education__search_course", "MCP", "running"), ("mcp__education__search_course", "MCP", "done")]
    assert [data["chunk_id"] for event, data in emitted if event == "citation"] == [source_id]
    [done] = [data for event, data in emitted if event == "done"]
    assert not done["refused"] and not any(event == "error" for event, _data in emitted), emitted
