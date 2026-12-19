"""Finish short durable/resource cleanup under asyncio and AnyIO cancellation."""

import asyncio

from anyio import CancelScope


async def complete_cleanup(awaitable):
    async def finish():
        with CancelScope(shield=True):
            return await awaitable

    # A plain asyncio.shield only protects the child from task.cancel(); the
    # AnyIO scope also protects checkpoints from level-triggered cancellation.
    with CancelScope(shield=True):
        task = asyncio.create_task(finish())
        cancellation = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                if task.cancelled():
                    raise
                cancellation = exc
        result = task.result()
    if cancellation is not None:
        raise cancellation
    return result
