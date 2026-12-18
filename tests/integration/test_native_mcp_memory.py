"""Real PostgreSQL, SDK and MCP: domain reads and persistent context revocation."""
import asyncio
import json
import os
import uuid
from dataclasses import replace

import httpx
import pytest
from eduagents_api.db import tenant_session
from eduagents_api.models import KnowledgeBase
from eduagents_core.gateway.base import ChatMessage, ChatRequest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ..unit.test_dsh_runtime import Gateway
from ..unit.test_native_extensions import call
from .conftest import requires_services
from .test_insights_flow import _register_login
from .test_memory_context import ExactMemory, observation, runtime_for, seed_memories

pytestmark = requires_services


async def test_public_standard_mcp_reads_real_courses_and_rejects_other_user_inputs(client):
    user, headers = await _register_login(client, "mcp-domain")
    other, _ = await _register_login(client, "mcp-other")
    for owner, name in ((user, "authorized AI Agent"), (other, "other private course")):
        async with tenant_session(owner) as session:
            session.add(KnowledgeBase(tenant_id=uuid.UUID(owner), name=name, subject="cs"))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=client._transport.app), headers=headers)
    async with http, streamable_http_client("http://test/mcp", http_client=http) as (read, write, _):
        async with ClientSession(read, write) as mcp:
            await mcp.initialize()
            names = {tool.name for tool in (await mcp.list_tools()).tools}
            assert {"search_course", "search_learning_memories", "get_recent_mistakes"} <= names
            result = await mcp.call_tool("list_courses", {})
            assert not result.isError
            assert [course["name"] for course in result.structuredContent["courses"]] == ["authorized AI Agent"]
            assert (await mcp.call_tool("list_courses", {"user_id": other})).isError
            assert (await mcp.call_tool("get_plan_progress", {"plan_id": str(uuid.uuid4())})).isError


async def test_public_mcp_all_domain_views_read_persisted_data_and_preferences(client):
    from eduagents_api.models import (
        Attempt,
        ErrorItem,
        KnowledgeComponent,
        MasteryRecord,
        Plan,
        Question,
        Quiz,
        UserPreference,
    )
    user, headers = await _register_login(client, "mcp-all-views")
    uid = uuid.UUID(user)
    async with tenant_session(user) as session:
        kb = KnowledgeBase(tenant_id=uid, name="AI Agent", subject="cs")
        session.add(kb)
        await session.flush()
        kc = KnowledgeComponent(tenant_id=uid, kb_id=kb.id, canonical_name="MCP 协议")
        quiz = Quiz(tenant_id=uid, user_id=uid, kb_id=kb.id, title="MCP 小测")
        session.add_all([kc, quiz])
        await session.flush()
        question = Question(tenant_id=uid, quiz_id=quiz.id, type="short", stem="MCP 初始化方法？",
                            answer="initialize", kc_ids=[str(kc.id)])
        session.add(question)
        await session.flush()
        attempt = Attempt(tenant_id=uid, user_id=uid, question_id=question.id, response="tools/list", is_correct=False)
        session.add(attempt)
        await session.flush()
        plan = Plan(tenant_id=uid, user_id=uid, kb_id=kb.id, goal="掌握 MCP", plan_mode="course_bound",
                    grounding_status="kb_grounded", structure_json={"stages": []})
        session.add_all([plan, ErrorItem(tenant_id=uid, user_id=uid, question_id=question.id,
            kc_ids=[str(kc.id)], source_attempt_id=attempt.id),
            MasteryRecord(tenant_id=uid, user_id=uid, kc_id=kc.id, p_mastery=0.2, confidence=0.7),
            UserPreference(user_id=uid, tenant_id=uid, verbosity="concise", daily_minutes=30)])
        await session.flush()
        plan_id = str(plan.id)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=client._transport.app), headers=headers)
    async with http, streamable_http_client("http://test/mcp", http_client=http) as (read, write, _):
        async with ClientSession(read, write) as mcp:
            await mcp.initialize()
            for name in ("get_learning_profile", "get_learning_preferences", "get_recent_mistakes",
                         "get_assessment_results", "get_weak_concepts", "get_due_reviews",
                         "list_learning_plans", "list_pending_tasks", "get_study_schedule", "get_plan_progress"):
                result = await mcp.call_tool(name, {"plan_id": plan_id} if name == "get_plan_progress" else {})
                assert not result.isError, (name, result.content)
            profile = await mcp.call_tool("get_learning_profile", {})
            assert profile.structuredContent["concepts"][0]["p_mastery"] == 0.2
            preferences = await mcp.call_tool("get_learning_preferences", {})
            assert preferences.structuredContent["preferences"]["daily_minutes"] == 30


