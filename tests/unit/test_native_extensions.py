"""Real SDK process, official native plugins and standard MCP wire protocol."""
import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from eduagents_core.config import Settings
from eduagents_core.gateway.base import GatewayError
from eduagents_core.harness.gateway import HarnessGateway
from eduagents_core.harness.mcp_server import EducationMCP, MCPListener
from eduagents_core.harness.runtime_manager import RuntimeManager
from eduagents_core.harness.task import TaskRecord
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .test_dsh_runtime import Gateway, request
from .test_dsh_runtime import call as original_call


def call(name, args):
    result = original_call(name, args)
    return replace(result, tool_calls=({**result.tool_calls[0], "function": {
        "name": name, "arguments": json.dumps(args)}},))


SCHEMA = {"name": "list_courses", "description": "Authorized courses", "parameters": {
    "type": "object", "properties": {}, "additionalProperties": False}}


async def test_independent_standard_mcp_client_negotiates_discovers_calls_and_checks_auth():
    async def auth(req):
        if req.headers.get("authorization") != "Bearer test-only":
            raise ValueError("unauthorized")
        return "user-a"

    async def dispatch(identity, name, args):
        assert identity == "user-a" and name == "list_courses" and args == {}
        return {"courses": [{"id": "course-a", "name": "AI Agent"}]}

    listener = MCPListener(EducationMCP([SCHEMA], dispatch, auth))
    try:
        await listener.start()
        async with httpx.AsyncClient() as client:
            assert (await client.post(listener.url, json={})).status_code == 401
        async with streamable_http_client(listener.url, http_client=httpx.AsyncClient(
                headers={"Authorization": "Bearer test-only"})) as (read, write, _):
            async with ClientSession(read, write) as client:
                initialized = await client.initialize()
                assert initialized.serverInfo.name == "suwen-education"
                assert [tool.name for tool in (await client.list_tools()).tools] == ["list_courses"]
                result = await client.call_tool("list_courses", {})
                assert not result.isError and result.structuredContent["courses"][0]["name"] == "AI Agent"
                assert (await client.call_tool("list_courses", {"user_id": "other"})).isError
    finally:
        await listener.close()


async def test_real_native_mcp_and_two_skills_use_official_dispatch_and_progressive_loading():
    replies = [call("skill", {"name": "mistake-remediation"}),
               replace(call("mcp__education__list_courses", {}), tool_calls=({
                   **call("mcp__education__list_courses", {}).tool_calls[0], "id": "mcp-call"},)),
               replace(call("skill", {"name": "adaptive-learning-plan"}), tool_calls=({
                   **call("skill", {"name": "adaptive-learning-plan"}).tool_calls[0], "id": "second-skill"},)),
               "Native integration finished"]
    model = Gateway(replies)
    events, invoked = [], []

    async def courses(args):
        invoked.append(args)
        return {"courses": [{"id": "course-a", "name": "AI Agent"}]}

    async with HarnessGateway(model) as runtime:
        runtime.configure_extensions([SCHEMA], {"list_courses": courses}, events.append)
        req = request("Analyze my mistakes and draft a three-day plan")
        runtime.configure_chat(req, session_id="e" * 32, archive={}, checkpoint=None, context_window=1_000_000)
        result = await runtime.chat(req)
        assert result.text == "Native integration finished"
        assert runtime.native_archive and runtime._harness is not None
        assert invoked == [{}]
        assert {"skill", "mcp__education__list_courses"} <= {
            tool["function"]["name"] for tool in model.requests[0].tools}
        first = json.dumps([message.content for message in model.requests[0].messages], ensure_ascii=False)
        assert "available_skills" in first and "mistake-remediation" in first
        assert "区分概念混淆" not in first
        assert "区分概念混淆" in json.dumps([message.content for message in model.requests[1].messages], ensure_ascii=False)
        assert {event["source"] for event in events if event.get("kind") == "tool"} == {"MCP", "Native"}
        assert not {"bash", "read_file", "set_working_directory"} & {
            tool["function"]["name"] for tool in model.requests[0].tools}


