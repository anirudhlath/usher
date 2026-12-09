"""`sync.presence`, the scheduled presence pass, over a fake scope and a hand-moved clock."""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from loguru import logger

from tests.fakes.source_adapter import FakeSourceAdapter
from tests.fakes.sync_run_repository import FakeSyncRunRepository
from usher.domain.enums import SourceKind
from usher.domain.ids import new_id
from usher.domain.source import Source
from usher.domain.sync import SyncRun, SyncRunKind, SyncRunStatus
from usher.ports.scheduler import JobOutcome
from usher.ports.source import SourceAdapter
from usher.services.presence import REJECTED_LOGIN_ERROR_CODE
from usher.services.presence_job import (
    ASKED_PERIOD,
    PRESENCE_JOB_NAME,
    REJECTED_LOGIN_HOLD,
    PresenceJob,
    PresencePassFailed,
    PresenceUnit,
)
from usher.services.scheduler import Scheduler

# A fixed aware instant, neither the epoch nor a round number.
_T = datetime(2026, 11, 20, 9, 17, 23, tzinfo=UTC)
_PERIOD = timedelta(hours=6)
_MINUTE = timedelta(minutes=1)
_SECOND = timedelta(seconds=1)


class _Clock:
    def __init__(self, now: datetime = _T) -> None:
        self.now = now

    def read(self) -> datetime:
        return self.now


class _Adapter(FakeSourceAdapter):
    """Counts its own closes, and raises from one when told to."""

    def __init__(self, source: Source, *, close_raises: Exception | None = None) -> None:
        super().__init__(source)
        self.closes = 0
        self.close_raises = close_raises

    async def aclose(self) -> None:
        self.closes += 1
        await super().aclose()
        if self.close_raises is not None:
            raise self.close_raises


@dataclass(frozen=True, slots=True)
class _Record:
    level: str
    message: str
    exception: bool


@contextlib.contextmanager
def logged() -> Iterator[list[_Record]]:
    """Every line logged meanwhile, from `DEBUG` up, with its level and whether it carries one."""
    records: list[_Record] = []
    handler = logger.add(
        lambda message: records.append(
            _Record(
                message.record["level"].name,
                message.record["message"],
                message.record["exception"] is not None,
            )
        ),
        level="DEBUG",
    )
    try:
        yield records
    finally:
        logger.remove(handler)


def _hold_line(name: str, at: datetime) -> str:
    return (
        f"not passing over {name}: its login was rejected at {at.isoformat()}, so it waits "
        f"until {(at + REJECTED_LOGIN_HOLD).isoformat()} or until a run on it completes. "
        "Store the new password with `usher set-credentials` and restart Usher"
    )


