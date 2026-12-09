"""The presence pass, against port fakes and a `FakeSourceAdapter` that journals its reads."""

import asyncio
import contextlib
import math
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterator
from contextlib import aclosing
from datetime import UTC, datetime, timedelta

import pytest
from loguru import logger
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint

from tests.fakes.episode_repository import FakeEpisodeRepository
from tests.fakes.event_publisher import FakeEventPublisher
from tests.fakes.job_queue import FakeJobQueue
from tests.fakes.media_item_repository import FakeMediaItemRepository
from tests.fakes.source_adapter import FakeSourceAdapter
from tests.fakes.sync_run_repository import FakeSyncRunRepository
from tests.fakes.title_match_repository import FakeTitleMatchRepository
from tests.fakes.title_repository import FakeTitleRepository
from usher.domain.enums import SourceKind
from usher.domain.ids import new_id
from usher.domain.source import MediaItem, Source
from usher.domain.sync import (
    ABANDONED_ERROR,
    CANCELLED_ERROR,
    STALE_AFTER,
    SyncRun,
    SyncRunKind,
    SyncRunStatus,
)
from usher.ports.events import ClientEventKind
from usher.ports.ingest import AvailabilitySweepRefused
from usher.ports.source import Confirmation, SourceAdapter, SourceItem, SourceItemKind
from usher.services.ingest import IngestService
from usher.services.matching import MatchService
from usher.services.presence import PresencePass

#: When the seeded rows were last seen, and when the walk before every pass began.
T0 = datetime(2026, 7, 1, tzinfo=UTC)
#: Where the pass's clock starts, well after every seeded stamp.
CLOCK_START = datetime(2099, 1, 1, tzinfo=UTC)
SOURCE_NAME = "Living Room Emby"

#: One journal entry: what happened, and the ids it concerned.
Entry = tuple[str, frozenset[str]]


def item(external_id: str) -> SourceItem:
    return SourceItem(
        external_id=external_id,
        name=f"Movie {external_id}",
        kind=SourceItemKind.MOVIE,
        year=2021,
        provider_ids={"tmdb": f"9{external_id.strip('m')}0"},
    )


class ReadClock:
    """A clock that moves a second when an adapter read begins and again when it ends.

    Reading it moves nothing, so a beat between two reads reads what the read before left.
    """

    def __init__(self) -> None:
        self.value = CLOCK_START

    def __call__(self) -> datetime:
        return self.value

    def move(self) -> None:
        self.value += timedelta(seconds=1)


class PassAdapter(FakeSourceAdapter):
    """`FakeSourceAdapter` with every read journaled and moving the clock.

    It keeps each `confirm_gone` argument as the raw list it was handed, the pages
    `list_ids` yielded, and the clock's value when each id's read began. `repeat` is a
    page yielded again after the listing's own; `hold_on` parks the n-th `confirm_gone`
    until `release` is set; `before_answer` runs inside each question before it is
    answered.
    """

    def __init__(self, source: Source, clock: ReadClock, journal: list[Entry]) -> None:
        super().__init__(source)
        self.clock = clock
        self.passes = journal
        self.asked: list[list[str]] = []
        self.pages: list[list[str]] = []
        self.read_began: dict[str, datetime] = {}
        self.repeat: list[str] | None = None
        self.page_delay = 0.0
        self.hold_on: int | None = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.before_answer: Callable[[list[str]], Awaitable[None]] | None = None

    def list_ids(self) -> AsyncGenerator[list[str]]:
        return self._journaled_ids()

    async def _journaled_ids(self) -> AsyncGenerator[list[str]]:
        self.passes.append(("list_ids", frozenset()))
        async with aclosing(super().list_ids()) as listing:
            async for page in listing:
                self.clock.move()
                self.pages.append(list(page))
                yield page
                if self.page_delay:
                    await asyncio.sleep(self.page_delay)
        if self.repeat is not None:
            self.clock.move()
            self.pages.append(list(self.repeat))
            yield list(self.repeat)

    async def confirm_gone(self, external_ids: Collection[str]) -> Confirmation:
        asked = list(external_ids)
        self.asked.append(asked)
        self.passes.append(("confirm_gone", frozenset(asked)))
        began = self.clock()
        for one in asked:
            self.read_began[one] = began
        self.clock.move()
        if self.hold_on == len(self.asked):
            self.entered.set()
            await self.release.wait()
        if self.before_answer is not None:
            await self.before_answer(asked)
        try:
            return await super().confirm_gone(external_ids)
        finally:
            self.clock.move()


