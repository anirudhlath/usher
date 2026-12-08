"""A narrow scope commits, or does not, by argument rather than by shape."""

import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest

from usher.composition import Pipeline, build_sync_scheduler
from usher.config import Settings
from usher.ports.events import NullEventPublisher


class _Session:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


def _itself(session: object) -> _Session:
    """The built object is the session itself, narrowed so `is` has two comparable operands."""
    assert isinstance(session, _Session)
    return session


def _sessions(session: _Session) -> Any:
    @asynccontextmanager
    async def open() -> AsyncIterator[_Session]:
        yield session

    return open


@pytest.mark.asyncio
async def test_a_committing_scope_commits_after_the_body() -> None:
    from usher.composition import scope

    session = _Session()
    opened = scope(_sessions(session), _itself, commit=True)

    async with opened() as held:
        assert session.commits == 0
        assert held is session

    assert session.commits == 1


@pytest.mark.asyncio
async def test_a_raise_inside_the_body_leaves_it_uncommitted() -> None:
    from usher.composition import scope

    session = _Session()
    opened = scope(_sessions(session), _itself, commit=True)

    with pytest.raises(RuntimeError):
        async with opened():
            raise RuntimeError("the chunk failed")

    assert session.commits == 0


@pytest.mark.asyncio
async def test_a_non_committing_scope_never_commits() -> None:
    from usher.composition import scope

    session = _Session()
    opened = scope(_sessions(session), _itself, commit=False)

    async with opened():
        pass

    assert session.commits == 0


# -- the sync scheduler -------------------------------------------------------


def _settings(**overrides: object) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@127.0.0.1:1/usher",
        secret_key="0" * 32,
        **overrides,  # type: ignore[arg-type]
    )


def _no_work() -> AbstractAsyncContextManager[Pipeline]:
    raise AssertionError("building the sync scheduler opens no unit of work")


async def _default_user() -> uuid.UUID:
    return uuid.UUID("00000000-0000-7000-8000-0000000000aa")


def _sync_scheduler(settings: Settings) -> Any:
    return build_sync_scheduler(
        settings, work=_no_work, events=NullEventPublisher(), user_id=_default_user
    )


async def test_the_sync_scheduler_holds_the_presence_job_on_its_own_lane() -> None:
    scheduler, job = _sync_scheduler(_settings())

    assert [one.name for one in scheduler.jobs] == ["sync.presence"]
    assert scheduler.jobs == (job,)
    assert job is not None
    assert job.period == timedelta(hours=6)
    await scheduler.start()
    task = scheduler.task()
    assert task is not None
    assert task.get_name() == "usher.lane.scheduler.sync"
    await scheduler.stop()


def test_the_presence_registration_carries_the_period_an_operator_set() -> None:
    scheduler, job = _sync_scheduler(_settings(presence_period_hours=4.0))

    assert job is not None
    assert scheduler.jobs == (job,)
    assert job.period == timedelta(hours=4)


def test_a_presence_period_of_zero_registers_nothing() -> None:
    scheduler, job = _sync_scheduler(_settings(presence_period_hours=0.0))

    assert scheduler.jobs == ()
    assert job is None