class _Fixture:
    """A scope over a `FakeSyncRunRepository`, `Source`s, and a recording `pass_over`."""

    def __init__(self) -> None:
        self.clock = _Clock()
        self.runs = FakeSyncRunRepository()
        self.sources: list[Source] = []
        self.adapters: dict[str, list[_Adapter]] = {}
        self.opened = 0
        self.calls: list[str] = []
        self.started: dict[str, datetime] = {}
        self.status: dict[str, SyncRunStatus | None] = {}
        self.raises: dict[str, Exception] = {}
        self.open_raises: dict[str, Exception] = {}
        self.no_credentials: set[str] = set()
        self.blocks: dict[str, asyncio.Event] = {}
        self.entered = asyncio.Event()
        self.during: Callable[[Source], Awaitable[None]] | None = None
        self.close_raises: dict[str, Exception] = {}
        # Raised by the next scope to exit, once.
        self.exit_raises: Exception | None = None
        self.job = self.new_job()

    def new_job(self, period: timedelta = _PERIOD) -> PresenceJob:
        return PresenceJob(self.scope, period=period, now=self.clock.read)

    def add(self, name: str, *, enabled: bool = True, created_at: datetime | None = None) -> Source:
        source = Source(
            kind=SourceKind.EMBY,
            name=name,
            base_url="https://emby.invalid",
            credentials_ref=f"ref-{name}",
            device_id=str(new_id()),
            enabled=enabled,
            created_at=created_at or _T - timedelta(days=30),
        )
        self.sources.append(source)
        return source

    async def record(
        self,
        source: Source,
        kind: SyncRunKind,
        at: datetime,
        status: SyncRunStatus = SyncRunStatus.COMPLETED,
        *,
        error_code: str | None = None,
    ) -> SyncRun:
        run = SyncRun(
            source_id=source.id, kind=kind, status=status, started_at=at, error_code=error_code
        )
        await self.runs.add(run)
        return run

    def scope(self) -> AbstractAsyncContextManager[PresenceUnit]:
        self.opened += 1
        return self._open()

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[PresenceUnit]:
        try:
            yield PresenceUnit(
                sources=self._list,
                runs=self.runs,
                open_adapter=self._open_adapter,
                pass_over=self._pass_over,
            )
        finally:
            raised, self.exit_raises = self.exit_raises, None
            if raised is not None:
                raise raised

    async def _list(self) -> list[Source]:
        return list(self.sources)

    async def _open_adapter(self, source: Source) -> SourceAdapter | None:
        if source.name in self.open_raises:
            raise self.open_raises[source.name]
        if source.name in self.no_credentials:
            return None
        adapter = _Adapter(source, close_raises=self.close_raises.get(source.name))
        self.adapters.setdefault(source.name, []).append(adapter)
        return adapter

    async def _pass_over(self, source: Source, adapter: SourceAdapter) -> SyncRun | None:
        self.calls.append(source.name)
        started = self.clock.read()
        self.started[source.name] = started
        self.entered.set()
        if source.name in self.blocks:
            await self.blocks[source.name].wait()
        if self.during is not None:
            await self.during(source)
        if source.name in self.raises:
            raise self.raises[source.name]
        status = self.status.get(source.name, SyncRunStatus.COMPLETED)
        if status is None:
            return None
        return await self.record(source, SyncRunKind.PRESENCE, started, status)

    def closes(self, name: str) -> list[int]:
        return [adapter.closes for adapter in self.adapters.get(name, [])]


@pytest.fixture
def fixture() -> _Fixture:
    return _Fixture()


def _advancing(fixture: _Fixture, by: timedelta) -> Callable[[Source], Awaitable[None]]:
    async def during(source: Source) -> None:
        fixture.clock.now += by

    return during


def test_the_job_is_named_sync_presence(fixture: _Fixture) -> None:
    assert PRESENCE_JOB_NAME == "sync.presence"
    assert fixture.job.name == PRESENCE_JOB_NAME
    assert fixture.job.period == _PERIOD


# -- when it was last done ------------------------------------------------------


async def test_a_completed_walk_counts_as_a_pass(fixture: _Fixture) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T)
    fixture.clock.now = _T + timedelta(hours=2)

    assert await fixture.job.last_done() == _T


async def test_the_newer_of_pass_and_walk_counts(fixture: _Fixture) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T)
    await fixture.record(source, SyncRunKind.PRESENCE, _T + timedelta(hours=1))
    fixture.clock.now = _T + timedelta(hours=2)

    assert await fixture.job.last_done() == _T + timedelta(hours=1)


async def test_a_failed_or_running_run_does_not_count(fixture: _Fixture) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T)
    await fixture.record(
        source, SyncRunKind.PRESENCE, _T + timedelta(hours=1), SyncRunStatus.FAILED
    )
    await fixture.record(
        source, SyncRunKind.PRESENCE, _T + timedelta(hours=2), SyncRunStatus.RUNNING
    )
    fixture.clock.now = _T + timedelta(hours=3)

    assert await fixture.job.last_done() == _T


async def test_a_disabled_source_is_ignored(fixture: _Fixture) -> None:
    fixture.add("parked", enabled=False)
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T)
    fixture.clock.now = _T + timedelta(hours=2)

    assert await fixture.job.last_done() == _T


async def test_a_source_with_neither_makes_it_due(fixture: _Fixture) -> None:
    done = fixture.add("A")
    await fixture.record(done, SyncRunKind.FULL, _T)
    fixture.add("B")
    fixture.clock.now = _T + timedelta(hours=2)

    assert await fixture.job.last_done() is None