class _CountingMediaItems(FakeMediaItemRepository):
    """Counts the pass's `availability_page` reads; `held` reads beside it, uncounted."""

    def __init__(self) -> None:
        super().__init__()
        self.page_reads = 0

    async def availability_page(
        self, source_id: uuid.UUID, *, after: str | None, limit: int
    ) -> list[tuple[str, bool]]:
        self.page_reads += 1
        return await super().availability_page(source_id, after=after, limit=limit)

    async def held(self, source_id: uuid.UUID) -> frozenset[str]:
        rows = await super().availability_page(source_id, after=None, limit=1_000_000)
        return frozenset(external_id for external_id, available in rows if available)


class _Closer:
    """The pass's gap close: journals its call and can leave a `FAILED` delta run."""

    def __init__(self, runs: FakeSyncRunRepository, journal: list[Entry]) -> None:
        self._runs = runs
        self._journal = journal
        self.fail_delta = False

    async def __call__(self, source: Source, adapter: SourceAdapter) -> None:
        self._journal.append(("close_gap", frozenset()))
        if self.fail_delta:
            await self._runs.add(
                SyncRun(
                    source_id=source.id,
                    kind=SyncRunKind.DELTA,
                    status=SyncRunStatus.FAILED,
                    error="the source went away",
                    started_at=CLOCK_START,
                    finished_at=CLOCK_START,
                )
            )


