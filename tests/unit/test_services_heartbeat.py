"""`beating`: a coroutine awaited while a heartbeat moves beside it."""

import asyncio

import pytest

from usher.services.heartbeat import beating


async def test_beating_beats_while_the_work_runs_and_returns_its_result() -> None:
    released = asyncio.Event()
    beats = 0

    async def beat() -> None:
        nonlocal beats
        beats += 1
        if beats == 2:
            released.set()

    async def work() -> str:
        await released.wait()
        return "done"

    result = await asyncio.wait_for(beating(work(), beat, every=0.01), timeout=5)
    assert result == "done"
    assert beats >= 2


async def test_beating_leaves_no_work_running_when_it_raises() -> None:
    started: list[asyncio.Task[None]] = []

    async def beat() -> None:
        return None

    async def work() -> None:
        task = asyncio.current_task()
        assert task is not None
        started.append(task)
        await asyncio.sleep(0)
        raise LookupError("the work failed")

    with pytest.raises(LookupError, match="the work failed"):
        await beating(work(), beat, every=0.01)
    (task,) = started
    assert task.done()