async def test_native_mcp_registers_dependencies_and_only_revoked_idle_session_is_destroyed(client):
    user, headers = await _register_login(client, "mcp-memory")
    ids, _ = await seed_memories(user)
    model = Gateway([call("mcp__education__search_learning_memories", {"query": "a"}), "first",
                     call("mcp__education__search_learning_memories", {"query": "b"}), "independent",
                     "independent second", "rebuilt"])
    runtime = await runtime_for(client, ExactMemory({"a": observation(ids[0]), "b": observation(ids[1])}), model)
    threads = [runtime.thread_id("chat", user, str(uuid.uuid4())) for _ in range(2)]

    async def turn(thread, marker):
        req = ChatRequest(messages=(ChatMessage("user", marker),), user_id=user, tenant_id=user,
                          request_id=marker, max_tokens=1000)
        return [item async for item in runtime.stream_chat(req, thread_id=thread)]

    try:
        await turn(threads[0], "first")
        await turn(threads[1], "independent")
        records = [await runtime.load_task(thread) for thread in threads]
        assert records[0].state["_memory_dependencies"] == {ids[0]: 1}
        assert records[1].state["_memory_dependencies"] == {ids[1]: 1}
        cached = {key[2]: entry.runtime for key, entry in runtime.runtime_manager.entries.items()}
        assert (await client.delete(f"/api/profile/insights/{ids[0]}", headers=headers)).status_code == 204
        async with asyncio.timeout(5):
            while cached[threads[0]]._harness is not None:
                await asyncio.sleep(0.05)
        await cached[threads[0]].close()
        assert not cached[threads[0]].native_archive
        assert cached[threads[1]]._harness is not None
        await turn(threads[1], "independent second")
        assert next(entry.runtime for key, entry in runtime.runtime_manager.entries.items()
                    if key[2] == threads[1]) is cached[threads[1]]
        await turn(threads[0], "rebuilt")
        assert "SENTINEL" not in str([message.content for message in model.requests[-1].messages])
    finally:
        await runtime.stop()


@pytest.mark.skipif(os.environ.get("EDUAGENTS_LIVE_NATIVE_SMOKE") != "1", reason="Explicit paid-model opt-in required")
async def test_live_native_model_selects_skill_and_mcp_on_real_test_domain_data(client):
    from eduagents_api.harness_runtime import HarnessRuntime
    from eduagents_core.gateway import OpenAIGateway
    from eduagents_core.gateway.base import ChatResult

    user, _ = await _register_login(client, "native-live")
    async with tenant_session(user) as session:
        session.add(KnowledgeBase(tenant_id=uuid.UUID(user), name="AI Agent 应用开发", subject="cs"))
    original = client._transport.app.state.harness
    settings = original.settings.model_copy(update={"gateway_mode": "live", "education_prompt_version": "edu-v3"})
    if not settings.standard_api_key:
        pytest.skip("No platform credential")
    gateway = OpenAIGateway(settings, usage_sink=original.deps.gateway._sink,
                           budget_guard=original.deps.gateway._guard)
    from scripts.native_live_gateway import ObservedGateway
    observed = ObservedGateway(gateway, lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
    runtime = HarnessRuntime(settings, replace(original.deps, settings=settings, gateway=observed))
    await runtime.start()
    try:
        req = ChatRequest(messages=(ChatMessage("system", "你是教育助手。Skill 策略按需加载，MCP 用于读取真实业务数据。"),
            ChatMessage("user", "我想用三天复习 AI Agent 应用开发，每天只有30分钟。请先查看我已有的课程和近期错题，"
                        "使用适合的教学 Skill 给出简短建议。没有错题就明确说没有数据。仅建议，不正式发布计划。")),
            user_id=user, tenant_id=user, request_id="native-live-smoke", max_tokens=1500)
        items = [item async for item in runtime.stream_chat(req, thread_id=runtime.thread_id("chat", user, str(uuid.uuid4())))]
        tools = {item.get("tool") for item in items if isinstance(item, dict) and item.get("kind") == "tool"}
        assert "skill" in tools and any(name and name.startswith("mcp__education__") for name in tools)
        assert any(isinstance(item, ChatResult) and item.text for item in items)
        print({"live_model": settings.standard_model, "tool_names": sorted(tools),
               "answer_chars": sum(len(item.text) for item in items if isinstance(item, ChatResult))})
    finally:
        await runtime.stop()


async def test_native_preferences_update_invalidates_only_profile_dependent_runtime(client):
    user, headers = await _register_login(client, "mcp-preference-change")
    assert (await client.put("/api/preferences", headers=headers, json={"daily_minutes": 30})).status_code == 200
    model = Gateway([call("mcp__education__get_learning_preferences", {}), "personalized", "unrelated"])
    original = client._transport.app.state.harness
    from eduagents_api.harness_runtime import HarnessRuntime
    runtime = HarnessRuntime(original.settings, replace(original.deps, gateway=model))
    await runtime.start()
    threads = [runtime.thread_id("chat", user, str(uuid.uuid4())) for _ in range(2)]
    try:
        for index, thread in enumerate(threads):
            req = ChatRequest(messages=(ChatMessage("user", "review"),), user_id=user, tenant_id=user,
                              request_id=f"initial-{index}", max_tokens=1000)
            _ = [item async for item in runtime.stream_chat(req, thread_id=thread)]
        before = [await runtime.load_task(thread) for thread in threads]
        assert before[0].state["_profile_context_used"]
        assert not before[1].state["_profile_context_used"]
        assert (await client.put("/api/preferences", headers=headers, json={"daily_minutes": 45})).status_code == 200
        after = [await runtime.load_task(thread) for thread in threads]
        assert after[0].state["_context_generation"] == before[0].state["_context_generation"] + 1
        assert not after[0].native_archive
        assert after[1].native_archive == before[1].native_archive
        assert after[1].native_session_id == before[1].native_session_id
    finally:
        await runtime.stop()
