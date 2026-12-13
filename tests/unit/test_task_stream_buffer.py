"""Task progress transport preserves business completion under subscriber pressure."""

import asyncio
from types import SimpleNamespace

import pytest
from eduagents_core.harness.stream_buffer import TaskEventBuffer
from eduagents_core.harness.task import AgentTask, MemoryTaskStore, TaskRecord


def test_state_progress_is_frozen_and_coalesced_only_within_its_attempt():
    buffer = TaskEventBuffer(3, 1024)
    event = {"kind": "state", "state": {"_active_request": "first", "values": []}}
    buffer.publish(event)
    event["state"]["values"].append("later mutation")
    assert buffer.get_nowait()["state"]["values"] == []
    buffer.publish({"kind": "state", "state": {"_active_request": "first", "value": 1}})
    buffer.publish({"kind": "state", "state": {"_active_request": "first", "value": 2}})
    buffer.publish({"kind": "state", "state": {"_active_request": "second", "value": 3}})
    assert len(buffer.events) == 2 and buffer.peak_bytes <= 1024
    assert [buffer.get_nowait()["state"]["value"], buffer.get_nowait()["state"]["value"]] == [2, 3]
    for thread, value in (("child-a", 10), ("child-b", 11)):
        buffer.publish({"kind": "state", "state": {"_active_request": "same", "_context_thread_id": thread, "value": value}})
    assert len(buffer.events) == 2
    assert [buffer.get_nowait()["state"]["value"], buffer.get_nowait()["state"]["value"]] == [10, 11]


async def test_progress_overflow_does_not_cancel_the_owned_confirmable_task():
    release = asyncio.Event()
    store = MemoryTaskStore()

    class ControlledTask(AgentTask):
        async def run(self, thread_id, _payload, *, resume, emit, retry):
            for number in range(100):
                emit({"kind": "tool", "number": number, "text": "progress"})
            await release.wait()
            record = TaskRecord(state={"plan_id": "stable-plan"}, status="awaiting_confirmation",
                                pending={"plan": {"stages": []}})
            await self.store.save(thread_id, record)
            return record

    deps = SimpleNamespace(settings=SimpleNamespace(task_stream_max_events=2, task_stream_max_bytes=128))
    iterator = ControlledTask("plan", deps, store).stream("owned-task")
    event = await anext(iterator)
    assert event["kind"] == "error" and event["code"] == "HARNESS_STREAM_OVERFLOW"
    completion = asyncio.create_task(anext(iterator))
    await asyncio.sleep(0)
    assert not completion.done()
    release.set()
    with pytest.raises(StopAsyncIteration):
        await completion
    record = await store.load("owned-task")
    assert record.status == "awaiting_confirmation" and record.pending == {"plan": {"stages": []}}
    assert record.state["plan_id"] == "stable-plan"


async def test_physical_subscriber_cancellation_keeps_the_previous_cancel_checkpoint_semantics():
    waiting = asyncio.Event()
    store = MemoryTaskStore()

    class ControlledTask(AgentTask):
        async def run(self, thread_id, _payload, *, resume, emit, retry):
            emit({"kind": "state", "state": {"_active_request": "first"}})
            try:
                await waiting.wait()
            except asyncio.CancelledError:
                await self.store.save(thread_id, TaskRecord(state={"checkpoint": "kept"}, status="cancelled"))
                raise

    deps = SimpleNamespace(settings=SimpleNamespace(task_stream_max_events=2, task_stream_max_bytes=128))
    iterator = ControlledTask("plan", deps, store).stream("cancelled-task")
    assert (await anext(iterator))["kind"] == "state"
    await iterator.aclose()
    record = await store.load("cancelled-task")
    assert record.status == "cancelled" and record.state["checkpoint"] == "kept"
