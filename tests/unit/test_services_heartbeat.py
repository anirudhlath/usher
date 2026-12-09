"""`beating`: a coroutine awaited while a heartbeat moves beside it."""

import asyncio

import pytest

from usher.services.heartbeat import beating

# Long enough for any honest run, short enough that a broken `beating` fails the case
# instead of hanging the suite.
_DEADLINE_SECONDS = 5.0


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

    async with asyncio.timeout(_DEADLINE_SECONDS):
        result = await beating(work(), beat, every=0.01)
    assert result == "done"
    assert beats >= 2


async def test_beating_raises_what_the_work_raises() -> None:
    async def beat() -> None:
        return None

    async def work() -> None:
        await asyncio.sleep(0)
        raise LookupError("the work failed")

    with pytest.raises(LookupError, match="the work failed"):
        async with asyncio.timeout(_DEADLINE_SECONDS):
            await beating(work(), beat, every=0.01)


async def test_beating_leaves_no_work_running_when_it_raises() -> None:
    """A beat that raises while the work still waits cancels the work before it arrives."""
    never = asyncio.Event()
    started: list[asyncio.Task[None]] = []

    async def beat() -> None:
        raise LookupError("the beat failed")

    async def work() -> None:
        task = asyncio.current_task()
        assert task is not None
        started.append(task)
        await never.wait()

    with pytest.raises(LookupError, match="the beat failed"):
        async with asyncio.timeout(_DEADLINE_SECONDS):
            await beating(work(), beat, every=0.01)
    (task,) = started
    assert task.cancelled()


async def test_beating_leaves_no_work_running_when_its_caller_is_cancelled() -> None:
    never = asyncio.Event()
    started = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []

    async def beat() -> None:
        return None

    async def work() -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.append(task)
        started.set()
        await never.wait()

    caller = asyncio.create_task(beating(work(), beat, every=0.01))
    async with asyncio.timeout(_DEADLINE_SECONDS):
        await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(_DEADLINE_SECONDS):
            await caller
    (task,) = tasks
    assert task.cancelled()
