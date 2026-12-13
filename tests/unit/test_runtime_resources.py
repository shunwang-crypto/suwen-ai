import asyncio
import json

import pytest
from eduagents_api.chat_buffer import ChatEventBuffer
from eduagents_core.gateway.base import GatewayError
from eduagents_core.gateway.retry_wait import retry_after_seconds, retry_delay
from eduagents_core.runtime_resources import ResourceMetrics, TaskAdmission


async def test_admission_bounds_waiters_and_cancellation_releases_capacity():
    admission = TaskAdmission(1, 1, 2, observer=ResourceMetrics())
    started, release = asyncio.Event(), asyncio.Event()

    async def work():
        async with admission.slot():
            started.set()
            await release.wait()

    first = asyncio.create_task(work())
    await started.wait()
    waiting = asyncio.create_task(work())
    await asyncio.sleep(0)
    assert (admission.active, admission.waiting, admission.admitted) == (1, 1, 2)
    with pytest.raises(GatewayError, match="HARNESS_OVERLOADED"):
        async with admission.slot():
            pass
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert admission.waiting == 0 and admission.admitted == 1
    release.set()
    await first
    async with admission.slot():
        assert admission.active == 1
    assert admission.admitted == admission.active == admission.waiting == 0


async def test_admission_timeout_does_not_leave_a_waiter_or_slot():
    admission = TaskAdmission(1, 1, 0.01)
    async with admission.slot():
        with pytest.raises(GatewayError, match="HARNESS_QUEUE_TIMEOUT"):
            async with admission.slot():
                pass
        assert admission.waiting == 0 and admission.admitted == 1
    assert admission.admitted == 0


async def test_buffer_coalesces_only_the_same_attempt_and_keeps_control_events():
    buffer = ChatEventBuffer(8, 8192)
    buffer.publish({"event": "session", "data": "{}"})
    for text in ("第一", "部分"):
        buffer.publish({"event": "token", "data": json.dumps({"text": text, "attempt": 0})})
    buffer.publish({"event": "token", "data": json.dumps({"text": "安全回复", "attempt": 1})})
    buffer.publish({"event": "done", "data": "{}"})
    buffer.finish()
    events = [event async for event in buffer.subscribe()]
    assert [event["event"] for event in events] == ["session", "token", "token", "done"]
    assert json.loads(events[1]["data"]) == {"text": "第一部分", "attempt": 0}
    assert json.loads(events[2]["data"])["attempt"] == 1


async def test_slow_subscriber_does_not_block_producer_completion_or_retain_text():
    buffer = ChatEventBuffer(8, 2048)
    complete = asyncio.Event()

    async def producer():
        for _ in range(5000):
            buffer.publish({"event": "token", "data": json.dumps({"text": "x" * 128})})
        complete.set()
        buffer.finish()

    await asyncio.wait_for(producer(), 1)
    assert complete.is_set() and buffer.detached and len(buffer.events) == 1 and buffer.chars < 2048
    events = [event async for event in buffer.subscribe()]
    assert json.loads(events[0]["data"])["code"] == "CHAT_SUBSCRIBER_TOO_SLOW"


async def test_disconnection_drops_only_subscriber_data_and_producer_can_finish():
    buffer = ChatEventBuffer(8, 2048)
    buffer.publish({"event": "session", "data": "{}"})
    subscriber = buffer.subscribe()
    await anext(subscriber)
    await subscriber.aclose()
    for _ in range(5000):
        buffer.publish({"event": "token", "data": json.dumps({"text": "unused"})})
    buffer.finish()
    assert not buffer.events and buffer.chars == 0


def test_retry_after_is_respected_and_jitter_is_bounded():
    class Error:
        response = type("Response", (), {"headers": {"Retry-After": "3"}})()

    assert retry_after_seconds(Error()) == 3
    assert 3 <= retry_delay(1, Error(), jitter=0.25) <= 3.25
    assert retry_delay(3, jitter=0) == 2