class _Fixture:
    def __init__(
        self,
        *,
        max_retract_fraction: float = 1.0,
        max_items: int = 1_000,
        heartbeat_seconds: float = 60.0,
        rows_per_read: int = 10_000,
        ids_per_read: int = 1_000,
    ) -> None:
        self.source = Source(
            kind=SourceKind.EMBY,
            name=SOURCE_NAME,
            base_url="https://emby.invalid",
            credentials_ref="ref-1",
            device_id=str(new_id()),
        )
        self.journal: list[Entry] = []
        self.clock = ReadClock()
        self.adapter = PassAdapter(self.source, self.clock, self.journal)
        self.titles = FakeTitleRepository()
        self.matching = FakeTitleMatchRepository(titles=self.titles)
        self.queue = FakeJobQueue()
        self.media_items = _CountingMediaItems()
        self.runs = FakeSyncRunRepository()
        self.events = FakeEventPublisher()
        self.closer = _Closer(self.runs, self.journal)
        #: The presence run's `heartbeat_at` at every commit.
        self.heartbeats: list[datetime | None] = []
        #: The ids of the read whose next commit raises `CancelledError`, once.
        self.cancel_commit_after: frozenset[str] | None = None
        self.commit_cancelled = False
        self.ingest = IngestService(
            matcher=MatchService(titles=self.titles, matching=self.matching, queue=self.queue),
            matching=self.matching,
            media_items=self.media_items,
            episodes=FakeEpisodeRepository(),
            queue=self.queue,
        )
        self.presence = PresencePass(
            runs=self.runs,
            media_items=self.media_items,
            ingest=self.ingest,
            events=self.events,
            commit=self._commit,
            rollback=self._rollback,
            close_gap=self.closer,
            max_retract_fraction=max_retract_fraction,
            max_items=max_items,
            heartbeat_seconds=heartbeat_seconds,
            rows_per_read=rows_per_read,
            ids_per_read=ids_per_read,
            now=self.clock,
        )

    async def _commit(self) -> None:
        last = next((entry for entry in reversed(self.journal) if entry[0] != "commit"), None)
        if (
            not self.commit_cancelled
            and self.cancel_commit_after is not None
            and last == ("confirm_gone", self.cancel_commit_after)
        ):
            self.commit_cancelled = True
            raise asyncio.CancelledError
        self.journal.append(("commit", await self.media_items.held(self.source.id)))
        newest = await self.runs.latest_run(self.source.id, SyncRunKind.PRESENCE)
        if newest is not None:
            self.heartbeats.append(newest.heartbeat_at)

    async def _rollback(self) -> None:
        return None

    async def walked(self) -> None:
        """A completed full walk of the source, as every pass but the first case needs."""
        await self.runs.add(
            SyncRun(
                source_id=self.source.id,
                kind=SyncRunKind.FULL,
                status=SyncRunStatus.COMPLETED,
                started_at=T0,
                finished_at=T0,
            )
        )

    async def held(self, *external_ids: str) -> None:
        """Rows Usher holds available, last seen at `T0`."""
        await self.ingest.ingest_batch(
            self.source.id, [item(one) for one in external_ids], observed_at=T0
        )

    async def held_retracted(self, *external_ids: str) -> None:
        await self.held(*external_ids)
        await self.media_items.retract(
            self.source.id, external_ids, unseen_since=T0 + timedelta(seconds=1)
        )

    def served(self, *external_ids: str) -> None:
        for one in external_ids:
            self.adapter.seed(item(one), T0)

    async def row(self, external_id: str) -> MediaItem | None:
        return await self.media_items.get_by_external_id(self.source.id, external_id)

    async def rows(self, *external_ids: str) -> dict[str, MediaItem | None]:
        return {one: await self.row(one) for one in external_ids}

    def names(self) -> list[str]:
        """The journal's entries in order, commits left out."""
        return [name for name, _ in self.journal if name != "commit"]

    async def run(self) -> SyncRun:
        done = await self.presence.run(self.source, self.adapter)
        assert done is not None
        return done


@pytest.fixture
def fixture() -> _Fixture:
    return _Fixture()


@pytest.fixture
def meter_reader() -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    yield reader


def repairs(reader: InMemoryMetricReader) -> dict[tuple[str, str], float]:
    """`usher.sync.repairs` as `{(source, kind): value}`."""
    found: dict[tuple[str, str], float] = {}
    data = reader.get_metrics_data()
    for resource in data.resource_metrics if data is not None else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name != "usher.sync.repairs":
                    continue
                for point in metric.data.data_points:
                    assert isinstance(point, NumberDataPoint)
                    labels = dict(point.attributes or {})
                    found[(str(labels["source"]), str(labels["kind"]))] = float(point.value)
    return found


@contextlib.contextmanager
def logged() -> Iterator[list[tuple[str, str]]]:
    """Every line logged meanwhile, from `DEBUG` up, as `(level name, message)`."""
    records: list[tuple[str, str]] = []
    handler = logger.add(
        lambda message: records.append((message.record["level"].name, message.record["message"])),
        level="DEBUG",
    )
    try:
        yield records
    finally:
        logger.remove(handler)


def counts_lines(records: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(level, line) for level, line in records if "'s presence pass:" in line]


# -- when a pass runs at all ----------------------------------------------------


async def test_a_source_with_no_completed_walk_gets_no_request_and_no_run(
    fixture: _Fixture,
) -> None:
    fixture.served("m1")
    with logged() as records:
        assert await fixture.presence.run(fixture.source, fixture.adapter) is None
    assert records == [
        (
            "INFO",
            f"not passing over {SOURCE_NAME}: no full walk of it has completed; "
            "run `usher sync` first",
        )
    ]
    assert counts_lines(records) == []
    assert "list_ids" not in fixture.names()
    assert "close_gap" not in fixture.names()
    assert await fixture.runs.list_for_source(fixture.source.id) == []