async def test_no_enabled_source_means_not_due(fixture: _Fixture) -> None:
    fixture.add("parked", enabled=False)
    fixture.clock.now = _T + timedelta(hours=2)

    assert await fixture.job.last_done() == fixture.clock.now


# -- asks -------------------------------------------------------------------------


async def test_a_connection_makes_the_job_due_an_hour_after_the_last_pass_and_not_before(
    fixture: _Fixture,
) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T - timedelta(days=1))
    await fixture.record(source, SyncRunKind.PRESENCE, _T)
    scheduler = Scheduler(tick_seconds=60.0, now=fixture.clock.read)
    scheduler.register(fixture.job)

    fixture.clock.now = _T + 10 * _MINUTE
    assert await scheduler.tick() == 0, "the premise: unasked, the six-hour period holds"
    fixture.job.ask(source.id)
    assert fixture.job.period == ASKED_PERIOD

    fixture.clock.now = _T + ASKED_PERIOD - _SECOND
    assert await scheduler.tick() == 0
    assert fixture.calls == []

    fixture.clock.now = _T + ASKED_PERIOD
    assert await scheduler.tick() == 1
    assert fixture.calls == ["A"]


async def test_ten_connections_cost_one_pass(fixture: _Fixture) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T - timedelta(days=1))
    await fixture.record(source, SyncRunKind.PRESENCE, _T - 2 * ASKED_PERIOD)
    scheduler = Scheduler(tick_seconds=60.0, now=fixture.clock.read)
    scheduler.register(fixture.job)
    assert fixture.job.period == _PERIOD

    # The asks and the tick share one clock reading: the boundary of "at or before".
    for _ in range(10):
        fixture.job.ask(source.id)
    assert fixture.job.period == ASKED_PERIOD

    assert await scheduler.tick() == 1
    assert fixture.calls == ["A"]
    assert fixture.job.period == _PERIOD


async def test_a_connection_during_a_pass_is_still_asked_for_after_it(
    fixture: _Fixture,
) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T - timedelta(days=1))

    async def during(passed: Source) -> None:
        fixture.clock.now += _MINUTE
        fixture.job.ask(passed.id)

    fixture.during = during
    assert fixture.job.period == _PERIOD

    assert await fixture.job.run() is JobOutcome.DONE

    assert fixture.calls == ["A"]
    assert fixture.job.period == ASKED_PERIOD


async def test_a_failed_pass_spends_its_ask(fixture: _Fixture) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T - timedelta(days=1))
    fixture.status["A"] = SyncRunStatus.FAILED
    fixture.job.ask(source.id)
    assert fixture.job.period == ASKED_PERIOD

    with pytest.raises(PresencePassFailed):
        await fixture.job.run()

    assert fixture.calls == ["A"]
    assert fixture.job.period == _PERIOD

    async def during(passed: Source) -> None:
        fixture.clock.now += _MINUTE
        fixture.job.ask(passed.id)

    fixture.during = during
    with pytest.raises(PresencePassFailed):
        await fixture.job.run()

    assert fixture.calls == ["A", "A"]
    assert fixture.job.period == ASKED_PERIOD, "an ask stored during the failed pass is kept"


@pytest.mark.parametrize("how", ["no-credentials", "raises", "no-full-walk"])
async def test_a_turn_that_reaches_no_pass_spends_its_ask(fixture: _Fixture, how: str) -> None:
    source = fixture.add("A")
    if how == "no-credentials":
        fixture.no_credentials.add("A")
    elif how == "raises":
        fixture.raises["A"] = RuntimeError("the pass blew up")
    else:
        fixture.status["A"] = None
    fixture.job.ask(source.id)
    assert fixture.job.period == ASKED_PERIOD

    with contextlib.suppress(PresencePassFailed):
        await fixture.job.run()

    assert fixture.calls == ([] if how == "no-credentials" else ["A"])
    assert fixture.job.period == _PERIOD


