"""Controlled shutdown/validation I/O must not block unrelated native leases."""
import asyncio

import pytest
from eduagents_core.config import Settings
from eduagents_core.gateway.base import GatewayError
from eduagents_core.harness import runtime_manager as module
from eduagents_core.harness.task import TaskRecord

from .test_dsh_runtime import Gateway, request


class ControlledRuntime:
    def __init__(self, gateway, *, settings):
        self.native_archive = {}
        self.healthy = True
        self._error = None
        self.started_close = asyncio.Event()
        self.release_close = asyncio.Event()
        self.release_close.set()

    async def close(self):
        self.started_close.set()
        await self.release_close.wait()
        self.healthy = False

    def detach_turn(self):
        pass


@pytest.fixture
async def manager(monkeypatch):
    monkeypatch.setattr(module, "HarnessGateway", ControlledRuntime)
    manager = module.RuntimeManager(Settings(_env_file=None, harness_runtime_max_instances=2))
    yield manager
    for entry in manager.entries.values():
        entry.runtime.release_close.set()
    await manager.close()


def lease(manager, gateway, record, thread):
    return manager.lease(gateway=gateway, record=record, thread_id=thread, request=request(), schemas=[])


async def test_reaper_shutdown_frees_mutex_but_retains_instance_slot(manager):
    model = Gateway()
    first, second, third = (TaskRecord(native_session_id=str(index) * 32) for index in range(3))
    async with lease(manager, model, first, "first") as evicted:
        pass
    async with lease(manager, model, second, "second") as healthy:
        pass
    first_key = next(key for key in manager.entries if key[2] == "first")
    manager.entries[first_key].touched -= 301
    evicted.release_close.clear()
    reaping = asyncio.create_task(manager._reap_idle())
    try:
        await asyncio.wait_for(evicted.started_close.wait(), 1)
        # This lease must progress while the other process has not shut down.
        async with asyncio.timeout(1), lease(manager, model, second, "second") as reused:
            assert reused is healthy
            entered = asyncio.Event()

            async def another():
                async with lease(manager, model, third, "third"):
                    entered.set()

            waiting = asyncio.create_task(another())
            await asyncio.sleep(0.02)
            assert not entered.is_set()
            assert len(manager.entries) + len(manager.closing) == 2
            evicted.release_close.set()
            await asyncio.wait_for(waiting, 1)
    finally:
        evicted.release_close.set()
        await reaping


async def test_reaper_does_not_evict_a_turn_rebound_during_outside_lock_validation(manager):
    model = Gateway()
    record = TaskRecord(state={"user_id": "user-a", "tenant_id": "tenant-a"}, native_session_id="a" * 32)
    async with lease(manager, model, record, "one") as original:
        pass
    entered, release = asyncio.Event(), asyncio.Event()

    async def stale_validation(_state):
        entered.set()
        await release.wait()
        raise GatewayError("HARNESS_CONTEXT_INVALIDATED", "old validation")

    manager.validator = stale_validation
    reaping = asyncio.create_task(manager._reap_idle())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        async with asyncio.timeout(1), lease(manager, model, record, "one") as current:
            assert current is original
        release.set()
        await reaping
        assert not original.started_close.is_set() and original._error is None
    finally:
        release.set()
        await reaping


async def test_archive_replacement_shuts_down_outside_mutex(manager):
    model = Gateway()
    first, second = TaskRecord(native_session_id="b" * 32), TaskRecord(native_session_id="c" * 32)
    async with lease(manager, model, first, "first") as outdated:
        pass
    async with lease(manager, model, second, "second") as healthy:
        pass
    outdated.release_close.clear()
    first.native_archive = {"updated_by_other_worker": "new"}

    async def replace():
        async with lease(manager, model, first, "first") as replacement:
            assert replacement is not outdated

    replacing = asyncio.create_task(replace())
    try:
        await asyncio.wait_for(outdated.started_close.wait(), 1)
        async with asyncio.timeout(1), lease(manager, model, second, "second") as reused:
            assert reused is healthy
        outdated.release_close.set()
        await asyncio.wait_for(replacing, 1)
    finally:
        outdated.release_close.set()
        await replacing


async def test_cancelled_reaper_leaves_shutdown_owned_until_manager_stops(manager):
    model = Gateway()
    record = TaskRecord(native_session_id="d" * 32)
    async with lease(manager, model, record, "one") as closing:
        pass
    next(iter(manager.entries.values())).touched -= 301
    closing.release_close.clear()
    reaping = asyncio.create_task(manager._reap_idle())
    await asyncio.wait_for(closing.started_close.wait(), 1)
    reaping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reaping
    assert manager.closing and closing.healthy
    shutdown = asyncio.create_task(manager.close())
    try:
        await asyncio.sleep(0.02)
        assert not shutdown.done()
        closing.release_close.set()
        await asyncio.wait_for(shutdown, 1)
        assert not manager.closing and not closing.healthy
    finally:
        closing.release_close.set()
        await shutdown


async def test_second_cancellation_retains_the_unfinished_runtime_slot(manager, monkeypatch):
    class ShieldedRuntime(ControlledRuntime):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._close_task = None

        async def close(self):
            if self._close_task is None:
                self.healthy = False
                self._close_task = asyncio.create_task(super().close())
            await asyncio.shield(self._close_task)

    monkeypatch.setattr(module, "HarnessGateway", ShieldedRuntime)
    model = Gateway()
    manager.settings = manager.settings.model_copy(update={"harness_runtime_max_instances": 1})
    ready, continue_turn = asyncio.Event(), asyncio.Event()
    runtime = None

    async def turn():
        nonlocal runtime
        async with lease(manager, model, TaskRecord(native_session_id="e" * 32), "one") as runtime:
            runtime.release_close.clear()
            ready.set()
            await continue_turn.wait()

    task = asyncio.create_task(turn())
    await ready.wait()
    task.cancel()
    await asyncio.wait_for(runtime.started_close.wait(), 1)
    task.cancel()
    try:
        await asyncio.sleep(0.02)
        assert not task.done()
        assert len(manager.entries) + len(manager.closing) == 1
        assert not runtime._close_task.done()
        # Cancellation is propagated after resource shutdown, so the lock and
        # instance slot cannot be released while the old process is still live.
        runtime.release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert runtime._close_task.done() and not manager.entries
    finally:
        runtime.release_close.set()
        await manager.close()