async def test_the_gap_closes_before_the_listing_and_a_failed_delta_does_not_stop_it(
    fixture: _Fixture,
) -> None:
    await fixture.walked()
    fixture.served("m1")
    fixture.closer.fail_delta = True
    done = await fixture.run()
    assert fixture.names()[:2] == ["close_gap", "list_ids"]
    delta = await fixture.runs.latest_run(fixture.source.id, SyncRunKind.DELTA)
    assert delta is not None and delta.status is SyncRunStatus.FAILED
    assert done.kind is SyncRunKind.PRESENCE
    assert done.status is SyncRunStatus.COMPLETED
    assert done.id != delta.id


# -- failures -------------------------------------------------------------------


async def test_a_listing_that_fails_midway_asks_nothing_and_writes_nothing(
    fixture: _Fixture,
) -> None:
    await fixture.walked()
    await fixture.held("m1", "m2", "m3")
    fixture.served("m1", "m2", "m4")
    fixture.adapter.page_size = 1
    fixture.adapter.fail_after(1)
    before = await fixture.rows("m1", "m2", "m3", "m4")
    done = await fixture.run()
    # The premise: one page arrived before the listing failed.
    assert fixture.adapter.pages == [["m1"]]
    assert done.status is SyncRunStatus.FAILED
    assert done.error_code is None
    assert fixture.adapter.confirm_calls == []
    assert await fixture.rows("m1", "m2", "m3", "m4") == before
    assert fixture.events.published == []


async def test_a_rejected_login_records_its_code(fixture: _Fixture) -> None:
    await fixture.walked()
    fixture.served("m1")
    fixture.adapter.reject_credentials()
    done = await fixture.run()
    assert done.status is SyncRunStatus.FAILED
    assert done.error_code == "rejected_login"


async def test_an_error_that_is_no_port_error_closes_the_run_failed_and_is_raised(
    meter_reader: InMemoryMetricReader,
) -> None:
    fixture = _Fixture()
    await fixture.walked()
    await fixture.held("m1", "m2")
    fixture.served("m1", "m3")
    error = RuntimeError("the read broke")

    async def breaks(asked: list[str]) -> None:
        if asked == ["m3"]:
            raise error

    fixture.adapter.before_answer = breaks
    with logged() as records, pytest.raises(RuntimeError) as raised:
        await fixture.presence.run(fixture.source, fixture.adapter)

    assert raised.value is error
    # The premise: the removal was retracted before the read broke.
    gone = await fixture.row("m2")
    assert gone is not None and not gone.available
    stored = await fixture.runs.latest_run(fixture.source.id, SyncRunKind.PRESENCE)
    assert stored is not None
    assert stored.status is SyncRunStatus.FAILED
    assert stored.error == "the read broke"
    assert stored.error_code is None
    assert stored.finished_at is not None
    runs = await fixture.runs.list_for_source(fixture.source.id)
    assert [run for run in runs if run.status is SyncRunStatus.RUNNING] == []
    assert repairs(meter_reader) == {
        (SOURCE_NAME, "retracted"): 1.0,
        (SOURCE_NAME, "created"): 0.0,
        (SOURCE_NAME, "restored"): 0.0,
    }
    assert [(level, line) for level, line in records if level not in ("DEBUG", "INFO")] == []


async def _eight_with_unlisted(fixture: _Fixture, unlisted: int) -> list[str]:
    """Eight held rows, the last `unlisted` of them gone from the source."""
    ids = [f"m{index}" for index in range(1, 9)]
    await fixture.held(*ids)
    fixture.served(*ids[: len(ids) - unlisted])
    return ids[len(ids) - unlisted :]


