"""The presence pass against real Postgres: which rows it writes, and which it leaves alone."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.fakes.event_publisher import FakeEventPublisher
from tests.unit.test_services_presence import Entry, PassAdapter, ReadClock, item, repairs
from usher.db.repositories.episode import PostgresEpisodeRepository
from usher.db.repositories.jobs import PostgresJobQueue
from usher.db.repositories.matching import PostgresTitleMatchRepository
from usher.db.repositories.media_item import PostgresMediaItemRepository
from usher.db.repositories.source import PostgresSourceRepository
from usher.db.repositories.sync import PostgresSyncRunRepository
from usher.db.repositories.title import PostgresTitleRepository
from usher.domain.enums import SourceKind
from usher.domain.ids import new_id
from usher.domain.source import MediaItem, Source
from usher.domain.sync import SyncRun, SyncRunKind, SyncRunStatus
from usher.ports.source import SourceAdapter
from usher.services.ingest import IngestService
from usher.services.matching import MatchService
from usher.services.presence import PresencePass

T0 = datetime(2026, 7, 1, tzinfo=UTC)

HELD = "m1"  # listed, held available
ALTERNATE = "m2"  # not listed, served
REMOVED = "m3"  # not listed, gone
NEW = "m4"  # listed, not held
BACK = "m5"  # listed, held retracted
LOST = "m6"  # not listed, held retracted


class _Seeded:
    """One row of each kind, last seen at `T0`, and the pass over them on the same session."""

    def __init__(self, session: AsyncSession, source: Source) -> None:
        self.session = session
        self.source = source
        self.journal: list[Entry] = []
        self.clock = ReadClock()
        self.adapter = PassAdapter(source, self.clock, self.journal)
        self.runs = PostgresSyncRunRepository(session)
        self.media_items = PostgresMediaItemRepository(session)
        self.events = FakeEventPublisher()
        titles = PostgresTitleRepository(session)
        matching = PostgresTitleMatchRepository(session)
        queue = PostgresJobQueue(session, max_attempts=5, backoff_seconds=30.0)
        self.ingest = IngestService(
            matcher=MatchService(titles=titles, matching=matching, queue=queue),
            matching=matching,
            media_items=self.media_items,
            episodes=PostgresEpisodeRepository(session),
            queue=queue,
        )
        self.presence = PresencePass(
            runs=self.runs,
            media_items=self.media_items,
            ingest=self.ingest,
            events=self.events,
            commit=session.flush,
            rollback=session.rollback,
            close_gap=self._close_gap,
            max_retract_fraction=1.0,
            max_items=1_000,
            now=self.clock,
        )

    async def _close_gap(self, source: Source, adapter: SourceAdapter) -> None:
        return None

    async def seed(self) -> None:
        await self.runs.add(
            SyncRun(
                source_id=self.source.id,
                kind=SyncRunKind.FULL,
                status=SyncRunStatus.COMPLETED,
                started_at=T0,
                finished_at=T0,
            )
        )
        await self.ingest.ingest_batch(
            self.source.id,
            [item(one) for one in (HELD, ALTERNATE, REMOVED, BACK, LOST)],
            observed_at=T0,
        )
        await self.media_items.retract(
            self.source.id, [BACK, LOST], unseen_since=T0 + timedelta(seconds=1)
        )
        for one in (HELD, ALTERNATE, NEW, BACK):
            self.adapter.seed(item(one), T0)
        self.adapter.unlist(ALTERNATE)
        await self.session.flush()

    async def row(self, external_id: str) -> MediaItem | None:
        return await self.media_items.get_by_external_id(self.source.id, external_id)

    async def version(self, external_id: str) -> tuple[str, str]:
        """The row version, as `xmin` and `ctid` together."""
        found = await self.session.execute(
            text(
                "SELECT xmin::text, ctid::text FROM media_items "
                "WHERE source_id = CAST(:source AS uuid) AND external_id = :external_id"
            ),
            {"source": str(self.source.id), "external_id": external_id},
        )
        xmin, ctid = found.one()
        return str(xmin), str(ctid)

    def listed(self) -> set[str]:
        return {one for page in self.adapter.pages for one in page}

    def published(self) -> set[uuid.UUID | None]:
        return {event.title_id for event in self.events.published}

    async def run(self) -> SyncRun:
        done = await self.presence.run(self.source, self.adapter)
        assert done is not None
        assert done.status is SyncRunStatus.COMPLETED, done.error
        return done


@pytest.fixture
def meter_reader() -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    yield reader


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> _Seeded:
    source = Source(
        kind=SourceKind.EMBY,
        name="Presence Source",
        base_url="https://emby.invalid",
        credentials_ref=f"ref-{new_id()}",
        device_id=str(new_id()),
    )
    await PostgresSourceRepository(session).add(source)
    fixture = _Seeded(session, source)
    await fixture.seed()
    return fixture


async def test_a_listed_held_row_gets_no_write(seeded: _Seeded) -> None:
    before = await seeded.row(HELD)
    assert before is not None and before.available
    version = await seeded.version(HELD)
    await seeded.run()
    assert HELD in seeded.listed()
    after = await seeded.row(HELD)
    assert after is not None
    assert await seeded.version(HELD) == version
    assert after.last_seen_at == before.last_seen_at


async def test_an_unlisted_served_row_gets_no_write(seeded: _Seeded) -> None:
    before = await seeded.row(ALTERNATE)
    assert before is not None and before.available
    version = await seeded.version(ALTERNATE)
    await seeded.run()
    assert ALTERNATE not in seeded.listed()
    assert await seeded.version(ALTERNATE) == version


async def test_an_unlisted_gone_row_is_retracted_and_its_title_published(
    seeded: _Seeded,
) -> None:
    before = await seeded.row(REMOVED)
    assert before is not None and before.available and before.title_id is not None
    done = await seeded.run()
    assert REMOVED not in seeded.listed()
    after = await seeded.row(REMOVED)
    assert after is not None and not after.available
    assert done.items_retracted == 1
    assert before.title_id in seeded.published()


async def test_a_listed_id_with_no_row_is_created_when_its_read_began(seeded: _Seeded) -> None:
    assert await seeded.row(NEW) is None
    await seeded.run()
    assert NEW in seeded.listed()
    after = await seeded.row(NEW)
    assert after is not None and after.available and after.title_id is not None
    assert after.last_seen_at == seeded.adapter.read_began[NEW]
    assert after.title_id in seeded.published()


async def test_a_listed_retracted_row_is_restored(
    seeded: _Seeded, meter_reader: InMemoryMetricReader
) -> None:
    before = await seeded.row(BACK)
    assert before is not None and not before.available and before.title_id is not None
    await seeded.run()
    assert BACK in seeded.listed()
    after = await seeded.row(BACK)
    assert after is not None and after.available
    assert repairs(meter_reader)[("Presence Source", "restored")] == 1
    assert before.title_id in seeded.published()


async def test_an_unlisted_retracted_row_is_untouched_and_never_asked_about(
    seeded: _Seeded,
) -> None:
    before = await seeded.row(LOST)
    assert before is not None and not before.available
    version = await seeded.version(LOST)
    await seeded.run()
    assert LOST not in seeded.listed()
    # The premise: the pass asked the source something.
    assert seeded.adapter.confirm_calls
    assert await seeded.version(LOST) == version
    assert not any(LOST in asked for asked in seeded.adapter.confirm_calls)


async def test_a_row_a_push_stamps_after_asked_at_is_spared(seeded: _Seeded) -> None:
    before = await seeded.row(REMOVED)
    assert before is not None and before.available

    async def stamp(asked: list[str]) -> None:
        if REMOVED in asked:
            await seeded.media_items.mark_seen(seeded.source.id, [REMOVED], seen_at=seeded.clock())
            await seeded.session.flush()

    seeded.adapter.before_answer = stamp
    done = await seeded.run()
    # The premise: the source was asked about the row once, and no longer serves it.
    assert sum(asked.count(REMOVED) for asked in seeded.adapter.asked) == 1
    assert REMOVED not in seeded.listed()
    after = await seeded.row(REMOVED)
    assert after is not None and after.available
    assert done.items_retracted == 0
