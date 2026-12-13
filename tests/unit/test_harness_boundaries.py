"""Real pinned SDK runs with controlled providers and lifecycle fault injection."""

import asyncio
import json
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
from deepseek_harness import DeepSeekHarness
from eduagents_core.gateway.base import ChatMessage, ChatRequest, ChatResult, GatewayError
from eduagents_core.harness.gateway import HarnessGateway, _TextBuffer

SCHEMA = {"name": "read_step", "description": "Read an authorized learning step.",
          "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}


class Model:
    def __init__(self, *, tool=True):
        self.tool = tool
        self.requests = []

    async def chat(self, request):
        self.requests.append(request)
        calls = ({"id": "step-call", "type": "function", "function": {
            "name": "read_step", "arguments": "{}"}},) if self.tool and len(self.requests) == 1 else ()
        return ChatResult("" if calls else "finished", "controlled", request.tier.value,
                          1, 1, 0, 0, "stub", tool_calls=calls)


async def task(runtime, handler):
    return await runtime.run_task(ChatRequest(messages=(), max_tokens=512, feature="agent_qa"),
        session_id="a" * 32, archive={}, prompt="Read the learning step.", schemas=[SCHEMA],
        handlers={"read_step": handler}, policy=lambda: "Use authorized tools.")


async def test_sdk_tool_schema_and_execution_call_identity_match_the_model_grant():
    executed, declarations, identities = [], [], []

    class Capture(HarnessGateway):
        async def _model(self, request):
            declarations.append((await request.json())["tools"])
            return await super()._model(request)

        async def _tool(self, request):
            identities.append((await request.json())["call_id"])
            return await super()._tool(request)

    async def read(_args):
        executed.append("read")
        return {"step": "difference quotient"}

    model = Model()
    async with Capture(model) as runtime:
        result = await task(runtime, read)
    assert result.text == "finished" and executed == ["read"]
    assert identities == ["step-call"]
    assert all(set(item) >= {"name", "description", "parameters"} for item in declarations[0])
    assert runtime.metrics["startup_ms"] > 0 and runtime.metrics["archive_bytes"] > 0
    assert runtime._home is runtime._workspace is runtime._runner is None


async def test_sdk_request_with_no_tools_cannot_use_a_globally_registered_tool():
    executed = []

    class Restricted(HarnessGateway):
        async def _model(self, request):
            body = await request.json()
            body["tools"] = []  # Controlled native permission projection at the adapter boundary.
            request._read_bytes = json.dumps(body).encode()
            return await super()._model(request)

    async def read(_args):
        executed.append("unauthorized")
        return {}

    async with Restricted(Model()) as runtime:
        with pytest.raises(GatewayError, match="HARNESS_TOOL_DENIED"):
            await task(runtime, read)
    assert executed == []


async def test_whole_tool_batch_is_validated_before_any_business_execution():
    executed = []

    class InvalidBatch(Model):
        async def chat(self, request):
            result = await super().chat(request)
            return replace(result, tool_calls=(*result.tool_calls, {
                "id": "forbidden", "type": "function", "function": {"name": "delete_plan", "arguments": "{}"}}))

    async def read(_args):
        executed.append("read")
        return {}

    async with HarnessGateway(InvalidBatch()) as runtime:
        with pytest.raises(GatewayError, match="HARNESS_TOOL_DENIED"):
            await task(runtime, read)
    assert executed == []


async def test_repeated_authorized_call_returns_accepted_result_without_reexecuting():
    executed, cached = [], []

    class Repeated(HarnessGateway):
        async def _tool(self, request):
            await super()._tool(request)
            cached.append(dict(self._tool_results))
            return await super()._tool(request)

    async def read(_args):
        executed.append("read")
        return {"accepted": True}

    async with Repeated(Model()) as runtime:
        await runtime.run_task(ChatRequest(messages=(), max_tokens=512), session_id="e" * 32,
            archive={}, prompt="Read the learning step.", schemas=[SCHEMA], handlers={"read_step": read},
            is_complete=lambda: bool(executed))
    assert executed == ["read"] and cached == [{"step-call": {"accepted": True}}]
    assert runtime._tool_results == {}


async def test_closed_runtime_rejects_new_work_without_reopening_resources():
    runtime = HarnessGateway(Model(tool=False))
    await runtime.close()
    with pytest.raises(GatewayError, match="HARNESS_RUNTIME_CLOSED"):
        await task(runtime, lambda _args: None)
    assert runtime._home is runtime._workspace is runtime._runner is None


async def test_close_is_idempotent_and_archive_failure_keeps_the_provider_error():
    class Offline:
        async def chat(self, _request):
            raise GatewayError("PROVIDER_OFFLINE", "controlled provider outage")

    runtime = HarnessGateway(Offline(), settings=SimpleNamespace(harness_archive_max_bytes=1))
    with pytest.raises(GatewayError, match="PROVIDER_OFFLINE"):
        async with runtime:
            await task(runtime, lambda _args: None)
    await asyncio.gather(runtime._close_preserving(None), runtime._close_preserving(None))
    assert runtime.cleanup_errors and runtime._home is runtime._workspace is runtime._runner is None


async def test_cancel_during_sdk_initialization_reaps_the_late_real_process(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = DeepSeekHarness.start

    def delayed_start(harness):
        entered.set()
        assert release.wait(10)
        return original(harness)

    monkeypatch.setattr(DeepSeekHarness, "start", delayed_start)
    runtime = HarnessGateway(Model(tool=False))
    running = asyncio.create_task(task(runtime, lambda _args: None))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        running.cancel()
        await asyncio.sleep(0.05)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, 10)
    finally:
        release.set()
        await runtime.close()
    assert runtime._home is runtime._workspace is runtime._runner is None
    assert runtime._start_task.done()


async def test_checkpoint_failure_closes_the_real_sdk_without_masking_the_error():
    async def failed_checkpoint(_archive):
        raise RuntimeError("checkpoint unavailable")

    runtime = HarnessGateway(Model(tool=False))
    with pytest.raises(RuntimeError, match="checkpoint unavailable"):
        async with runtime:
            await runtime.run_task(ChatRequest(messages=(), max_tokens=512), session_id="c" * 32,
                archive={}, prompt="Explain differentiation.", schemas=[], handlers={}, checkpoint=failed_checkpoint)
    assert runtime._home is runtime._workspace is runtime._runner is None


async def test_real_session_restore_failure_closes_resources(monkeypatch):
    from deepseek_harness.client import HarnessClient

    first = HarnessGateway(Model(tool=False))
    async with first:
        await task(first, lambda _args: None)
    assert first.native_archive

    def failed_resume(_client, _session):
        raise RuntimeError("session restore unavailable")

    monkeypatch.setattr(HarnessClient, "resume_session", failed_resume)
    runtime = HarnessGateway(Model(tool=False))
    with pytest.raises(RuntimeError, match="session restore unavailable"):
        async with runtime:
            await runtime.run_task(ChatRequest(messages=(), max_tokens=512), session_id="a" * 32,
                archive=first.native_archive, prompt="Continue differentiation.", schemas=[], handlers={})
    assert runtime._home is runtime._workspace is runtime._runner is None


async def test_partial_provider_stream_failure_is_not_a_success_and_closes_resources():
    from eduagents_core.gateway.base import StreamDelta

    class BrokenStream:
        async def stream_chat(self, _request):
            yield StreamDelta("partial answer")
            raise GatewayError("PROVIDER_STREAM_LOST", "controlled disconnect")

    runtime = HarnessGateway(BrokenStream())
    request = ChatRequest(messages=(ChatMessage("system", "Explain clearly."), ChatMessage("user", "Explain differentiation.")))
    deltas = []
    with pytest.raises(GatewayError, match="PROVIDER_STREAM_LOST"):
        async with runtime:
            runtime.configure_chat(request, session_id="d" * 32, archive={}, checkpoint=None, context_window=1_000_000)
            async for item in runtime.stream_chat(request):
                deltas.append(item.text)
    assert "partial answer" in "".join(deltas)
    assert runtime._home is runtime._workspace is runtime._runner is None


async def test_chat_projection_uses_its_input_identity_with_later_user_messages():
    runtime = HarnessGateway(Model(tool=False))
    runtime._chat_input_id = "owned-current-input"
    original = ChatMessage("user", "actual request")
    reference = ChatMessage("user", "reference data")
    runtime._chat_overlay, runtime._chat_seed = original, (reference,)
    native = (ChatMessage("user", '{"host_input_id":"owned-current-input"}'),
              ChatMessage("assistant", "tool request"), ChatMessage("user", "unrelated SDK notice"))
    projected = runtime._project_chat(native, [])
    assert projected == (reference, original, *native[1:])


def test_one_million_context_compaction_uses_a_separate_adaptive_output_budget():
    runtime = HarnessGateway(Model(tool=False))
    runtime.context_window = 1_000_000
    assert runtime._compaction_budget() == 62_500
    assert runtime._compaction_budget((ChatMessage("user", "small history"),)) == 512
    runtime._model_limits = {"max_output_tokens": 8192}
    assert runtime._compaction_budget() == 8192


async def test_slow_native_subscriber_has_a_bounded_coalescing_buffer():
    from eduagents_core.gateway.base import StreamDelta

    buffer = _TextBuffer(10)
    await buffer.put(StreamDelta("12345"))
    await buffer.put(StreamDelta("67890"))
    assert buffer.peak_chars == 10
    with pytest.raises(GatewayError, match="HARNESS_SLOW_CONSUMER"):
        await buffer.put(StreamDelta("x"))
    assert (await buffer.get()).text == "1234567890" and buffer.empty()