async def test_manager_reuses_turns_resets_grants_and_restores_after_eviction():
    settings = Settings(_env_file=None, harness_runtime_idle_seconds=0.1)
    manager = RuntimeManager(settings)
    manager.start()
    model = Gateway(["first", "second", "restored"])
    record = TaskRecord(state={"_context_generation": 0}, native_session_id="f" * 32)
    first_runtime = None
    try:
        for index in range(2):
            req = replace(request(f"turn-{index}"), request_id=f"request-{index}")
            async with manager.lease(gateway=model, record=record, thread_id="chat:user-a:one",
                                     request=req, schemas=[]) as runtime:
                if first_runtime is None:
                    first_runtime = runtime
                else:
                    assert runtime is first_runtime
                runtime.configure_chat(req, session_id=record.native_session_id, archive=record.native_archive,
                                       checkpoint=None, context_window=1_000_000)
                await runtime.chat(req)
                record.native_archive = runtime.native_archive
                assert runtime._calls == 1 and len(runtime._results) == 1
            assert runtime._req is None and runtime._checkpoint is None and runtime._tools == {}
            assert runtime._harness is not None
        await asyncio.sleep(0.35)
        assert first_runtime._harness is None and not manager.entries
        req = request("after eviction")
        async with manager.lease(gateway=model, record=record, thread_id="chat:user-a:one",
                                 request=req, schemas=[]) as restored:
            assert restored is not first_runtime
            restored.configure_chat(req, session_id=record.native_session_id, archive=record.native_archive,
                                    checkpoint=None, context_window=1_000_000)
            assert (await restored.chat(req)).text == "restored"
            assert "turn-0" in json.dumps([m.content for m in model.requests[-1].messages])
    finally:
        await manager.close()


async def test_native_skill_rejects_unregistered_name():
    model = Gateway([call("skill", {"name": "../../secret"}), "rejected"])
    async with HarnessGateway(model) as runtime:
        req = request("load a skill")
        runtime.configure_chat(req, session_id="a" * 32, archive={}, checkpoint=None, context_window=1_000_000)
        await runtime.chat(req)
        assert "EDUCATION_TOOL_DENIED" in json.dumps([m.content for m in model.requests[-1].messages])