@pytest.mark.parametrize("how", ["disabled", "removed"])
async def test_an_ask_for_a_source_no_longer_enabled_is_dropped(
    fixture: _Fixture, how: str
) -> None:
    gone = fixture.add("A")
    kept = fixture.add("B")
    await fixture.record(gone, SyncRunKind.FULL, _T - timedelta(days=1))
    await fixture.record(kept, SyncRunKind.PRESENCE, _T - 2 * ASKED_PERIOD)
    fixture.job.ask(gone.id)
    fixture.sources.remove(gone)
    if how == "disabled":
        fixture.sources.append(gone.evolve(enabled=False))
    assert fixture.job.period == ASKED_PERIOD, "the premise: the ask is stored"

    assert await fixture.job.run() is JobOutcome.DECLINED

    assert fixture.calls == [], "B is not due by the job's own period"
    assert fixture.job.period == _PERIOD


async def test_a_held_source_keeps_its_ask(fixture: _Fixture) -> None:
    source = await _rejected_at_t(fixture)
    fixture.clock.now = _T + 10 * _MINUTE
    fixture.job.ask(source.id)

    assert await fixture.job.run() is JobOutcome.DECLINED

    assert fixture.calls == [], "the premise: the source was held"
    assert fixture.job.period == ASKED_PERIOD


# -- which sources, in which order, and what a failure costs -----------------------


async def test_due_sources_pass_oldest_first(fixture: _Fixture) -> None:
    older = fixture.add("older")
    newer = fixture.add("newer")
    fixture.add("never")
    await fixture.record(older, SyncRunKind.FULL, _T - timedelta(days=1))
    await fixture.record(newer, SyncRunKind.FULL, _T)
    fixture.clock.now = _T + timedelta(hours=7)

    assert await fixture.job.run() is JobOutcome.DONE

    assert fixture.calls == ["never", "older", "newer"]


async def test_a_failure_does_not_stop_the_other_sources_and_the_job_raises_naming_it(
    fixture: _Fixture,
) -> None:
    fixture.add("A")
    fixture.add("B")
    fixture.status["A"] = SyncRunStatus.FAILED

    with pytest.raises(PresencePassFailed) as raised:
        await fixture.job.run()

    assert fixture.calls == ["A", "B"]
    assert str(raised.value) == "the presence pass failed for: A"


@pytest.mark.parametrize(
    ("error", "said"),
    [
        pytest.param(RuntimeError("the pass blew up"), "the pass blew up", id="with-text"),
        pytest.param(TimeoutError(), "TimeoutError", id="no-text"),
    ],
)
async def test_an_exception_escaping_one_pass_is_logged_and_the_next_still_runs(
    fixture: _Fixture, error: Exception, said: str
) -> None:
    fixture.add("A")
    fixture.add("B")
    fixture.raises["A"] = error

    with logged() as records, pytest.raises(PresencePassFailed) as raised:
        await fixture.job.run()

    assert fixture.calls == ["A", "B"]
    assert str(raised.value) == "the presence pass failed for: A"
    line = f"A's turn in the presence job raised, and the job carried on: {said}"
    assert [record for record in records if record.message == line] == [
        _Record("ERROR", line, True)
    ]


async def test_an_exception_opening_one_sources_adapter_does_not_stop_the_next(
    fixture: _Fixture,
) -> None:
    fixture.add("A")
    fixture.add("B")
    fixture.open_raises["A"] = RuntimeError("the adapter would not build")

    with pytest.raises(PresencePassFailed) as raised:
        await fixture.job.run()

    assert fixture.calls == ["B"]
    assert str(raised.value) == "the presence pass failed for: A"


async def test_a_source_with_no_credentials_is_a_failure(fixture: _Fixture) -> None:
    fixture.add("A")
    fixture.add("B")
    fixture.no_credentials.add("A")

    with pytest.raises(PresencePassFailed) as raised:
        await fixture.job.run()

    assert fixture.calls == ["B"]
    assert str(raised.value) == "the presence pass failed for: A"


