import asyncio

import httpx
import pytest
from eduagents_core.config import Settings
from eduagents_core.gateway.base import ChatMessage, ChatRequest, GatewayError, StreamDelta, Tier
from eduagents_core.gateway.capacity import estimate_request_tokens
from eduagents_core.gateway.openai_gateway import OpenAIGateway
from eduagents_core.gateway.provider_calls import MeteredStream
from openai import AsyncOpenAI


async def test_retry_before_first_stream_token_is_finite_and_partial_stream_is_never_replayed():
    calls = []

    class BrokenBody(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b'data: {"id":"x","object":"chat.completion.chunk","model":"test","choices":[{"index":0,"delta":{"content":"one"},"finish_reason":null}]}\n\n'
            raise httpx.ReadError("controlled stream interruption")

        async def aclose(self):
            self.closed = True

    body = BrokenBody()

    async def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"message": "controlled busy", "type": "server_error"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

    settings = Settings(_env_file=None, gateway_mode="live", standard_api_key="test-key",
                        standard_base_url="https://model.example/v1", standard_model="test",
                        gateway_max_retries=2, gateway_retry_jitter_seconds=0, gateway_replay_fallback_stub=False)
    gateway = OpenAIGateway(settings)
    provider = AsyncOpenAI(api_key="test-key", base_url="https://model.example/v1", max_retries=0,
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    gateway._clients[Tier.standard] = provider
    emitted = []
    try:
        with pytest.raises(GatewayError, match="MODEL_STREAM_INTERRUPTED"):
            async for item in gateway.stream_chat(ChatRequest((ChatMessage("user", "hello"),), max_tokens=32,
                                                             allow_tier_fallback=False)):
                if isinstance(item, StreamDelta):
                    emitted.append(item.text)
        assert emitted == ["one"] and len(calls) == 2 and body.closed
    finally:
        await provider.close()


async def test_cleanup_failure_does_not_mask_primary_stream_error():
    class Broken:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise GatewayError("PRIMARY_STREAM_ERROR", "controlled")

        async def close(self):
            raise ValueError("controlled cleanup failure")

    with pytest.raises(GatewayError, match="PRIMARY_STREAM_ERROR"):
        await anext(MeteredStream(Broken(), None, 0))


async def test_primary_context_is_not_reduced_to_a_smaller_fallback_and_each_attempt_checks_capacity():
    settings = Settings(_env_file=None, standard_model="deepseek-flash", standard_api_key="primary",
                        cheap_model="small", cheap_api_key="fallback", cheap_base_url="https://tiny.example/v1",
                        gateway_model_capabilities={"small": {"context_window": 16000, "max_output_tokens": 4096,
                                                              "default_output_tokens": 2048}})
    gateway = OpenAIGateway(settings)
    request = ChatRequest((ChatMessage("user", "中文" * 40000),), max_tokens=512)
    limits = await gateway.model_limits(request)
    assert limits["context_window"] == 1_000_000 and limits["fallback_limits"][0]["context_window"] == 16000
    from eduagents_core.gateway.capacity import validate_completion
    with pytest.raises(GatewayError, match="MODEL_CONTEXT_LIMIT"):
        validate_completion(settings, {"model": "small", "messages": [message.to_wire() for message in request.messages],
                                       "max_tokens": request.max_tokens})


def test_reasoning_and_tools_are_included_in_estimated_context():
    plain = ChatRequest((ChatMessage("assistant", "reply"),))
    reasoning = ChatRequest((ChatMessage("assistant", "reply", reasoning_content="推理" * 1000),),
                            tools=({"type": "function", "function": {"name": "read", "description": "资料" * 100}},))
    assert estimate_request_tokens(reasoning) >= estimate_request_tokens(plain) + 2000


@pytest.mark.parametrize("guarded", [False, True])
async def test_stream_deadline_survives_resuming_each_delta_in_a_new_task(monkeypatch, guarded):
    from eduagents_core.gateway import provider_quota
    from eduagents_core.harness.gateway import HarnessGateway

    settings = Settings(_env_file=None, gateway_request_timeout_seconds=0.05)
    monkeypatch.setattr(provider_quota, "_model_admission", None)
    gateway = OpenAIGateway(settings)
    closed = False

    async def controlled(request):
        nonlocal closed
        try:
            yield StreamDelta("first")
            await asyncio.Event().wait()
        finally:
            closed = True

    async def check_context():
        return None

    monkeypatch.setattr(gateway, "_stream_request", controlled)
    runtime = HarnessGateway(gateway, settings=settings)
    runtime.context_guard = check_context
    stream = gateway.stream_chat(ChatRequest(messages=()))

    async def next_delta():
        return await runtime._guarded_wait(anext(stream)) if guarded else await anext(stream)

    try:
        async with asyncio.timeout(0.5):
            assert (await next_delta()).text == "first"
            with pytest.raises(GatewayError, match="UPSTREAM_TIMEOUT"):
                await next_delta()
        assert closed
        assert provider_quota.get_model_admission(settings).active == 0
    finally:
        await stream.aclose()


async def test_same_task_stream_completes_within_its_deadline(monkeypatch):
    from eduagents_core.gateway import provider_quota

    settings = Settings(_env_file=None, gateway_request_timeout_seconds=1)
    monkeypatch.setattr(provider_quota, "_model_admission", None)
    gateway = OpenAIGateway(settings)

    async def controlled(request):
        yield StreamDelta("first")
        await asyncio.sleep(0)
        yield StreamDelta("second")

    monkeypatch.setattr(gateway, "_stream_request", controlled)
    assert [item.text async for item in gateway.stream_chat(ChatRequest(messages=()))] == ["first", "second"]
    assert provider_quota.get_model_admission(settings).active == 0


async def test_gateway_stream_cleanup_keeps_the_primary_error(monkeypatch):
    class Broken:
        async def __anext__(self):
            raise GatewayError("PRIMARY_STREAM_ERROR", "controlled")

        async def aclose(self):
            raise ValueError("controlled cleanup failure")

    gateway = OpenAIGateway(Settings(_env_file=None))
    monkeypatch.setattr(gateway, "_stream_request", lambda request: Broken())
    with pytest.raises(GatewayError, match="PRIMARY_STREAM_ERROR"):
        await anext(gateway.stream_chat(ChatRequest(messages=())))


@pytest.mark.parametrize("settlement_fails", [False, True])
async def test_successful_provider_response_finishes_settlement_before_propagating_cancel(monkeypatch, settlement_fails):
    from types import SimpleNamespace

    from eduagents_core.gateway import provider_calls

    started, finish = asyncio.Event(), asyncio.Event()
    released = False

    class Reservation:
        async def settle(self, input_tokens, output_tokens):
            nonlocal released
            assert (input_tokens, output_tokens) == (2, 1)
            started.set()
            await finish.wait()
            if settlement_fails:
                raise ValueError("controlled settlement failure")
            released = True

    reservation = Reservation()

    class Limiter:
        async def reserve(self, **kwargs):
            return reservation

    async def create(**kwargs):
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=2, completion_tokens=1))

    monkeypatch.setattr(provider_calls, "get_provider_limiter", lambda: Limiter())
    client = SimpleNamespace(base_url="https://model.example", api_key="test-key",
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    task = asyncio.create_task(OpenAIGateway(Settings(_env_file=None))._provider_completion(client,
        model="test", messages=[{"role": "user", "content": "hello"}], max_tokens=1))
    try:
        async with asyncio.timeout(0.5):
            await started.wait()
            task.cancel("original cancellation")
            await asyncio.sleep(0)
            assert not task.done()
            finish.set()
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await task
        assert released is not settlement_fails
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_second_cancel_leaves_only_deadline_bounded_settlement(monkeypatch):
    from eduagents_core.gateway import provider_quota

    monkeypatch.setattr(provider_quota, "_SETTLEMENT_TIMEOUT_SECONDS", 0.05)
    started, stopped = asyncio.Event(), asyncio.Event()

    class Reservation:
        async def settle(self, input_tokens, output_tokens):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    task = asyncio.create_task(provider_quota.settle_provider_reservation(Reservation(), 2, 1))
    try:
        async with asyncio.timeout(0.5):
            await started.wait()
            task.cancel("original cancellation")
            await asyncio.sleep(0)
            task.cancel("second cancellation")
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await task
            assert not stopped.is_set()
            await stopped.wait()
    finally:
        await asyncio.gather(task, return_exceptions=True)