async def test_over_the_ceiling_nothing_is_asked() -> None:
    fixture = _Fixture(max_retract_fraction=0.25)
    await fixture.walked()
    gone = await _eight_with_unlisted(fixture, 3)
    with logged() as records:
        done = await fixture.run()
    assert done.status is SyncRunStatus.FAILED
    assert done.error_code == "availability_ceiling"
    failed = [(level, line) for level, line in records if "presence pass failed" in line]
    assert failed == [("WARNING", f"{SOURCE_NAME}'s presence pass failed: {done.error}")]
    assert done.error == str(AvailabilitySweepRefused(would_retract=3, total=8, ceiling=0.25))
    assert fixture.adapter.confirm_calls == []
    for one in gone:
        stored = await fixture.row(one)
        assert stored is not None and stored.available


async def test_on_the_ceiling_the_pass_goes_on() -> None:
    fixture = _Fixture(max_retract_fraction=0.25)
    await fixture.walked()
    gone = await _eight_with_unlisted(fixture, 2)
    # The premise: two of eight is exactly the ceiling.
    assert len(gone) == 8 * 0.25
    done = await fixture.run()
    assert done.status is SyncRunStatus.COMPLETED
    assert done.items_retracted == 2
    for one in gone:
        stored = await fixture.row(one)
        assert stored is not None and not stored.available


async def test_a_full_retraction_allowed_retracts_every_gone_row(fixture: _Fixture) -> None:
    await fixture.walked()
    gone = await _eight_with_unlisted(fixture, 8)
    done = await fixture.run()
    assert done.status is SyncRunStatus.COMPLETED
    assert done.items_retracted == 8
    for one in gone:
        stored = await fixture.row(one)
        assert stored is not None and not stored.available


async def test_over_the_read_bound_nothing_is_read_and_removals_still_happen(
    meter_reader: InMemoryMetricReader,
) -> None:
    fixture = _Fixture(max_items=3)
    await fixture.walked()
    await fixture.held("m1", "m9")
    pending = ["m2", "m3", "m4", "m5"]
    fixture.served("m1", *pending)
    with logged() as records:
        done = await fixture.run()
    assert repairs(meter_reader) == {
        (SOURCE_NAME, "retracted"): 1.0,
        (SOURCE_NAME, "created"): 0.0,
        (SOURCE_NAME, "restored"): 0.0,
    }
    reported = counts_lines(records)
    assert len(reported) == 1 and reported[0][0] == "INFO", reported
    assert done.status is SyncRunStatus.FAILED
    assert done.error_code == "presence_read_ceiling"
    assert done.items_retracted == 1
    gone = await fixture.row("m9")
    assert gone is not None and not gone.available
    assert await fixture.rows(*pending) == dict.fromkeys(pending)
    assert fixture.adapter.asked == [["m9"]]


async def test_on_the_read_bound_every_pending_id_is_read() -> None:
    fixture = _Fixture(max_items=3)
    await fixture.walked()
    pending = ["m2", "m3", "m4"]
    fixture.served(*pending)
    done = await fixture.run()
    assert done.status is SyncRunStatus.COMPLETED
    for one in pending:
        stored = await fixture.row(one)
        assert stored is not None and stored.available


# -- what is asked, and what is written -------------------------------------------


async def test_served_candidates_get_no_write(fixture: _Fixture) -> None:
    await fixture.walked()
    await fixture.held("m1", "m2")
    fixture.served("m1", "m2")
    fixture.adapter.unlist("m2")
    before = await fixture.row("m2")
    done = await fixture.run()
    assert done.status is SyncRunStatus.COMPLETED
    assert await fixture.row("m2") == before
    assert sum(1 for asked in fixture.adapter.confirm_calls if "m2" in asked) == 1


async def test_a_gone_row_with_no_title_is_retracted(fixture: _Fixture) -> None:
    await fixture.walked()
    await fixture.held("m1")
    untitled = SourceItem(
        external_id="m2", name="An unmatched film", kind=SourceItemKind.MOVIE, year=1901
    )
    await fixture.ingest.ingest_batch(fixture.source.id, [untitled], observed_at=T0)
    fixture.served("m1")
    held = await fixture.row("m2")
    # The premise: Usher holds the row available and matched to no title.
    assert held is not None and held.available and held.title_id is None
    done = await fixture.run()
    assert done.status is SyncRunStatus.COMPLETED
    assert done.items_retracted == 1
    gone = await fixture.row("m2")
    assert gone is not None and not gone.available


