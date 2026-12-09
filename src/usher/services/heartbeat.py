"""Awaiting work that must not touch the session while a heartbeat moves beside it."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any


async def beating[T](
    work: Coroutine[Any, Any, T], beat: Callable[[], Awaitable[None]], *, every: float
) -> T:
    """Await `work`, calling `beat` every `every` seconds meanwhile.

    `work` must not touch the session, because a beat commits beside it. However the
    wait ends -- `work` raising, or a beat -- `work` is not left running.
    """
    task = asyncio.create_task(work)
    try:
        pending: set[asyncio.Task[T]] = {task}
        while pending:
            _, pending = await asyncio.wait(pending, timeout=every)
            if pending:
                await beat()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return task.result()
