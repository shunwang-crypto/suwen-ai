import json

import pytest
from eduagents_core.gateway.base import ChatMessage, ChatRequest, ChatResult, StreamDelta

from scripts.native_live_gateway import ObservedGateway


@pytest.mark.parametrize("streaming", [False, True])
async def test_observation_preserves_request_result_and_hides_sensitive_content(streaming):
    secret = "do-not-record-secret-content"
    request = ChatRequest(messages=(ChatMessage("user", secret),), request_id="safe-request", tools=({
        "type": "function", "function": {"name": "read_memory", "description": secret,
            "parameters": {"type": "object"}}},))
    result = ChatResult(secret, "real-model", "standard", 1, 2, 0.1, 7, "live", tool_calls=({
        "id": "safe-id", "function": {"name": "read_memory", "arguments": secret}},))

    class Gateway:
        closed = False

        async def chat(self, req):
            assert req is request
            return result

        async def stream_chat(self, req):
            assert req is request
            try:
                yield StreamDelta(secret)
                yield result
            finally:
                self.closed = True

    events, gateway = [], Gateway()
    observed = ObservedGateway(gateway, events.append)
    if streaming:
        items = [item async for item in observed.stream_chat(request)]
        assert items[-1] is result and gateway.closed
    else:
        assert await observed.chat(request) is result
    assert secret not in json.dumps(events)
    assert events[-1]["tool_calls"] == ["read_memory"]
    assert events[-1]["cost_cny"] == 0.1


async def test_cleanup_failure_does_not_mask_original_provider_failure():
    from eduagents_core.gateway.base import GatewayError

    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise GatewayError("UPSTREAM_TIMEOUT", "controlled timeout")

        async def aclose(self):
            raise RuntimeError("controlled cleanup failure")

    class Gateway:
        def stream_chat(self, _req):
            return Stream()

    events = []
    observed = ObservedGateway(Gateway(), events.append)
    with pytest.raises(GatewayError, match="UPSTREAM_TIMEOUT"):
        _ = [item async for item in observed.stream_chat(ChatRequest(messages=()))]
    assert events[-1]["stage"] == "model_cleanup_failure"