async def test_retracted_rows_no_listing_names_are_never_asked_about(fixture: _Fixture) -> None:
    await fixture.walked()
    await fixture.held("m1", "m2")
    await fixture.held_retracted("m3")
    fixture.served("m1")
    await fixture.run()
    # The premise: the pass asked about something.
    assert fixture.adapter.confirm_calls
    assert not any("m3" in asked for asked in fixture.adapter.confirm_calls)


async def test_a_duplicate_id_across_pages_is_counted_once(fixture: _Fixture) -> None:
    await fixture.walked()
    await fixture.held("m1")
    fixture.served("m1", "m2", "m3")
    fixture.adapter.repeat = ["m3"]
    done = await fixture.run()
    # The premise: the listing yielded the id Usher holds no row for on two pages.
    assert [page for page in fixture.adapter.pages if "m3" in page] == [["m3"], ["m3"]]
    assert done.items_seen == 3
    assert sum(asked.count("m3") for asked in fixture.adapter.asked) == 1


@pytest.mark.parametrize("held", [4, 5])
async def test_more_rows_than_one_read_are_each_compared_once(held: int) -> None:
    fixture = _Fixture(rows_per_read=2)
    await fixture.walked()
    ids = [f"m{index}" for index in range(1, held + 1)]
    await fixture.held(*ids)
    listed, last = ids[:-1], ids[-1]
    fixture.served(*listed)
    before = await fixture.rows(*listed)
    done = await fixture.run()
    # The premise: every read was full but the last, which is short or empty.
    assert fixture.media_items.page_reads == math.ceil(held / 2) + (held % 2 == 0)
    assert done.items_retracted == 1
    gone = await fixture.row(last)
    assert gone is not None and not gone.available
    assert await fixture.rows(*listed) == before


# -- cancelling -----------------------------------------------------------------