async def test_the_adapter_is_closed_after_each_pass_even_when_it_raises(
    fixture: _Fixture,
) -> None:
    fixture.add("A")
    fixture.add("B")
    fixture.raises["A"] = RuntimeError("the pass blew up")

    with pytest.raises(PresencePassFailed):
        await fixture.job.run()

    assert fixture.closes("A") == [1]
    assert fixture.closes("B") == [1]


async def test_a_cancelled_pass_propagates_at_once_and_closes_its_adapter(
    fixture: _Fixture,
) -> None:
    fixture.add("A")
    fixture.add("B")
    fixture.blocks["A"] = asyncio.Event()  # nothing sets it

    running = asyncio.create_task(fixture.job.run())
    async with asyncio.timeout(5):
        await fixture.entered.wait()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await running

    assert fixture.calls == ["A"]
    assert fixture.closes("A") == [1]


@pytest.mark.parametrize("where", ["adapter-close", "scope-exit"])
async def test_a_cancel_wins_over_an_error_raised_while_the_turn_unwinds(
    fixture: _Fixture, where: str
) -> None:
    fixture.add("A")
    fixture.add("B")
    fixture.blocks["A"] = asyncio.Event()  # nothing sets it
    if where == "adapter-close":
        fixture.close_raises["A"] = RuntimeError("the close failed")

    with logged() as records:
        running = asyncio.create_task(fixture.job.run())
        async with asyncio.timeout(5):
            await fixture.entered.wait()
        if where == "scope-exit":
            fixture.exit_raises = RuntimeError("the rollback failed")
        running.cancel()

        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await running

    assert fixture.calls == ["A"]
    assert fixture.closes("A") == [1]
    assert [record for record in records if record.level == "ERROR"] == []


@pytest.mark.parametrize("how", ["disabled", "removed"])
async def test_a_source_disabled_or_removed_during_an_earlier_pass_is_skipped(
    fixture: _Fixture, how: str
) -> None:
    a = fixture.add("A")
    b = fixture.add("B")
    await fixture.record(a, SyncRunKind.FULL, _T - timedelta(days=2))
    await fixture.record(b, SyncRunKind.FULL, _T - timedelta(days=1))

    async def during(passed: Source) -> None:
        if passed.name != "A":
            return
        fixture.sources.remove(b)
        if how == "disabled":
            fixture.sources.append(b.evolve(enabled=False))

    fixture.during = during
    await fixture.job.last_done()
    assert b.enabled
    assert fixture.job.ages()[("B", "presence")] >= fixture.job.period.total_seconds(), (
        "the premise: B is due by the job's own reading"
    )

    assert await fixture.job.run() is JobOutcome.DONE

    assert fixture.calls == ["A"]
    assert "B" not in fixture.adapters


async def test_a_run_answered_still_running_is_logged_and_counts_as_a_failure(
    fixture: _Fixture,
) -> None:
    a = fixture.add("A")
    fixture.add("B")
    fixture.status["A"] = SyncRunStatus.RUNNING
    fixture.job.ask(a.id)

    with logged() as records, pytest.raises(PresencePassFailed) as raised:
        await fixture.job.run()

    assert fixture.calls == ["A", "B"]
    assert str(raised.value) == "the presence pass failed for: A"
    errors = [record for record in records if record.level == "ERROR"]
    assert len(errors) == 1
    assert errors[0].message.startswith("A's turn in the presence job raised")
    assert "running" in errors[0].message
    assert fixture.job.period == _PERIOD, "A's turn spent its ask"


async def test_nothing_ran_answers_declined(fixture: _Fixture) -> None:
    fixture.add("A")
    fixture.status["A"] = None

    assert await fixture.job.run() is JobOutcome.DECLINED
    assert fixture.calls == ["A"]


# -- the day's hold after a rejected login -------------------------------------------


async def _rejected_at_t(fixture: _Fixture) -> Source:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.FULL, _T - timedelta(days=2))
    await fixture.record(
        source,
        SyncRunKind.PRESENCE,
        _T,
        SyncRunStatus.FAILED,
        error_code=REJECTED_LOGIN_ERROR_CODE,
    )
    return source