async def test_context_revocation_cancels_real_native_mcp_before_next_model_request():
    started, revoked, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def guard():
        if revoked.is_set():
            raise GatewayError("HARNESS_CONTEXT_INVALIDATED", "context revoked")

    async def courses(args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    model = Gateway([call("mcp__education__list_courses", {})])
    async with HarnessGateway(model) as runtime:
        runtime.context_guard = guard
        runtime.configure_extensions([SCHEMA], {"list_courses": courses})
        req = request("courses")
        runtime.configure_chat(req, session_id="b" * 32, archive={}, checkpoint=None, context_window=1_000_000)
        task = asyncio.create_task(runtime.chat(req))
        await asyncio.wait_for(started.wait(), 10)
        revoked.set()
        with pytest.raises(GatewayError, match="context revoked"):
            await task
        await asyncio.wait_for(cancelled.wait(), 5)
        assert len(model.requests) == 1 and runtime._harness is None


async def test_real_native_compaction_with_mcp_and_skill_survives_idle_eviction():
    from eduagents_core.gateway.base import ChatMessage, ChatRequest, ChatResult, StreamDelta

    class Model(Gateway):
        async def chat(self, req):
            self.requests.append(req)
            if req.feature == "harness_compaction":
                return ChatResult("compact summary", "fake", req.tier.value, 2000, 100, 0, 0, "stub")
            if len(self.requests) == 1:
                return call("skill", {"name": "course-grounded-qa"})
            if len(self.requests) == 2:
                return replace(call("mcp__education__list_courses", {}), tool_calls=({
                    **call("mcp__education__list_courses", {}).tool_calls[0], "id": "mcp-after-skill"},))
            return ChatResult("a" * 4000, "fake", req.tier.value, 2000, 1000, 0, 0, "stub")

    model = Model()
    settings = Settings(_env_file=None, harness_context_window_tokens=8192)
    manager = RuntimeManager(settings)
    record = TaskRecord(native_session_id="c" * 32)

    async def courses(_args):
        return {"courses": [{"name": "AI Agent", "description": "material " * 250}]}

    try:
        for index in range(6):
            req = ChatRequest(messages=(ChatMessage("system", "host policy"),
                ChatMessage("user", f"turn {index}:" + "x" * 2500)), request_id=str(index), max_tokens=1000)
            async with manager.lease(gateway=model, record=record, thread_id="chat:compaction", request=req,
                                     schemas=[], mcp_schemas=[SCHEMA]) as runtime:
                runtime.configure_extensions([SCHEMA], {"list_courses": courses})
                runtime.configure_chat(req, session_id=record.native_session_id, archive=record.native_archive,
                                       checkpoint=None, context_window=8192)
                events = [item async for item in runtime.stream_chat(req)]
                assert "compact summary" not in "".join(item.text for item in events if isinstance(item, StreamDelta))
                record.native_archive = runtime.native_archive
            if index == 4:
                await manager.close()
                manager = RuntimeManager(settings)
        compact = [req for req in model.requests if req.feature == "harness_compaction"]
        assert compact and all(not req.tools and req.max_tokens <= 512 for req in compact)
        assert "compact summary" in str([m.content for m in model.requests[-1].messages])
        assert len({req.billing_reference for req in model.requests}) == len(model.requests)
    finally:
        await manager.close()


async def test_native_mcp_output_limit_is_visible_and_private_client_cannot_replay_a_turn():
    settings = Settings(_env_file=None, harness_tool_output_max_chars=1024)

    async def oversized(_args):
        return {"courses": ["x" * 2048]}

    model = Gateway([call("mcp__education__list_courses", {}), "limited"])
    async with HarnessGateway(model, settings=settings) as runtime:
        req = request("bounded read")
        runtime.configure_extensions([SCHEMA], {"list_courses": oversized})
        runtime.configure_chat(req, session_id="d" * 32, archive={}, checkpoint=None, context_window=1_000_000)
        await runtime.chat(req)
        assert "MCP_OUTPUT_LIMIT" in str([message.content for message in model.requests[-1].messages])
        # Even with the transport credential, a separate client has no second
        # execution grant for the already consumed native call.
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {runtime._token}"}) as http:
            async with streamable_http_client(runtime._mcp_listener.url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    result = await client.call_tool("list_courses", {})
                    assert result.isError and "HARNESS_TOOL_DENIED" in result.content[0].text


async def test_native_mcp_timeout_degrades_with_an_error_and_cancels_handler():
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def delayed(_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    settings = Settings(_env_file=None, harness_mcp_timeout_seconds=0.2)
    model = Gateway([call("mcp__education__list_courses", {}), "service unavailable"])
    async with HarnessGateway(model, settings=settings) as runtime:
        req = request("timed read")
        runtime.configure_extensions([SCHEMA], {"list_courses": delayed})
        runtime.configure_chat(req, session_id="1" * 32, archive={}, checkpoint=None, context_window=1_000_000)
        assert (await runtime.chat(req)).text == "service unavailable"
        await asyncio.wait_for(cancelled.wait(), 3)
        assert started.is_set()
        assert any(message.role == "tool" and ("TIMEOUT" in message.content or "timed out" in message.content)
                   for message in model.requests[-1].messages)


@pytest.mark.parametrize("transport", ["MCP", "Host"])
async def test_native_business_tool_has_one_lifecycle_and_keeps_evidence_delta(transport):
    from eduagents_core.education.context import EducationDeps
    from eduagents_core.education.mcp import capabilities
    from eduagents_core.education.toolkit import EducationTools
    from eduagents_core.retrieval.base import RetrievalResult, RetrievedChunk

    class Retrieval:
        async def retrieve(self, *_args, **_kwargs):
            return RetrievalResult([RetrievedChunk("chunk-a", "MCP uses initialize", "MCP protocol", "doc-a",
                1, 1, 1, "fused", payload={"tenant_id": "tenant-a", "kb_id": "kb-a"})], confident=True)

    name = "mcp__education__search_course" if transport == "MCP" else "search_knowledge_base"
    model = Gateway([call(name, {"queries": ["MCP initialize"]}), "finished"])
    settings = Settings(_env_file=None)
    events = []
    record = TaskRecord(state={"user_id": "user-a", "tenant_id": "tenant-a", "kb_ids": ["kb-a"]}, status="running")
    tools = EducationTools(EducationDeps(settings, model, retrieval=Retrieval()), record, events.append)
    tools.add_evidence_tools(kb=True, web=False)
    mcp_schemas, mcp_handlers = capabilities(tools)
    async with HarnessGateway(model, settings=settings) as runtime:
        runtime.configure_extensions(mcp_schemas, mcp_handlers, events.append)
        req = request("MCP initialize")
        runtime.configure_chat(req, session_id="2" * 32, archive={}, checkpoint=None, context_window=1_000_000,
                               schemas=tools.schemas, handlers=tools.handlers)
        await runtime.chat(req)
    lifecycle = [event for event in events if event["kind"] == "tool"]
    assert [(event["tool"], event["source"], event["status"]) for event in lifecycle] == [
        (name, transport, "running"), (name, transport, "done")]
    assert lifecycle[-1]["delta"]["evidences"][0]["chunk_id"] == "chunk-a"
    assert "chunk-a" in record.state["_evidence_registry"]
    assert any(event["kind"] == "trace" for event in events)


async def test_failed_mcp_projection_does_not_publish_successful_business_evidence_delta():
    from eduagents_core.education.context import EducationDeps
    from eduagents_core.education.mcp import capabilities
    from eduagents_core.education.toolkit import EducationTools
    from eduagents_core.retrieval.base import RetrievalResult, RetrievedChunk

    class Retrieval:
        async def retrieve(self, *_args, **_kwargs):
            return RetrievalResult([RetrievedChunk("large", "material " * 500, "教材", "doc-a", 1, 1, 1,
                "fused", payload={"tenant_id": "tenant-a", "kb_id": "kb-a"})], confident=True)

    settings = Settings(_env_file=None, harness_tool_output_max_chars=1024)
    model = Gateway([call("mcp__education__search_course", {"queries": ["material"]}), "unavailable"])
    events = []
    record = TaskRecord(state={"user_id": "user-a", "tenant_id": "tenant-a", "kb_ids": ["kb-a"]}, status="running")
    tools = EducationTools(EducationDeps(settings, model, retrieval=Retrieval()), record, events.append)
    tools.add_evidence_tools(kb=True, web=False)
    specs, handlers = capabilities(tools)
    async with HarnessGateway(model, settings=settings) as runtime:
        runtime.configure_extensions(specs, handlers, events.append)
        req = request("material")
        runtime.configure_chat(req, session_id="3" * 32, archive={}, checkpoint=None, context_window=1_000_000)
        await runtime.chat(req)
    lifecycle = [event for event in events if event["kind"] == "tool"]
    assert [event["status"] for event in lifecycle] == ["running", "failed"]
    assert lifecycle[-1]["delta"] == {}
    assert "MCP_OUTPUT_LIMIT" in str([message.content for message in model.requests[-1].messages])


async def test_parent_capture_does_not_swallow_child_agent_prefetch_events():
    from eduagents_core.education.context import EducationDeps
    from eduagents_core.education.toolkit import EducationTools, schema
    from eduagents_core.harness.tool_policy import capture_tool_feedback

    events = []
    child = EducationTools(EducationDeps(Settings(_env_file=None), Gateway()), TaskRecord(status="running"), events.append)

    async def read(_args):
        return {"context": "child authorized context"}

    child.add(schema("read_child_context", "Read child context", {}), read)
    with capture_tool_feedback(read) as parent_delta:
        # A child task inherits ContextVars, but has its own wrapped handler.
        # Its prefetch is an independent lifecycle, not the parent's projection.
        await asyncio.create_task(child.handlers["read_child_context"]({}))
    assert [(event["tool"], event["status"]) for event in events] == [
        ("read_child_context", "running"), ("read_child_context", "done")]
    assert parent_delta == {}