async def test_cancelling_a_pass_closes_its_run_as_cancelled(fixture: _Fixture) -> None:
    await fixture.walked()
    await fixture.held("m1", "m2")
    fixture.served("m1")
    fixture.adapter.hold_on = 1
    before = await fixture.rows("m1", "m2")
    task = asyncio.create_task(fixture.presence.run(fixture.source, fixture.adapter))
    await asyncio.wait_for(fixture.adapter.entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stored = await fixture.runs.latest_run(fixture.source.id, SyncRunKind.PRESENCE)
    assert stored is not None
    assert stored.status is SyncRunStatus.FAILED
    assert stored.error == CANCELLED_ERROR
    assert await fixture.rows("m1", "m2") == before


async def _committed_counts(fixture: _Fixture, listed: list[str]) -> str:
    """The counts line a pass over `listed` ids with no row should give, from what is held."""
    stored = await fixture.rows(*listed)
    read = [one for one, row in stored.items() if row is not None]
    return (
        f"{SOURCE_NAME}'s presence pass: {len(listed)} listed, 0 asked, 0 gone, 0 served, "
        f"{len(read)} read, {len(read)} created, 0 restored"
    )


async def test_cancelling_during_a_later_read_keeps_the_earlier_reads_rows(
    meter_reader: InMemoryMetricReader,
) -> None:
    fixture = _Fixture(ids_per_read=1)
    await fixture.walked()
    fixture.served("m1", "m2")
    fixture.adapter.hold_on = 2
    with logged() as records:
        task = asyncio.create_task(fixture.presence.run(fixture.source, fixture.adapter))
        await asyncio.wait_for(fixture.adapter.entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    listed = sorted({one for page in fixture.adapter.pages for one in page})
    expected = await _committed_counts(fixture, listed)
    assert counts_lines(records) == [("INFO", expected)]
    assert expected == (
        "Living Room Emby's presence pass: 2 listed, 0 asked, 0 gone, 0 served, 1 read, "
        "1 created, 0 restored"
    )
    assert repairs(meter_reader) == {
        (SOURCE_NAME, "retracted"): 0.0,
        (SOURCE_NAME, "created"): 1.0,
        (SOURCE_NAME, "restored"): 0.0,
    }
    stored = await fixture.runs.latest_run(fixture.source.id, SyncRunKind.PRESENCE)
    assert stored is not None
    assert stored.status is SyncRunStatus.FAILED
    assert stored.error == CANCELLED_ERROR
    first = await fixture.row("m1")
    assert first is not None and first.available
    # The first read's rows were committed before the second read began.
    first_read = fixture.journal.index(("confirm_gone", frozenset({"m1"})))
    second_read = fixture.journal.index(("confirm_gone", frozenset({"m2"})))
    between = fixture.journal[first_read + 1 : second_read]
    assert any(name == "commit" and "m1" in held for name, held in between), between


async def test_a_read_cancelled_at_its_commit_is_not_counted(
    meter_reader: InMemoryMetricReader,
) -> None:
    fixture = _Fixture(ids_per_read=1)
    await fixture.walked()
    fixture.served("m1", "m2")
    fixture.cancel_commit_after = frozenset({"m2"})
    with logged() as records, pytest.raises(asyncio.CancelledError):
        await fixture.presence.run(fixture.source, fixture.adapter)
    # The premise: both reads were asked, and the commit after the second raised.
    assert ("confirm_gone", frozenset({"m1"})) in fixture.journal
    assert ("confirm_gone", frozenset({"m2"})) in fixture.journal
    assert fixture.commit_cancelled
    stored = await fixture.runs.latest_run(fixture.source.id, SyncRunKind.PRESENCE)
    assert stored is not None
    assert stored.status is SyncRunStatus.FAILED
    assert stored.error == CANCELLED_ERROR
    assert repairs(meter_reader)[(SOURCE_NAME, "created")] == 1.0
    reported = counts_lines(records)
    assert len(reported) == 1 and reported[0][0] == "INFO", reported
    assert "1 read, 1 created" in reported[0][1]


# -- what a pass says -----------------------------------------------------------


async def _one_of_each_repair(fixture: _Fixture) -> None:
    """A held row that is gone, a listed id with no row, and a listed retracted row."""
    await fixture.walked()
    await fixture.held("m1", "m2")
    await fixture.held_retracted("m4")
    fixture.served("m1", "m3", "m4")


async def test_a_pass_publishes_each_repaired_title_with_its_availability(
    fixture: _Fixture,
) -> None:
    await _one_of_each_repair(fixture)
    done = await fixture.run()
    assert done.status is SyncRunStatus.COMPLETED
    repaired = await fixture.rows("m2", "m3", "m4")
    titles = {stored.title_id for stored in repaired.values() if stored is not None}
    # The premise: three rows, each matched to its own title.
    assert len(titles) == 3 and None not in titles
    published = fixture.events.published
    assert len(published) == 3
    assert {event.title_id for event in published} == titles
    for event in published:
        assert event.kind is ClientEventKind.TITLE_UPDATED
        assert event.data == {"fields": ["availability"]}


async def test_the_counter_counts_each_kind(
    fixture: _Fixture, meter_reader: InMemoryMetricReader
) -> None:
    await _one_of_each_repair(fixture)
    first = await fixture.run()
    assert first.items_retracted == 1
    expected = {
        (SOURCE_NAME, "retracted"): 1.0,
        (SOURCE_NAME, "created"): 1.0,
        (SOURCE_NAME, "restored"): 1.0,
    }
    assert repairs(meter_reader) == expected
    second = await fixture.run()
    assert second.status is SyncRunStatus.COMPLETED
    assert second.items_retracted == 0
    assert repairs(meter_reader) == expected


async def test_one_info_line_gives_the_counts(fixture: _Fixture) -> None:
    await fixture.walked()
    await fixture.held("m1", "m2", "m3", "m4")
    await fixture.held_retracted("m6")
    fixture.served("m1", "m2", "m4", "m5", "m6")
    fixture.adapter.unlist("m4")
    ids = ["m1", "m2", "m3", "m4", "m5", "m6"]
    known = {one for one, stored in (await fixture.rows(*ids)).items() if stored is not None}
    with logged() as records:
        done = await fixture.run()
    listed = {one for page in fixture.adapter.pages for one in page}
    candidates = fixture.adapter.asked[0]
    reads = [one for asked in fixture.adapter.asked[1:] for one in asked]
    created = [one for one in reads if one not in known]
    assert done.status is SyncRunStatus.COMPLETED
    assert (len(listed), len(candidates), len(reads), len(created)) == (4, 2, 2, 1)
    after = await fixture.rows(*candidates)
    gone = [one for one, stored in after.items() if stored is not None and not stored.available]
    assert len(gone) == 1
    expected = (
        f"{SOURCE_NAME}'s presence pass: {len(listed)} listed, {len(candidates)} asked, "
        f"{len(gone)} gone, {len(candidates) - len(gone)} served, {len(reads)} read, "
        f"{len(created)} created, {len(reads) - len(created)} restored"
    )
    assert counts_lines(records) == [("INFO", expected)]
    assert expected == (
        "Living Room Emby's presence pass: 4 listed, 2 asked, 1 gone, 1 served, 2 read, "
        "1 created, 1 restored"
    )


# -- the heartbeat --------------------------------------------------------------


async def test_a_beat_moves_the_heartbeat_while_the_listing_runs() -> None:
    fixture = _Fixture(heartbeat_seconds=0.01)
    await fixture.walked()
    fixture.served("m1", "m2", "m3", "m4", "m5", "m6")
    fixture.adapter.page_delay = 0.05
    done = await fixture.run()
    assert done.status is SyncRunStatus.COMPLETED
    assert len(set(fixture.heartbeats)) >= 2, fixture.heartbeats


async def test_an_abandoned_pass_is_closed_before_a_new_one_starts(fixture: _Fixture) -> None:
    await fixture.walked()
    fixture.served("m1")
    stale = CLOCK_START - STALE_AFTER - timedelta(seconds=1)
    abandoned = SyncRun(
        source_id=fixture.source.id,
        kind=SyncRunKind.PRESENCE,
        started_at=stale,
        heartbeat_at=stale,
    )
    await fixture.runs.add(abandoned)
    done = await fixture.run()
    closed = await fixture.runs.get(abandoned.id)
    assert closed is not None
    assert closed.status is SyncRunStatus.FAILED
    assert closed.error == ABANDONED_ERROR
    assert done.id != abandoned.id and done.status is SyncRunStatus.COMPLETED


# -- the read sizes -------------------------------------------------------------


@pytest.mark.parametrize(
    ("sizes", "message"),
    [
        ({"rows_per_read": 0}, "a presence pass reads at least one row at a time, not 0"),
        ({"ids_per_read": 0}, "a presence pass reads at least one id at a time, not 0"),
    ],
)
def test_a_read_size_below_one_is_refused(sizes: dict[str, int], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _Fixture(**sizes)


async def test_a_read_size_of_one_is_accepted() -> None:
    fixture = _Fixture(rows_per_read=1, ids_per_read=1)
    await fixture.walked()
    await fixture.held("m1", "m2")
    fixture.served("m1", "m2", "m3", "m4")
    done = await fixture.run()
    # The premise: more than one row and more than one pending id, each read alone.
    assert fixture.media_items.page_reads == 3
    assert fixture.adapter.asked == [["m3"], ["m4"]]
    assert done.status is SyncRunStatus.COMPLETED
    for one in ("m3", "m4"):
        stored = await fixture.row(one)
        assert stored is not None and stored.available