async def test_a_rejected_login_is_not_tried_again_inside_the_day_even_by_a_new_job(
    fixture: _Fixture,
) -> None:
    await _rejected_at_t(fixture)
    line = _hold_line("A", _T)

    fixture.clock.now = _T + REJECTED_LOGIN_HOLD - _SECOND
    with logged() as records:
        assert await fixture.new_job().run() is JobOutcome.DECLINED
    assert fixture.calls == []
    assert [record for record in records if "not passing over" in record.message] == [
        _Record("INFO", line, False)
    ]

    fixture.clock.now = _T + REJECTED_LOGIN_HOLD
    with logged() as records:
        assert await fixture.new_job().run() is JobOutcome.DONE
    assert fixture.calls == ["A"]
    assert [record for record in records if "not passing over" in record.message] == []


async def test_a_run_of_any_kind_completing_after_the_rejection_ends_the_hold(
    fixture: _Fixture,
) -> None:
    source = await _rejected_at_t(fixture)
    await fixture.record(source, SyncRunKind.DELTA, _T + 5 * _MINUTE)
    fixture.clock.now = _T + 10 * _MINUTE

    assert await fixture.job.run() is JobOutcome.DONE
    assert fixture.calls == ["A"]


async def test_a_run_completing_before_the_rejection_does_not_end_it(
    fixture: _Fixture,
) -> None:
    source = await _rejected_at_t(fixture)
    await fixture.record(source, SyncRunKind.DELTA, _T - 5 * _MINUTE)
    fixture.clock.now = _T + 10 * _MINUTE

    assert await fixture.job.run() is JobOutcome.DECLINED
    assert fixture.calls == []


# -- the age the gauge reports ----------------------------------------------------


async def test_the_age_rises_between_ticks_with_no_database_call(fixture: _Fixture) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.PRESENCE, _T - timedelta(hours=2))
    await fixture.job.last_done()
    before = fixture.job.ages()[("A", "presence")]
    opened = fixture.opened

    fixture.clock.now += timedelta(hours=1)

    assert fixture.job.ages()[("A", "presence")] - before == 3600.0
    assert fixture.opened == opened


async def test_the_age_falls_at_the_end_of_run(fixture: _Fixture) -> None:
    source = fixture.add("A")
    await fixture.record(source, SyncRunKind.PRESENCE, _T - timedelta(hours=7))
    await fixture.job.last_done()
    assert fixture.job.ages() == {("A", "presence"): 7 * 3600.0}, "the premise: 7 h before"
    fixture.during = _advancing(fixture, 5 * _MINUTE)

    assert await fixture.job.run() is JobOutcome.DONE

    advance = fixture.clock.now - fixture.started["A"]
    assert advance == 5 * _MINUTE
    assert fixture.job.ages() == {("A", "presence"): advance.total_seconds()}


async def test_the_age_falls_at_the_end_of_run_even_when_a_pass_failed(
    fixture: _Fixture,
) -> None:
    fixture.add("A")
    b = fixture.add("B")
    await fixture.record(b, SyncRunKind.PRESENCE, _T - timedelta(hours=7))
    fixture.status["A"] = SyncRunStatus.FAILED
    await fixture.job.last_done()
    assert fixture.job.ages()[("B", "presence")] == 7 * 3600.0, "the premise: 7 h before"
    fixture.during = _advancing(fixture, 5 * _MINUTE)

    with pytest.raises(PresencePassFailed):
        await fixture.job.run()

    assert fixture.calls == ["A", "B"]
    advance = fixture.clock.now - fixture.started["B"]
    assert fixture.job.ages()[("B", "presence")] == advance.total_seconds()


async def test_a_source_with_no_pass_or_walk_ages_from_when_it_was_added(
    fixture: _Fixture,
) -> None:
    added = _T - timedelta(days=3, minutes=17)
    fixture.add("A", created_at=added)

    assert await fixture.job.last_done() is None

    assert fixture.job.ages() == {("A", "presence"): (fixture.clock.now - added).total_seconds()}


def test_an_unread_job_reports_no_age(fixture: _Fixture) -> None:
    fixture.add("A")

    assert fixture.job.ages() == {}
