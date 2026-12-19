"""Actual native SDK and AnyIO disconnect cancellation finish durable cleanup."""

import asyncio

import anyio
import pytest
from eduagents_core.config import Settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.harness.cleanup import complete_cleanup
from eduagents_core.harness.gateway import HarnessGateway
from eduagents_core.harness.task import AgentTask, MemoryTaskStore


async def test_repeated_asyncio_cancel_waits_for_cleanup_then_propagates():
    entered, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def cleanup():
        entered.set()
        await release.wait()
        completed.set()

    running = asyncio.create_task(complete_cleanup(cleanup()))
    await entered.wait()
    running.cancel()
    await asyncio.sleep(0)
    running.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert completed.is_set()


async def test_anyio_cancel_scope_waits_for_native_checkpoint_and_real_sdk_close(monkeypatch):
    entered, stored = asyncio.Event(), asyncio.Event()
    runtimes = []
    original = HarnessGateway.__init__

    def capture(self, *args, **kwargs):
        original(self, *args, **kwargs)
        runtimes.append(self)

    monkeypatch.setattr(HarnessGateway, "__init__", capture)

    class BlockedModel:
        async def chat(self, _request):
            entered.set()
            await asyncio.Event().wait()

    class SlowStore(MemoryTaskStore):
        async def save(self, thread, record):
            if record.status == "failed":
                await asyncio.sleep(0.03)
                stored.set()
            await super().save(thread, record)

    store = SlowStore()
    deps = EducationDeps(Settings(_env_file=None, harness_native_extensions_enabled=False), BlockedModel())
    task = AgentTask("quiz", deps, store)
    async with anyio.create_task_group() as group:
        group.start_soon(task.run, "disconnect", {"topic": "加法", "num_questions": 1})
        await asyncio.wait_for(entered.wait(), 10)
        group.cancel_scope.cancel()
    record = await store.load("disconnect")
    assert stored.is_set() and record.status == "failed"
    assert record.state["failure_code"] == "HARNESS_INTERRUPTED"
    assert runtimes and runtimes[0]._runner is runtimes[0]._home is runtimes[0]._workspace is None
    assert runtimes[0].native_archive
