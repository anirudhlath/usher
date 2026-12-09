"""The server process's background lanes."""

import asyncio
import contextlib
import dataclasses
import gc
import inspect
import io
import json
import time
import uuid
import warnings
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from loguru import logger
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr

from tests.fakes.bulk_catalog_repository import FakeBulkCatalogRepository
from tests.fakes.collection_repository import FakeCollectionRepository
from tests.fakes.credential_store import FakeCredentialStore
from tests.fakes.credit_repository import FakeCreditRepository
from tests.fakes.curated_row_repository import FakeCuratedRowRepository
from tests.fakes.embedding import FakeEmbedder
from tests.fakes.emby_harness import gauge_readings
from tests.fakes.episode_repository import FakeEpisodeRepository
from tests.fakes.event_publisher import FakeEventPublisher
from tests.fakes.image_repository import FakeImageRepository
from tests.fakes.import_run_repository import FakeImportRunRepository
from tests.fakes.job_queue import FakeJobQueue
from tests.fakes.llm_call_repository import FakeLLMCallRepository
from tests.fakes.llm_client import FakeLLMClient
from tests.fakes.media_item_repository import FakeMediaItemRepository
from tests.fakes.person_repository import FakePersonRepository
from tests.fakes.raw_payload_store import FakeRawPayloadStore
from tests.fakes.row_provider import FakeRow, FakeRowProvider
from tests.fakes.row_provider_settings_repository import FakeRowProviderSettingsRepository
from tests.fakes.search_index import (
    FakePrefixSuggestIndex,
    FakeSearchIndex,
    FakeSuggestIndex,
)
from tests.fakes.seed_row_repository import FakeSeedRowRepository
from tests.fakes.source_adapter import FakeSourceAdapter
from tests.fakes.source_repository import FakeSourceRepository
from tests.fakes.sync_run_repository import FakeSyncRunRepository
from tests.fakes.taste_repository import FakeTasteRepository
from tests.fakes.title_embedding_repository import FakeTitleEmbeddingRepository
from tests.fakes.title_match_repository import FakeTitleMatchRepository
from tests.fakes.title_neighbor_repository import FakeTitleNeighborRepository
from tests.fakes.title_repository import FakeTitleRepository
from tests.fakes.watch_state_repository import FakeWatchStateRepository
from tests.unit.rows import Library
from usher import composition, telemetry
from usher.api.lanes import LaneSupervisor
from usher.composition import NO_CREDENTIALS, Pipeline, SourceRegistry
from usher.config import Settings
from usher.domain.enums import EnrichmentState, SourceKind, TitleKind
from usher.domain.ids import new_id
from usher.domain.jobs import Job, JobKind, JobPriority, JobStatus
from usher.domain.rows import BuiltRow, RowCard
from usher.domain.source import Source
from usher.domain.sync import SyncRun, SyncRunKind, SyncRunStatus
from usher.domain.title import Title
from usher.domain.watch import User
from usher.ports.credentials import SourceCredentials
from usher.ports.embedding import Embedder
from usher.ports.errors import PortAuthFailed, PortUnavailable
from usher.ports.events import ClientEventKind, EventPublisher
from usher.ports.jobs import JobQueue, JobRequest
from usher.ports.llm import LLMClient
from usher.ports.repository import (
    MediaItemRepository,
    RowProviderSettingsRepository,
    SyncRunRepository,
    WatchStateRepository,
)
from usher.ports.rows import RowContext, RowProvider, ScoredRow
from usher.ports.scheduler import JobOutcome, ScheduledJob
from usher.ports.source import (
    SourceAdapter,
    SourceAdapterFactory,
    SourceEvent,
    SourceEventKind,
    SourceItem,
    SourceItemKind,
)
from usher.services.curation_pool import CandidatePoolService
from usher.services.home import SCREEN_STALE_GRACE, HomeService
from usher.services.ingest import IngestService
from usher.services.jobs import DEFAULT_LEASE_SECONDS
from usher.services.matching import MatchService
from usher.services.presence_job import PRESENCE_JOB_NAME
from usher.services.reconcile import AfterSeed, ReconcileService
from usher.services.rows import ROW_PROVIDERS
from usher.services.rows.cache import Freshness, RefreshQueue, RowCache
from usher.services.scheduler import Scheduler
from usher.services.search import SearchService
from usher.services.similar import SimilarityService
from usher.services.taste import TasteService
from usher.services.watch_sync import WatchStateSyncService
from usher.telemetry import register_push_gauges

_EMBEDDING_MODEL = "fake:test-embedding"

CREDENTIALS = SourceCredentials(username="usher", password=SecretStr("correct-horse-battery"))
USER_ID = new_id()


def _source(name: str, *, enabled: bool = True) -> Source:
    return Source(
        kind=SourceKind.EMBY,
        name=name,
        base_url=f"https://{name.lower()}.invalid",
        credentials_ref=f"ref-{name}",
        device_id=str(new_id()),
        enabled=enabled,
    )


def _item(external_id: str) -> SourceItem:
    return SourceItem(
        external_id=external_id,
        kind=SourceItemKind.MOVIE,
        name="Arrival",
        year=2016,
        provider_ids={"tmdb": "329865"},
    )


class _CrashingAdapter(FakeSourceAdapter):
    """A lane whose `events()` raises a bug rather than a `UsherPortError`.

    `PushSupervisor.run` deliberately does not catch that.
    """

    def events(self) -> AbstractAsyncContextManager[AsyncIterator[SourceEvent]]:
        raise ZeroDivisionError("a bug in the lane")


class _DownAdapter(FakeSourceAdapter):
    """A lane whose every connection fails, which is an outage rather than a bug."""

    def events(self) -> AbstractAsyncContextManager[AsyncIterator[SourceEvent]]:
        raise PortUnavailable("down")


class _RejectedAdapter(FakeSourceAdapter):
    """A lane whose every login is rejected, which waits a day rather than an outage's backoff."""

    def events(self) -> AbstractAsyncContextManager[AsyncIterator[SourceEvent]]:
        raise PortAuthFailed("rejected")


class _SlowAdapter(FakeSourceAdapter):
    """Records the wall-clock window its lane spent resolving a pushed id.

    Real time, in a public method the real applier calls, because a fake
    that never truly suspends is not a concurrency test: the loop would run
    each task through its whole cycle before starting the next and two
    correct lanes would show no overlap at all.
    """

    def __init__(self, source: Source) -> None:
        super().__init__(source)
        self.window: tuple[float, float] | None = None

    async def get_item(self, external_id: str) -> SourceItem | None:
        started = time.perf_counter()
        try:
            await asyncio.sleep(0.04)
            return await super().get_item(external_id)
        finally:
            self.window = (started, time.perf_counter())


class _Adapters(SourceAdapterFactory):
    """Hands out one `FakeSourceAdapter` per source and remembers them.

    Remembering them is what lets a case push an event at a *running* lane's channel.
    """

    def __init__(self) -> None:
        self.built: dict[str, FakeSourceAdapter] = {}
        self.crashing: set[str] = set()
        self.down: set[str] = set()
        self.rejecting: set[str] = set()
        self.slow: set[str] = set()
        # Two spellings of one precondition: `library` seeds items, and `prepare`, which runs
        # first, does any other set-up. `_start_lane` hands the adapter straight to
        # `PushSupervisor.run`, which closes the gap as soon as it connects, so seeding off
        # `built[...]` afterwards races the walk under observation -- and losing that race
        # reads as a library of zero items, which is exactly what a broken ceiling produces.
        self.prepare: Callable[[FakeSourceAdapter], None] | None = None
        self.library: list[tuple[SourceItem, datetime]] = []
        # Every source name `build` was asked for, in order. `built` keeps only the latest
        # adapter per source, so a rebuild is counted here.
        self.builds: list[str] = []

    def crash(self, name: str) -> None:
        self.crashing.add(name)

    def stock(self, item: SourceItem, changed_at: datetime) -> None:
        self.library.append((item, changed_at))

    def build(self, source: Source, credentials: SourceCredentials) -> SourceAdapter:
        if source.name in self.crashing:
            kind: type[FakeSourceAdapter] = _CrashingAdapter
        elif source.name in self.down:
            kind = _DownAdapter
        elif source.name in self.rejecting:
            kind = _RejectedAdapter
        elif source.name in self.slow:
            kind = _SlowAdapter
        else:
            kind = FakeSourceAdapter
        adapter = kind(source)
        if self.prepare is not None:
            self.prepare(adapter)
        for item, changed_at in self.library:
            adapter.seed(item, changed_at)
        self.built[source.name] = adapter
        self.builds.append(source.name)
        return adapter


class _CountingQueue(FakeJobQueue):
    """A queue that remembers how often the worker lane asked it things.

    Shared across every unit of work, because the lane builds a fresh
    `Pipeline` per pass and a per-pass queue would reset the counters this
    file's "once, not per pass" case is entirely about.
    """

    def __init__(self) -> None:
        super().__init__()
        self.claims = 0
        self.requeues = 0
        self.requeue_ages: list[float] = []
        # What a pass raises, for the one case about what a crashed pass
        # records. `None` by default so every other case is untouched: this is
        # the shortest path from `_run_worker`'s `try` to an exception, since
        # `JobWorker._pass` claims before it runs anything.
        self.failure: BaseException | None = None
        # What each pass *asked for*, which is the observable half of
        # `run_once` claiming `list(self._handlers)`: a lane with no model
        # must not ask for `index` work at all.
        self.claimed_kinds: list[tuple[JobKind, ...]] = []

    async def claim(self, kinds: Sequence[JobKind], *, limit: int = 1) -> list[Job]:
        self.claims += 1
        self.claimed_kinds.append(tuple(kinds))
        if self.failure is not None:
            raise self.failure
        return await super().claim(kinds, limit=limit)

    async def requeue_running(self, *, older_than_seconds: float = 0.0) -> int:
        self.requeues += 1
        # Recorded, not just counted: the *age* is the whole difference between
        # recovery and theft, and a lane that called this bare would answer
        # "1 requeue" exactly as a correct one does.
        self.requeue_ages.append(older_than_seconds)
        return await super().requeue_running(older_than_seconds=older_than_seconds)


class _RecordingReconcile(ReconcileService):
    """A `ReconcileService` that says which walks it was asked for.

    A subclass that **delegates** rather than a spy that returns nothing:
    the gap-closer's guard is only observable as "this walk did not happen",
    and `walks == []` is equally what a `reconcile` that does nothing at all
    produces. The arm that is *not* refused has to walk for real, or the
    positive control is as hollow as the absence claim it protects.
    """

    def __init__(
        self,
        walks: list[tuple[str, SyncRunKind]],
        ceilings: list[int],
        *,
        ingest: IngestService,
        media_items: MediaItemRepository,
        runs: SyncRunRepository,
        events: EventPublisher,
        commit: Callable[[], Awaitable[None]],
        rollback: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(
            ingest=ingest,
            media_items=media_items,
            runs=runs,
            events=events,
            commit=commit,
            rollback=rollback,
        )
        self._walks = walks
        self._ceilings = ceilings

    async def reconcile(
        self,
        source: Source,
        kind: SyncRunKind,
        adapter: SourceAdapter,
        *,
        max_items: int = 0,
        plan: bool = True,
        after_seed: AfterSeed | None = None,
    ) -> SyncRun:
        self._walks.append((source.name, kind))
        # Recorded as well as counted, for the reason `_CountingQueue`
        # records `older_than_seconds`: the ceiling's correctness is in
        # *what the lane passed*, and "the gap closed" is what a lane
        # passing nothing produces too.
        self._ceilings.append(max_items)
        return await super().reconcile(
            source, kind, adapter, max_items=max_items, plan=plan, after_seed=after_seed
        )


class _RecordingWatchSync(WatchStateSyncService):
    """The other half of `_close_gap`, recorded on the same terms.

    Without it "the gap-closer *returned*" is unstated: a refusal spelled as
    an early exit from the item lane alone still walks `watch_state()` -- two
    filtered listings or a delta, an upstream walk all the same, one method over.
    """

    def __init__(
        self,
        walks: list[str],
        *,
        media_items: MediaItemRepository,
        watch_states: WatchStateRepository,
        runs: SyncRunRepository,
        queue: JobQueue,
        commit: Callable[[], Awaitable[None]],
        rollback: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(
            media_items=media_items,
            watch_states=watch_states,
            runs=runs,
            queue=queue,
            commit=commit,
            rollback=rollback,
        )
        self._walks = walks

    async def sync(
        self,
        source: Source,
        adapter: SourceAdapter,
        *,
        user_id: uuid.UUID,
        since_at_most: datetime | None = None,
        beat: Callable[[], Awaitable[object]] | None = None,
    ) -> SyncRun:
        self._walks.append(source.name)
        return await super().sync(
            source, adapter, user_id=user_id, since_at_most=since_at_most, beat=beat
        )


@dataclass(slots=True)
class _Fakes:
    """One set of repositories, shared across every unit of work.

    A fresh `Pipeline` per call would model a fresh *session*, which is
    right; fresh repositories would model a fresh *database*, which is not,
    and would make everything a lane wrote invisible to the next assertion.
    """

    sources: FakeSourceRepository
    credentials: FakeCredentialStore
    media_items: FakeMediaItemRepository
    # Shared too, so a case can seed a title that a presence pass's own unit of work matches.
    titles: FakeTitleRepository
    # Shared for the reason the docstring gives, and it is load-bearing for the gap-
    # closer's guard specifically: "has this source ever completed an item-lane run" is
    # a question about the *database*, so a `sync_runs` table minted per unit of work
    # answers "no" for every source forever.
    runs: FakeSyncRunRepository
    queue: _CountingQueue
    adapters: _Adapters
    events: FakeEventPublisher
    # Which walks the push lanes' gap-closer actually asked for. Two lists
    # rather than one, because `_close_gap` runs two lanes in a stated order
    # and a refusal has to stop both.
    reconciled: list[tuple[str, SyncRunKind]]
    # The `max_items` each of those walks was handed, in the same order.
    # Separate from `reconciled` rather than a third tuple slot, so every
    # assertion written before the ceiling existed still reads.
    gap_ceilings: list[int]
    watch_synced: list[str]
    commits: list[float]
    # When each unit of work was opened. The `rows.refresh` lane's whole
    # premise is that it runs on a session it opened itself rather than on a
    # request's, and a count of opens is what a fake can honestly carry --
    # `tests/integration/test_rows_refresh.py` is where the *session* claim is
    # made against real ones.
    units_of_work: list[float]


def _pipeline(
    fakes: _Fakes,
    settings: Settings,
    providers: Sequence[RowProvider] = ROW_PROVIDERS,
    provider_settings: RowProviderSettingsRepository | None = None,
) -> Pipeline:
    titles = fakes.titles
    matching = FakeTitleMatchRepository(titles)
    embeddings = FakeTitleEmbeddingRepository()
    neighbors = FakeTitleNeighborRepository()
    queue = fakes.queue
    episodes = FakeEpisodeRepository()
    watch_states = FakeWatchStateRepository()
    runs = fakes.runs
    matcher = MatchService(titles=titles, matching=matching, queue=queue)
    ingest = IngestService(
        matcher=matcher,
        matching=matching,
        media_items=fakes.media_items,
        episodes=episodes,
        queue=queue,
    )

    async def commit() -> None:
        fakes.commits.append(time.perf_counter())

    async def rollback() -> None:
        return None

    # Real fakes rather than `None`: `build_worker` constructs
    # `DeriveService` eagerly whenever a provider is present, so an unused
    # slot here would fail at construction instead of at the lane behaviour
    # each of these cases is about.
    people = FakePersonRepository()
    # One instance, three consumers, because that is what the composition root produces:
    # `build_pipeline` and `build_search_service` each construct a
    # `PostgresTasteRepository` over the **same session**, so they read one table.
    taste_rows = FakeTasteRepository(watch_states)
    taste = TasteService(
        watch_states=watch_states,
        embeddings=embeddings,
        titles=titles,
        taste=taste_rows,
        embedder=None,
        now=lambda: datetime.now(UTC),
    )
    return Pipeline(
        sources=fakes.sources,
        credentials=fakes.credentials,
        titles=titles,
        matching=matching,
        media_items=fakes.media_items,
        episodes=episodes,
        watch_states=watch_states,
        payloads=FakeRawPayloadStore(),
        bulk=FakeBulkCatalogRepository(),
        import_runs=FakeImportRunRepository(),
        runs=runs,
        queue=queue,
        embeddings=embeddings,
        neighbors=neighbors,
        taste_rows=taste_rows,
        people=people,
        credits=FakeCreditRepository(people, titles),
        collections=FakeCollectionRepository(),
        # A real fake for the same reason `people` above is one: the worker
        # lane's `DeriveService` is constructed eagerly and takes this slot.
        images=FakeImageRepository(),
        adapters=fakes.adapters,
        matcher=matcher,
        ingest=ingest,
        reconcile=_RecordingReconcile(
            fakes.reconciled,
            fakes.gap_ceilings,
            ingest=ingest,
            media_items=fakes.media_items,
            runs=runs,
            events=fakes.events,
            commit=commit,
            rollback=rollback,
        ),
        watch=_RecordingWatchSync(
            fakes.watch_synced,
            media_items=fakes.media_items,
            watch_states=watch_states,
            runs=runs,
            queue=queue,
            commit=commit,
            rollback=rollback,
        ),
        # Over the port doubles rather than `cast(Any, None)`: no lane reads
        # it, but a field left unset here is one a lane could start reading
        # without this file noticing.
        search=SearchService(
            FakeSearchIndex(),
            FakePrefixSuggestIndex(),
            FakeSuggestIndex(),
            titles,
            fakes.media_items,
            watch_states,
            taste_rows,
            embeddings,
            result_limit=settings.search_result_limit,
        ),
        similar=SimilarityService(
            embeddings, neighbors, titles, commit, embedding_model=_EMBEDDING_MODEL
        ),
        # The real registry unless a case says otherwise. The `rows.refresh`
        # lane composes a whole screen, so its cases substitute a fake
        # provider they can gate and count -- running ten real providers
        # against these fakes would make the case about the providers.
        row_providers=tuple(providers),
        # The overrides table. Absent, the fake answers `{}` -- which is the
        # shipped state of the real table and therefore "every provider
        # composes", so every case written before the toggle existed keeps
        # meaning what it meant.
        row_provider_settings=provider_settings or FakeRowProviderSettingsRepository(),
        # Over the port double rather than `cast(Any, None)`, and no longer only on the
        # terms `search` above states: the worker lane *writes* this one whenever it
        # holds an `LLMClient`, because `build_curation_service` takes
        # `rows=pipeline.curated_rows` and a generation replaces the household's shelves
        # through it.
        curated_rows=FakeCuratedRowRepository(),
        # The `rows.refresh` lane builds a `RowContext` from this pipeline, and
        # `BecauseYouWatchedProvider` reads the record through it.
        seed_rows=FakeSeedRowRepository(),
        # Over the port double for the same reason, one table over. The
        # worker lane *does* reach this one whenever it holds an
        # `LLMClient` -- `build_curation_service` writes the cost ledger
        # through it -- so an unset field here is an `AttributeError` on
        # the first generation rather than a compile error.
        llm_calls=FakeLLMCallRepository(),
        taste=taste,
        # Read by the worker lane on the same terms as the two above:
        # `build_curation_service` takes `pool=pipeline.pool`, and the pool is the first
        # thing a generation asks for.
        pool=CandidatePoolService(titles=titles, embeddings=embeddings, taste=taste, size=8),
        events=fakes.events,
        commit=commit,
        rollback=rollback,
    )


class _Clock:
    """The supervisor's clock, moved by hand, starting at `1_000.0` so a delta is not a reading."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _settings(**overrides: object) -> Settings:
    """The one spelling of this file's `Settings`.

    Extracted from `_supervisor` so a case that wants a `Pipeline` and no
    supervisor can have one without reaching into `LaneSupervisor._work`,
    and without a second literal drifting from this one.
    """
    return Settings(
        database_url="postgresql+asyncpg://u:p@127.0.0.1:1/usher",
        secret_key="0" * 32,
        **overrides,  # type: ignore[arg-type]
    )


def _supervisor(
    fakes: _Fakes,
    *,
    worker_idle_seconds: float = 5.0,
    embedder: Embedder | None = None,
    client: LLMClient | None = None,
    rows: RowCache | None = None,
    refreshes: RefreshQueue | None = None,
    providers: Sequence[RowProvider] = ROW_PROVIDERS,
    provider_settings: RowProviderSettingsRepository | None = None,
    clock: Callable[[], float] = time.monotonic,
    **overrides: object,
) -> LaneSupervisor:
    settings = _settings(**overrides)

    @asynccontextmanager
    async def work() -> AsyncIterator[Pipeline]:
        # A real `await` on the way in, which is what the production shape
        # has (`async with sessions()`), so `_settle`'s ten turns are
        # exercising something rather than being decorative.
        await asyncio.sleep(0)
        fakes.units_of_work.append(time.perf_counter())
        yield _pipeline(fakes, settings, providers, provider_settings)

    return LaneSupervisor(
        settings,
        work,
        fakes.events,
        user_id=_user_id,
        embedder=embedder,
        client=client,
        rows=rows,
        refreshes=refreshes,
        idle_seconds=worker_idle_seconds,
        clock=clock,
    )


async def _user_id() -> uuid.UUID:
    return USER_ID


@pytest.fixture
def meter_reader() -> Iterator[InMemoryMetricReader]:
    """A provider of this test's own; `tests/conftest.py` resets the set-once global."""
    reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    yield reader


@pytest.fixture
def fakes() -> _Fakes:
    return _Fakes(
        sources=FakeSourceRepository(),
        credentials=FakeCredentialStore(),
        media_items=FakeMediaItemRepository(),
        titles=FakeTitleRepository(),
        runs=FakeSyncRunRepository(),
        queue=_CountingQueue(),
        adapters=_Adapters(),
        events=FakeEventPublisher(),
        reconciled=[],
        gap_ceilings=[],
        watch_synced=[],
        commits=[],
        units_of_work=[],
    )


async def _seed(fakes: _Fakes, source: Source) -> None:
    await fakes.sources.add(source)
    await fakes.credentials.put(source.credentials_ref, CREDENTIALS, owner_id=source.id)


async def _settle() -> None:
    """Let every freshly created task reach its first suspension point.

    Ten turns rather than one: a lane's first act is to open a unit of work,
    then read the source list, then connect -- and a single `sleep(0)`
    yields once, which is enough for a bare mock and not enough for anything
    that actually awaits. Asserting after one turn is how a lane test passes
    against a supervisor that starts nothing.
    """
    for _ in range(10):
        await asyncio.sleep(0)


async def _item_run(fakes: _Fakes, source: Source, status: SyncRunStatus) -> None:
    """One finished `FULL` run for `source`, in whatever state.

    `FULL` rather than `DELTA` because it is the run an operator's
    `usher sync` leaves behind, which is the state the refusal below is
    telling them to reach.
    """
    await fakes.runs.add(
        SyncRun(
            source_id=source.id,
            kind=SyncRunKind.FULL,
            status=status,
            finished_at=datetime.now(UTC),
        )
    )


def _refusals(lines: list[str]) -> list[str]:
    """Every gap-close refusal a `WARNING` sink has captured.

    Filtered on the subject and never on the level, because the sink is
    already the level filter: a refusal downgraded to `DEBUG` -- invisible
    at any shipped `USHER_LOG_LEVEL` -- never reaches this list at all.
    The `WARNING|` prefix each line carries is the other direction, an
    upgrade to `ERROR`.

    Where that absence is reported is the drain, not a count assertion: with the
    downgrade in place the refusal list stays empty, so every `_drain` waiting on
    it expires and the case dies on the deadline before any assertion below it
    runs. That is why `_drain` takes a `note` -- the deadline is the reporting
    site, so the counts have to be in its message.
    """
    return [line for line in lines if "gap" in line]


# -- the push lanes -----------------------------------------------------


async def test_a_lane_is_started_for_each_enabled_source(fakes: _Fakes) -> None:
    await _seed(fakes, _source("A"))
    await _seed(fakes, _source("B"))
    await _seed(fakes, _source("C", enabled=False))
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.running_sources() == ["A", "B"]
    finally:
        await supervisor.stop()


async def test_a_source_added_later_gets_a_lane_without_a_restart(fakes: _Fakes) -> None:
    """PRD 08: sources are added "through the admin API, with no compose edit and no restart".

    A lane set fixed at startup makes that false for push alone.
    """
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.running_sources() == []
        await _seed(fakes, _source("A"))
        await supervisor.refresh()
        await _settle()
        assert supervisor.running_sources() == ["A"]
    finally:
        await supervisor.stop()


async def test_the_refresher_picks_a_source_up_on_its_own_interval(fakes: _Fakes) -> None:
    """The refresher picks a source up on its own interval, unprompted.

    The case above calls `refresh()` by hand, so it passes against a supervisor with
    no refresh loop at all -- and a lane set fixed at startup is exactly what a source
    must not need a restart for. This one seeds after `start()` and never calls
    `refresh()`. A real interval rather than zero, because
    `push_source_refresh_seconds` is `gt=0` and a loop that slept for nothing would
    spin.
    """
    supervisor = _supervisor(fakes, push_source_refresh_seconds=0.01)
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.running_sources() == []
        await _seed(fakes, _source("A"))
        await _drain(lambda: supervisor.running_sources() == ["A"], bound=2.0)
    finally:
        await supervisor.stop()


async def test_a_disabled_source_has_its_lane_cancelled(fakes: _Fakes) -> None:
    """`enabled` is how an operator parks a server that is being rebuilt.

    A lane that kept reconnecting would keep the backoff schedule warm against a
    machine nobody wants touched.
    """
    source = _source("A")
    await _seed(fakes, source)
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.running_sources() == ["A"]
        await fakes.sources.update(source.evolve(enabled=False))
        await supervisor.refresh()
        await _settle()
        assert supervisor.running_sources() == []
        assert fakes.adapters.built["A"]._closed is True
    finally:
        await supervisor.stop()


async def test_stopping_cancels_every_lane_and_closes_every_adapter(fakes: _Fakes) -> None:
    await _seed(fakes, _source("A"))
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    await supervisor.stop()
    assert supervisor.running_sources() == []
    assert supervisor.worker_running() is False
    assert all(adapter._closed for adapter in fakes.adapters.built.values())


async def test_a_source_with_no_credentials_is_skipped_and_the_others_still_run(
    fakes: _Fakes,
) -> None:
    """The same reasoning `usher sync` applies one layer over.

    An operator with two sources needs the second to run when the first's credential
    row has gone missing.
    """
    broken = _source("A")
    await fakes.sources.add(broken)  # no credential row
    await _seed(fakes, _source("B"))
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.running_sources() == ["B"]
    finally:
        await supervisor.stop()


async def test_push_availability_for_a_source_with_no_lane_is_not_probed(
    fakes: _Fakes,
) -> None:
    """`None` is an absence and `False` is a claim.

    A supervisor with no lane for a source has only the first to offer.
    `GET /admin/sources/{id}/status` renders this straight through, so a `False` here
    turns "nobody has looked" into "push is broken" on every admin screen for every
    source whose lane has not started -- which is every source in a
    `USHER_PUSH_ENABLED=false` deployment.
    """
    supervisor = _supervisor(fakes)
    assert supervisor.push_available(new_id()) is None
    await _seed(fakes, _source("A"))
    await supervisor.start()
    await _settle()
    try:
        source = (await fakes.sources.list_all())[0]
        assert supervisor.push_available(source.id) is False
        assert supervisor.push_available(new_id()) is None
    finally:
        await supervisor.stop()


# -- the gap-closing delta ----------------------------------------------


async def test_a_source_with_no_completed_run_is_not_gap_closed_and_the_operator_is_told(
    fakes: _Fakes,
) -> None:
    """A delta with no cursor is a full walk wearing a delta's name.

    The lane is the one caller nobody typed a command for, so it refuses and says so.
    """
    atrium, belfry, cellar = _source("Atrium"), _source("Belfry"), _source("Cellar")
    for source in (atrium, belfry, cellar):
        await _seed(fakes, source)
    await _item_run(fakes, belfry, SyncRunStatus.FAILED)
    await _item_run(fakes, cellar, SyncRunStatus.COMPLETED)
    supervisor = _supervisor(fakes)
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{level.name}|{message}")
    try:
        await supervisor.start()
        # Every lane has *decided*: it either walked or refused.
        await _drain(
            lambda: len(fakes.reconciled) + len(_refusals(lines)) >= 3,
            note=lambda: (
                f"only {len(fakes.reconciled)} walked and {len(_refusals(lines))} refused "
                f"of 3 sources: reconciled={fakes.reconciled} refusals={_refusals(lines)}"
            ),
        )
        # ...and then the one arm that is gap-closed finishes its pair, so
        # "the refusal returns" is asserted against a watch lane that is
        # observably reachable.
        await _drain(
            lambda: bool(fakes.watch_synced),
            note=lambda: (
                "no source reached the watch lane, so the arm that is *not* refused never "
                f"finished its pair: reconciled={fakes.reconciled}"
            ),
        )
    finally:
        logger.remove(sink)
        await supervisor.stop()

    assert fakes.reconciled == [("Cellar", SyncRunKind.DELTA)], (
        f"a refusal that refuses everything is not a guard, it is an off switch: {fakes.reconciled}"
    )
    assert fakes.watch_synced == ["Cellar"], (
        "the refusal returns from the gap-closer; it does not fall through to the "
        f"watch lane, which walks the same source: {fakes.watch_synced}"
    )
    refusals = _refusals(lines)
    assert len(refusals) == 2, f"one refusal per refused source, at WARNING: {lines}"
    named = {
        name for name in ("Atrium", "Belfry", "Cellar") if any(name in line for line in refusals)
    }
    assert named == {"Atrium", "Belfry"}, f"the refusal names the source it refused: {refusals}"
    for line in refusals:
        assert line.startswith("WARNING|"), f"the refusal is a WARNING, not an ERROR: {line}"
        # The command and nothing more specific.
        assert "usher sync" in line, (
            f"a refusal that does not say what to run is a dead end: {line}"
        )
        assert "USHER_PUSH_GAP_CLOSE" in line, (
            f"the refusal names the setting that lifts it, or it reads as a wall: {line}"
        )
        # PRD 08's credentials rule, and `reconcile.py`'s own failure line is the local
        # precedent: the *name* is what an operator typed, and it is the positive
        # control that makes the three absences below claims about redaction rather than
        # about an empty string.
        assert atrium.base_url not in line and belfry.base_url not in line
        assert CREDENTIALS.password.get_secret_value() not in line
        assert atrium.credentials_ref not in line and belfry.credentials_ref not in line


async def test_the_gap_closers_delta_carries_the_ceiling_and_the_watch_lane_still_runs_after_it(
    fakes: _Fakes,
) -> None:
    """The ceiling is the item lane's and only the item lane's.

    The watch lane derives its own cursor under its own upstream filter and
    `WatchStateSyncService.sync` takes no ceiling at all, so a gap close whose item
    walk stopped at `USHER_PUSH_GAP_MAX_ITEMS` still runs the watch lane whole. Both
    halves are needed and neither implies the other: without the first the lane closes
    an unbounded gap while looking configured, and the careful spelling of the
    second's defect is `if run.status is FAILED: return` after the item walk, which
    quietly stops the watch lane on every bounded gap close.
    """
    source = _source("Atrium")
    await _seed(fakes, source)
    await _item_run(fakes, source, SyncRunStatus.COMPLETED)

    def stock(adapter: FakeSourceAdapter) -> None:
        """More items than the ceiling, on the lane's own adapter.

        The walk genuinely truncates rather than merely being handed a number.
        """
        for index in range(10):
            adapter.seed(_item(f"a-{index}"), datetime.now(UTC))

    fakes.adapters.prepare = stock
    supervisor = _supervisor(fakes, push_gap_max_items=3)
    try:
        await supervisor.start()
        await _drain(
            lambda: bool(fakes.watch_synced),
            note=lambda: (
                "the item lane's ceiling stopped the watch lane too: "
                f"reconciled={fakes.reconciled} watch_synced={fakes.watch_synced}"
            ),
        )
    finally:
        await supervisor.stop()

    deltas = [
        run
        for run in await fakes.runs.list_for_source(source.id, limit=20)
        if run.kind is SyncRunKind.DELTA
    ]
    assert [run.status for run in deltas] == [SyncRunStatus.FAILED], (
        "the premise: the item walk really did stop at the ceiling, so the watch-lane "
        f"assertion below is about a gap close that truncated: {deltas}"
    )
    assert [run.items_seen for run in deltas] == [3]
    assert fakes.reconciled == [("Atrium", SyncRunKind.DELTA)]
    assert fakes.gap_ceilings == [3], (
        "the gap-closer hands the item lane `USHER_PUSH_GAP_MAX_ITEMS`; a lane passing "
        f"nothing closes an unbounded gap while looking configured: {fakes.gap_ceilings}"
    )
    assert fakes.watch_synced == ["Atrium"], (
        "the ceiling is the item lane's alone -- the watch lane owns a different cursor "
        f"under a different upstream filter and is not bounded by it: {fakes.watch_synced}"
    )
    assert "max_items" not in inspect.signature(WatchStateSyncService.sync).parameters, (
        "and it cannot be, structurally: adding a ceiling to the watch lane is a port-"
        "adjacent signature change, not a quiet argument"
    )


async def test_an_operators_delta_on_a_fresh_source_still_walks(fakes: _Fakes) -> None:
    """The other side of the refusal above, and why it lives in `LaneSupervisor`.

    `usher sync --kind delta` against a source that has never completed a run is an
    operator asking for a walk of everything, and it must keep working -- `cli.py`'s
    `_sync` calls `pipeline.reconcile.reconcile(...)` directly, which is the very
    object the lane refuses *through*. So this drives that same service, on the same
    fakes, and asserts the walk happened: a refusal pushed one layer down would break
    the command with nothing here to notice.
    """
    source = _source("Atrium")
    await _seed(fakes, source)
    adapter = FakeSourceAdapter(source)
    adapter.seed(_item("a-1"), datetime.now(UTC))
    # `_pipeline` directly rather than `LaneSupervisor._work()`: the
    # supervisor is the object this case is deliberately *not* testing, and
    # reaching into its private for a `Pipeline` that `_pipeline` hands out
    # in one call couples the case to a name it has no claim on.
    pipeline = _pipeline(fakes, _settings())
    assert await pipeline.reconcile.cursor_for(source, SyncRunKind.DELTA) is None, (
        "the premise: this source has no cursor, which is what the lane refuses"
    )
    run = await pipeline.reconcile.reconcile(source, SyncRunKind.DELTA, adapter)
    assert run.status is SyncRunStatus.COMPLETED
    assert run.cursor_at is None, "a delta with no completed run walks from no cursor"
    assert run.items_seen == 1, "the operator's delta walked nothing"


async def test_a_deferred_push_event_on_a_cursorless_source_is_refused_and_its_items_are_dropped(
    fakes: _Fakes,
) -> None:
    """`_close_gap` has a **second** caller, and it is on the delivery path."""
    atrium, belfry = _source("Atrium"), _source("Belfry")
    for source in (atrium, belfry):
        await _seed(fakes, source)
    await _item_run(fakes, belfry, SyncRunStatus.COMPLETED)
    supervisor = _supervisor(fakes, push_max_items_per_event=1, push_gap_min_interval_seconds=0.0)
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{level.name}|{message}")
    try:
        await supervisor.start()
        # The reconnect gap settles first, so the deferral's gap below is
        # unambiguously the *second* call on each lane.
        await _drain(
            lambda: len(_refusals(lines)) >= 1 and len(fakes.reconciled) >= 1,
            note=lambda: (
                "neither lane closed its reconnect gap: "
                f"reconciled={fakes.reconciled} refusals={_refusals(lines)}"
            ),
        )
        # Seeded *after* the reconnect walk, and later than the cursor it
        # left behind, so anything that reaches the catalog got there
        # through the second walk rather than the first.
        changed = datetime.now(UTC) + timedelta(hours=1)
        for source in (atrium, belfry):
            adapter = fakes.adapters.built[source.name]
            for external_id in (f"{source.name}-1", f"{source.name}-2"):
                adapter.seed(_item(external_id), changed)
            # Two ids against `push_max_items_per_event=1`, and no payload:
            # `_apply_items` defers rather than resolving them one at a time.
            adapter.push(
                SourceEvent(
                    kind=SourceEventKind.ITEM_UPDATED,
                    external_ids=(f"{source.name}-1", f"{source.name}-2"),
                )
            )
        await _drain(
            lambda: len(_refusals(lines)) >= 2 and len(fakes.reconciled) >= 2,
            note=lambda: (
                "the deferred event never reached a second gap close: "
                f"reconciled={fakes.reconciled} refusals={_refusals(lines)} "
                f"stored={_stored(fakes.media_items)}"
            ),
        )
    finally:
        logger.remove(sink)
        await supervisor.stop()

    assert fakes.reconciled == [("Belfry", SyncRunKind.DELTA)] * 2, (
        "the positive control: a deferred event on a source that *has* a cursor closes a "
        f"second gap, so the deferral path really does reach `_close_gap`: {fakes.reconciled}"
    )
    assert _stored(fakes.media_items) == ["Belfry-1", "Belfry-2"], (
        "the deferred event's items are dropped on a cursorless source -- not applied inline "
        f"and not walked: {_stored(fakes.media_items)}"
    )
    refusals = _refusals(lines)
    assert len(refusals) == 2, (
        f"one refusal for the reconnect gap and one for the deferred event's: {lines}"
    )
    assert all("Atrium" in line for line in refusals), (
        f"both refusals are the cursorless source's: {refusals}"
    )


# -- crash isolation ----------------------------------------------------


async def test_a_lane_that_crashes_does_not_take_the_others_down(fakes: _Fakes) -> None:
    """A lane that raises a bug must cost its own source and no other.

    Two lanes sharing one `TaskGroup` would take the whole set down, and the server
    with them if the group is awaited in the lifespan. `running_sources() == ["B"]`
    alone would not test this: a supervisor whose second lane was created and never
    scheduled reports exactly that, and so does one whose lanes are all cancelled a
    turn later. So the assertion is that B makes *progress after* A's crash -- an item
    pushed once A's task is already `done()` is ingested through B's own lane.
    """
    await _seed(fakes, _source("A"))
    await _seed(fakes, _source("B"))
    fakes.adapters.crash("A")
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.running_sources() == ["B"]
        assert supervisor.crashed_sources() == ["A"]

        survivor = fakes.adapters.built["B"]
        survivor.seed(_item("b-1"), datetime.now(UTC))
        survivor.push(SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("b-1",)))
        await _drain(lambda: _stored(fakes.media_items) == ["b-1"])
    finally:
        # And shutdown itself survives the crashed lane.
        await supervisor.stop()


async def test_two_lanes_run_at_the_same_time_rather_than_one_after_the_other(
    fakes: _Fakes,
) -> None:
    """The property crash isolation rests on, observed rather than assumed.

    A count -- "both items were ingested" -- is exactly what a supervisor that ran
    A's lane to completion and *then* B's would also produce. This records the
    wall-clock window each lane spent inside its own adapter's `get_item`, which is
    where `PushApplyService` resolves a pushed id, and asserts the two intersect --
    the shape `JobQueueContract.overlapping()` established. The window is 40 ms of
    *real* time in a public method on the real code path, not a patched private and
    not `sleep(0)`: a fake that never truly suspends lets the loop run each task
    through its whole cycle before starting the next, so two correct lanes would
    score 0.0 and the case would be grading the fake. A serialised supervisor scores
    0.0 and cannot round up to the floor below.
    """
    await _seed(fakes, _source("A"))
    await _seed(fakes, _source("B"))
    fakes.adapters.slow.update({"A", "B"})
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    try:
        for name in ("A", "B"):
            adapter = fakes.adapters.built[name]
            adapter.seed(_item(f"{name}-1"), datetime.now(UTC))
            adapter.push(
                SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=(f"{name}-1",))
            )
        await _drain(lambda: _stored(fakes.media_items) == ["A-1", "B-1"])
    finally:
        await supervisor.stop()
    windows = {}
    for name in ("A", "B"):
        adapter = fakes.adapters.built[name]
        assert isinstance(adapter, _SlowAdapter)
        assert adapter.window is not None, f"{name}'s lane never resolved its pushed id"
        windows[name] = adapter.window
    overlap = _intersection_over_union(windows["A"], windows["B"])
    assert overlap > 0.5, f"the two lanes barely overlapped: {overlap:.1%} of their union"


def _intersection_over_union(a: tuple[float, float], b: tuple[float, float]) -> float:
    overlap = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    union = max(a[1], b[1]) - min(a[0], b[0])
    return 0.0 if union <= 0 else overlap / union


async def test_a_crashed_lane_says_so(fakes: _Fakes) -> None:
    """`_guard`'s `except` delivers a crash that is not silent.

    One task per lane is what isolates the others, so that is not what the `except`
    buys. Without it a crashed lane leaves an unretrieved task exception, which
    CPython reports at garbage-collection time, to stderr, with no source
    name in it. An operator whose second Emby stopped updating would have
    nothing to search for. This is a log assertion on purpose: the log line
    is the deliverable, and it says when the lane is retried.
    """
    await _seed(fakes, _source("A"))
    fakes.adapters.crash("A")
    supervisor = _supervisor(fakes)
    lines: list[str] = []
    sink = logger.add(lines.append, level="TRACE", serialize=True)
    try:
        await supervisor.start()
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
    finally:
        logger.remove(sink)
        await supervisor.stop()
    crash = [json.loads(line)["record"] for line in lines if "crashed" in line]
    assert crash, lines
    assert crash[0]["message"] == (
        "the push lane for A crashed and is retried at the first refresh at least "
        f"{_settings().push_max_backoff_seconds:.0f} s from now: a bug in the lane"
    )
    assert crash[0]["level"]["name"] == "ERROR"
    assert crash[0]["exception"]["type"] == "ZeroDivisionError"


async def test_a_crashed_lane_restarts_on_a_new_adapter_past_the_spacing(
    fakes: _Fakes, meter_reader: InMemoryMetricReader
) -> None:
    """A crashed lane comes back on a new adapter at the first refresh one spacing later.

    One second short of it the lane keeps its crashed adapter, so the source is still named
    and reads 0 rather than vanishing. The refresh standing on the boundary restarts it,
    closes the old adapter once, counts the crash, and the new lane ingests.
    """
    source = _source("A")
    await _seed(fakes, source)
    fakes.adapters.crash("A")
    clock = _Clock()
    spacing = _settings().push_max_backoff_seconds
    supervisor = _supervisor(fakes, clock=clock)
    register_push_gauges(supervisor.push_snapshots)
    await supervisor.start()
    try:
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
        first = fakes.adapters.built["A"]
        fakes.adapters.crashing.discard("A")

        clock.advance(spacing - 1)
        await supervisor.refresh()
        assert fakes.adapters.built["A"] is first, "restarted inside the spacing"
        assert first._closes == 0, "the crashed lane's adapter was released inside the spacing"
        assert supervisor.crashed_sources() == ["A"]
        assert supervisor.push_available(source.id) is False
        assert gauge_readings(meter_reader, "usher.source.push.connected") == [
            (0.0, {"source": "A"})
        ]

        clock.advance(1)
        await supervisor.refresh()
        restarted = fakes.adapters.built["A"]
        assert restarted is not first, "not restarted on the boundary"
        assert first._closes == 1
        assert supervisor.crashed_sources() == []
        assert supervisor.running_sources() == ["A"]
        assert gauge_readings(meter_reader, "usher.source.push.crashes") == [(1.0, {"source": "A"})]
        restarted.seed(_item("a-1"), datetime.now(UTC))
        restarted.push(SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("a-1",)))
        await _drain(lambda: _stored(fakes.media_items) == ["a-1"])
    finally:
        await supervisor.stop()


async def test_a_lane_that_crashes_on_every_start_stays_spaced_and_reads_zero(
    fakes: _Fakes, meter_reader: InMemoryMetricReader
) -> None:
    """A lane that crashes again on its new adapter is not rebuilt at every refresh.

    A refresh inside the spacing builds nothing and the one past it builds once. Both
    crashes are counted, and the source reads 0 throughout, so `Push down` fires for it as
    for an outage.
    """
    await _seed(fakes, _source("A"))
    fakes.adapters.crash("A")
    clock = _Clock()
    spacing = _settings().push_max_backoff_seconds
    supervisor = _supervisor(fakes, clock=clock)
    register_push_gauges(supervisor.push_snapshots)
    await supervisor.start()
    try:
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
        assert fakes.adapters.builds == ["A"]

        clock.advance(spacing - 1)
        await supervisor.refresh()
        assert fakes.adapters.builds == ["A"], "a refresh inside the spacing built an adapter"

        clock.advance(1)
        await supervisor.refresh()
        assert fakes.adapters.builds == ["A", "A"], "the refresh past the spacing builds once"
        await _drain(
            lambda: (
                gauge_readings(meter_reader, "usher.source.push.crashes")
                == [(2.0, {"source": "A"})]
            ),
            note=lambda: f"{gauge_readings(meter_reader, 'usher.source.push.crashes')}",
        )
        assert supervisor.crashed_sources() == ["A"]
        assert gauge_readings(meter_reader, "usher.source.push.connected") == [
            (0.0, {"source": "A"})
        ]
    finally:
        await supervisor.stop()


async def test_the_second_lane_keeps_ingesting_after_the_first_crashes_and_while_it_restarts(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B ingests after A crashes, and again while A's restart is parked in the old adapter's close.

    The overlap is observed rather than counted: the refresh restarting A has not returned
    when B's second item lands. A's new lane is already running then, because it is
    launched before the old adapter is closed.
    """
    await _seed(fakes, _source("A"))
    await _seed(fakes, _source("B"))
    fakes.adapters.crash("A")
    clock = _Clock()
    supervisor = _supervisor(fakes, clock=clock)
    await supervisor.start()
    try:
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
        survivor = fakes.adapters.built["B"]
        survivor.seed(_item("b-1"), datetime.now(UTC))
        survivor.push(SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("b-1",)))
        await _drain(lambda: _stored(fakes.media_items) == ["b-1"])

        first = fakes.adapters.built["A"]
        entered, release = asyncio.Event(), asyncio.Event()

        async def parked_close() -> None:
            entered.set()
            await release.wait()
            await FakeSourceAdapter.aclose(first)

        monkeypatch.setattr(first, "aclose", parked_close)
        fakes.adapters.crashing.discard("A")
        clock.advance(_settings().push_max_backoff_seconds)
        refreshing = asyncio.create_task(supervisor.refresh())
        try:
            await asyncio.wait_for(entered.wait(), 5.0)
            survivor.seed(_item("b-2"), datetime.now(UTC))
            survivor.push(SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("b-2",)))
            await _drain(lambda: _stored(fakes.media_items) == ["b-1", "b-2"])
            assert not refreshing.done(), "the refresh returned before B's item landed"
            assert supervisor.running_sources() == ["A", "B"], (
                "A's new lane is not running while its old adapter closes"
            )
        finally:
            release.set()
            await asyncio.wait_for(refreshing, 5.0)
        assert first._closes == 1
    finally:
        await supervisor.stop()


async def test_a_restart_whose_old_adapter_fails_to_close_leaves_the_new_lane_running(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart whose crashed adapter fails to close fails the refresh and nothing else.

    The new lane is launched before the old adapter closes, so it is running, the source is
    not named, and an event pushed at the new adapter lands. The close refuses only once: a
    regression that left the old adapter open would otherwise have `stop()` raise over the
    assertion that names it.
    """
    source = _source("A")
    await _seed(fakes, source)
    fakes.adapters.crash("A")
    clock = _Clock()
    supervisor = _supervisor(fakes, clock=clock)
    await supervisor.start()
    try:
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
        first = fakes.adapters.built["A"]
        refused: list[str] = []

        async def refusing_close() -> None:
            if not refused:
                refused.append(source.name)
                raise RuntimeError("the crashed adapter's socket would not close")
            await FakeSourceAdapter.aclose(first)

        monkeypatch.setattr(first, "aclose", refusing_close)
        fakes.adapters.crashing.discard("A")
        clock.advance(_settings().push_max_backoff_seconds)
        with pytest.raises(RuntimeError, match="would not close"):
            await supervisor.refresh()
        restarted = fakes.adapters.built["A"]
        assert restarted is not first, "the premise: the refresh opened a new adapter"
        assert supervisor.running_sources() == ["A"], (
            "the new lane is not running after the old adapter failed to close"
        )
        assert supervisor.crashed_sources() == []
        restarted.seed(_item("a-1"), datetime.now(UTC))
        restarted.push(SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("a-1",)))
        await _drain(lambda: _stored(fakes.media_items) == ["a-1"])
    finally:
        await supervisor.stop()


async def test_a_disabled_sources_crashed_lane_does_not_come_back(fakes: _Fakes) -> None:
    """Disabling a source drops its crashed lane at the next refresh, crash and adapter both.

    Nothing restarts it past the spacing. The control: enabled again, it gets a lane at the
    next refresh, as any source with none does.
    """
    source = _source("A")
    await _seed(fakes, source)
    fakes.adapters.crash("A")
    clock = _Clock()
    supervisor = _supervisor(fakes, clock=clock)
    await supervisor.start()
    try:
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
        first = fakes.adapters.built["A"]
        fakes.adapters.crashing.discard("A")
        await fakes.sources.update(source.evolve(enabled=False))

        await supervisor.refresh()
        assert first._closes == 1
        assert supervisor.crashed_sources() == []
        assert supervisor.push_snapshots() == {}

        clock.advance(_settings().push_max_backoff_seconds)
        await supervisor.refresh()
        assert fakes.adapters.builds == ["A"], "a disabled source's crashed lane came back"
        assert supervisor.running_sources() == []

        await fakes.sources.update(source.evolve(enabled=True))
        await supervisor.refresh()
        assert fakes.adapters.builds == ["A", "A"]
        assert supervisor.running_sources() == ["A"]
    finally:
        await supervisor.stop()


async def test_a_restart_with_no_stored_credentials_keeps_the_old_adapter_and_is_spaced_again(
    fakes: _Fakes, meter_reader: InMemoryMetricReader
) -> None:
    """A restart that finds no credential row keeps the crashed lane and waits another spacing.

    The source stays named and reads 0 on its old adapter, and one WARNING says why. A
    refresh one second inside the new spacing adds none; the one on its boundary, with the
    row back, restarts the lane.
    """
    source = _source("A")
    await _seed(fakes, source)
    fakes.adapters.crash("A")
    clock = _Clock()
    spacing = _settings().push_max_backoff_seconds
    supervisor = _supervisor(fakes, clock=clock)
    register_push_gauges(supervisor.push_snapshots)
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{level.name}|{message}")
    try:
        await supervisor.start()
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
        first = fakes.adapters.built["A"]
        fakes.adapters.crashing.discard("A")
        await fakes.credentials.delete(source.credentials_ref)

        clock.advance(spacing)
        await supervisor.refresh()
        assert fakes.adapters.built["A"] is first
        assert first._closes == 0
        assert supervisor.crashed_sources() == ["A"]
        assert gauge_readings(meter_reader, "usher.source.push.connected") == [
            (0.0, {"source": "A"})
        ]
        missing = [f"WARNING|A: {NO_CREDENTIALS}\n"]
        assert [line for line in lines if NO_CREDENTIALS in line] == missing

        clock.advance(spacing - 1)
        await supervisor.refresh()
        assert [line for line in lines if NO_CREDENTIALS in line] == missing, (
            "a refresh inside the new spacing tried the missing row again"
        )

        await fakes.credentials.put(source.credentials_ref, CREDENTIALS, owner_id=source.id)
        clock.advance(1)
        await supervisor.refresh()
        restarted = fakes.adapters.built["A"]
        assert restarted is not first
        assert first._closes == 1
        assert supervisor.crashed_sources() == []
        assert supervisor.running_sources() == ["A"]
    finally:
        logger.remove(sink)
        await supervisor.stop()


async def test_a_restart_whose_credential_read_raises_is_spaced_again(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A credential read that raises fails one refresh, and the next inside the spacing skips it.

    So the refreshes after it are not each lost to the same raise: a source added meanwhile
    gets its lane, and its own read is the premise that the refresh read credentials at all.
    A's row raises on its first read only, so a read inside the spacing is recorded, and the
    assertion that names it reports it rather than the raise.
    """
    crashed, added = _source("A"), _source("B")
    await _seed(fakes, crashed)
    fakes.adapters.crash("A")
    clock = _Clock()
    spacing = _settings().push_max_backoff_seconds
    supervisor = _supervisor(fakes, clock=clock)
    await supervisor.start()
    try:
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
        fakes.adapters.crashing.discard("A")
        asked: list[str] = []
        stored = fakes.credentials.get

        async def unreadable(ref: str) -> SourceCredentials | None:
            asked.append(ref)
            if ref == crashed.credentials_ref and asked.count(ref) == 1:
                raise RuntimeError("A's credential row cannot be decrypted")
            return await stored(ref)

        monkeypatch.setattr(fakes.credentials, "get", unreadable)
        clock.advance(spacing)
        with pytest.raises(RuntimeError, match="cannot be decrypted"):
            await supervisor.refresh()
        assert asked == [crashed.credentials_ref]

        await _seed(fakes, added)
        clock.advance(spacing - 1)
        await supervisor.refresh()
        assert added.credentials_ref in asked, (
            "the premise: the refresh inside the spacing read credentials at all"
        )
        assert asked == [crashed.credentials_ref, added.credentials_ref], (
            "a refresh inside the spacing read the crashed lane's row again"
        )
        assert supervisor.running_sources() == ["B"]
    finally:
        await supervisor.stop()


async def test_a_lane_whose_availability_write_fails_crashes_and_comes_back(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database write that fails escapes the lane as a crash, and the lane comes back.

    Seeded `supports_push=True`, since the writer no-ops on an equal value, so the ceiling's
    write reaches `update`. The restarted lane meets the same outage and makes the same
    write, which lands this time, and it is running and not named.
    """
    source = _source("A").evolve(supports_push=True)
    await _seed(fakes, source)
    fakes.adapters.down.add("A")

    async def unwritable(changed: Source) -> None:
        raise RuntimeError("the database refused the write")

    monkeypatch.setattr(fakes.sources, "update", unwritable)
    clock = _Clock()
    supervisor = _supervisor(fakes, clock=clock, push_max_consecutive_failures=1)
    await supervisor.start()
    try:
        await _drain(lambda: supervisor.crashed_sources() == ["A"])
        assert fakes.sources._sources[source.id].supports_push is True, (
            "the premise: the ceiling's write did not land"
        )
        monkeypatch.undo()

        clock.advance(_settings().push_max_backoff_seconds)
        await supervisor.refresh()
        await _drain(lambda: fakes.sources._sources[source.id].supports_push is False)
        assert supervisor.running_sources() == ["A"]
        assert supervisor.crashed_sources() == []
    finally:
        await asyncio.wait_for(supervisor.stop(), 5.0)


async def test_stopping_after_a_crash_closes_the_adapter_and_forgets_it(fakes: _Fakes) -> None:
    """`stop()` closes a crashed lane's adapter once, and names no crash afterwards."""
    await _seed(fakes, _source("A"))
    fakes.adapters.crash("A")
    supervisor = _supervisor(fakes, clock=_Clock())
    await supervisor.start()
    await _drain(lambda: supervisor.crashed_sources() == ["A"])
    first = fakes.adapters.built["A"]
    assert first._closes == 0, "the premise: the crashed lane still holds its adapter"

    await supervisor.stop()

    assert first._closes == 1
    assert supervisor.crashed_sources() == []


async def test_a_lane_cancelled_before_its_first_step_leaves_no_coroutine_unawaited(
    fakes: _Fakes,
) -> None:
    """A lane cancelled before its first step leaves no coroutine unawaited.

    A `stop()` straight after the refresh that launched it is one: the refresh returns
    before the loop has run the lane. A coroutine built for the lane outside its task is
    dropped unawaited then, and CPython warns about it at garbage collection.
    """
    await _seed(fakes, _source("A"))
    supervisor = _supervisor(fakes)
    launched: list[str] = []
    # Collected before the block as well, so what it records is only what this case leaves.
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            await supervisor.refresh()
            launched = supervisor.running_sources()
        finally:
            await supervisor.stop()
        # A turn of the loop inside the block: the handle that resumed this task still
        # holds `stop()`'s gather, and through it the cancelled lane, so whatever the lane
        # left is freed, and warned about, only once this task suspends.
        await asyncio.sleep(0)
        gc.collect()
    assert launched == ["A"], "the premise: the refresh launched a lane"
    assert fakes.adapters.built["A"]._push_opened_at is None, (
        "the premise: the lane was stopped before its first step"
    )
    unawaited = [
        str(warning.message)
        for warning in caught
        if issubclass(warning.category, RuntimeWarning)
        and "was never awaited" in str(warning.message)
    ]
    assert unawaited == []


async def test_a_source_with_no_push_channel_releases_its_adapter_and_is_not_restarted(
    fakes: _Fakes,
) -> None:
    """A lane that ended because its source has no push channel did not crash.

    Its adapter is released at the next refresh, at most once, and nothing restarts it
    past any spacing. The lane beside it is the control: the same calls leave it alone.
    """
    ended, live = _source("A"), _source("B")
    await _seed(fakes, ended)
    await _seed(fakes, live)

    def no_channel_on_a(adapter: FakeSourceAdapter) -> None:
        if adapter.source_id == ended.id:
            adapter.disable_push()

    fakes.adapters.prepare = no_channel_on_a
    clock = _Clock()
    supervisor = _supervisor(fakes, clock=clock)
    await supervisor.start()
    try:
        await _drain(
            lambda: supervisor.running_sources() == ["B"],
            note=lambda: f"running={supervisor.running_sources()}",
        )
        released, kept = fakes.adapters.built["A"], fakes.adapters.built["B"]
        assert released._closes == 0, "the premise: nothing has released it yet"
        assert set(supervisor.push_snapshots()) == {"A", "B"}

        await supervisor.refresh()
        assert released._closes == 1
        clock.advance(_settings().push_max_backoff_seconds)
        await supervisor.refresh()
        assert released._closes == 1, "released again on a later refresh"

        assert fakes.adapters.builds == ["A", "B"], "a lane with no push channel was restarted"
        assert set(supervisor.push_snapshots()) == {"B"}
        assert supervisor.push_available(ended.id) is None, "not probed, not broken"
        assert supervisor.crashed_sources() == []
        assert supervisor.running_sources() == ["B"]
        assert fakes.adapters.built["B"] is kept
        assert kept._closes == 0
    finally:
        await supervisor.stop()


async def test_a_lane_past_the_ceiling_keeps_its_adapter_and_reads_zero(
    fakes: _Fakes, meter_reader: InMemoryMetricReader
) -> None:
    """Past the ceiling the lane goes on trying, so the series reads 0 rather than vanishing.

    Seeded `supports_push=True`: the writer no-ops on an equal value, so the false the case
    waits for is this lane's own write. The drain stands on that write and the refresh runs
    while the lane sits in its backoff, which is where it spends an outage.
    """
    source = _source("A").evolve(supports_push=True)
    await _seed(fakes, source)
    fakes.adapters.down.add("A")
    supervisor = _supervisor(fakes, push_max_consecutive_failures=1)
    register_push_gauges(supervisor.push_snapshots)
    await supervisor.start()
    try:
        await _drain(lambda: fakes.sources._sources[source.id].supports_push is False)

        await supervisor.refresh()

        assert supervisor.running_sources() == ["A"]
        assert supervisor.crashed_sources() == []
        assert fakes.adapters.built["A"]._closes == 0
        assert supervisor.push_available(source.id) is False
        assert gauge_readings(meter_reader, "usher.source.push.connected") == [
            (0.0, {"source": "A"})
        ]
    finally:
        await asyncio.wait_for(supervisor.stop(), 5.0)


async def test_a_rejected_login_parks_its_lane_reads_zero_and_stops_at_once(
    fakes: _Fakes, meter_reader: InMemoryMetricReader
) -> None:
    """A rejected login parks the lane for a day: still running, reading 0, and cancellable.

    Seeded `supports_push=True`, so the false the drain waits for is this lane's write. At
    the default ceiling an ordinary failure writes nothing inside the drain's bound, so the
    write is the rejection's. The real sleep then holds the lane until `stop()` cancels it.
    """
    source = _source("A").evolve(supports_push=True)
    await _seed(fakes, source)
    fakes.adapters.rejecting.add("A")
    supervisor = _supervisor(fakes)
    register_push_gauges(supervisor.push_snapshots)
    await supervisor.start()
    try:
        await _drain(lambda: fakes.sources._sources[source.id].supports_push is False)

        assert supervisor.running_sources() == ["A"]
        assert supervisor.crashed_sources() == []
        assert gauge_readings(meter_reader, "usher.source.push.connected") == [
            (0.0, {"source": "A"})
        ]
        stored = await fakes.sources.get(source.id)
        assert stored is not None
        assert stored.supports_push is False
    finally:
        await asyncio.wait_for(supervisor.stop(), 5.0)


async def test_push_snapshots_report_the_adapters_own_ledger(fakes: _Fakes) -> None:
    """`usher.source.push.reconnects` is fed straight from the adapter's ledger.

    A hard-coded `0` would plot a flat line for every source forever. Written against
    a ledger holding a *non-zero* count, because zero is the true value on a first
    connect and a case that only ever saw one could not tell the reader from the
    constant.
    """
    await _seed(fakes, _source("A"))
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    try:
        adapter = fakes.adapters.built["A"]
        adapter._push_reconnects = 3
        snapshots = supervisor.push_snapshots()
        assert set(snapshots) == {"A"}
        assert snapshots["A"].reconnects == 3
        assert snapshots["A"].delivering is adapter.supports_push
    finally:
        await supervisor.stop()


# -- the reconnect gap-closer ------------------------------------------- The gap-closer
# runs `reconcile(source, DELTA, adapter)` on every reconnect, and a DELTA with no
# cursor is `list_items(since=None)` -- the whole library.

# Before any run these cases create, so a stocked item is inside the window a
# completed run's cursor opens.
_SYNCED_AT = datetime(2026, 1, 1, tzinfo=UTC)
_CHANGED_AT = datetime(2026, 1, 2, tzinfo=UTC)
# Every gap-close line carries this, so a case can count *the* lines rather
# than every warning the lane happens to emit.
_GAP_MARKER = "push gap"
#: The line a pass's gap close logs under `USHER_PUSH_GAP_CLOSE=never`, given the source's name.
_PASS_NEVER_LINE = (
    "not closing {}'s gap before its presence pass: USHER_PUSH_GAP_CLOSE=never, so what "
    "changed since the last delta waits for a delta or a full walk"
)


async def _completed_walk(fakes: _Fakes, source: Source) -> None:
    """What `usher sync` leaves behind: one completed item-lane run.

    Its `started_at` is the floor every later delta resumes from.
    """
    await fakes.runs.add(
        SyncRun(
            source_id=source.id,
            kind=SyncRunKind.FULL,
            status=SyncRunStatus.COMPLETED,
            started_at=_SYNCED_AT,
            finished_at=_SYNCED_AT,
        )
    )


async def _walked(fakes: _Fakes, source: Source) -> list[SyncRunKind]:
    return [run.kind for run in await fakes.runs.list_for_source(source.id)]


async def test_a_gap_close_with_no_cursor_does_not_walk_the_whole_library(
    fakes: _Fakes,
) -> None:
    """The shipped default, and the defect it closes.

    `reconcile(source, DELTA, adapter)` reads its `since` from the newest
    *completed* item-lane run; with none, `since` is `None` and the "delta" is
    `list_items(since=None)` -- 1,126,789 items on the household this project
    measures. That is not a gap: a gap is the window a socket was down, and
    with no completed walk the window is the entire library, which is
    `usher sync`'s job rather than a reconnect handler's.

    Asserted on both the walk and the log, and drained on *either* arriving,
    so the case fails on what happened rather than on a timeout.
    """
    source = _source("A")
    await _seed(fakes, source)
    fakes.adapters.stock(_item("emby-1"), _CHANGED_AT)
    sink = io.StringIO()
    supervisor = _supervisor(fakes, worker_enabled=False)
    logger.remove()
    try:
        logger.add(sink, level="WARNING")
        await supervisor.start()
        await _drain(lambda: bool(sink.getvalue()) or bool(_stored(fakes.media_items)))
    finally:
        logger.remove()
        await supervisor.stop()
    assert _stored(fakes.media_items) == [], "the lane walked a library nobody asked it to walk"
    assert await _walked(fakes, source) == [], "the lane opened a sync run for the refused walk"
    logged = sink.getvalue()
    assert _GAP_MARKER in logged, logged
    assert "A" in logged, "the refusal does not name the source it refused"
    assert "usher sync" in logged, "the refusal does not say what to run instead"


async def test_a_gap_close_walks_the_delta_once_a_walk_has_completed(fakes: _Fakes) -> None:
    """And the bound is not "never walk".

    A source with a completed run has a real `since`, so the reconnect delta
    is the bounded thing PRD 03 designed -- Emby does not re-deliver what a
    disconnected client missed, so this is the only cover there is. A fix that
    turned the gap-closer off would break that; this is the case that fails if
    it does.
    """
    source = _source("A")
    await _seed(fakes, source)
    await _completed_walk(fakes, source)
    fakes.adapters.stock(_item("emby-1"), _CHANGED_AT)
    supervisor = _supervisor(fakes, worker_enabled=False)
    await supervisor.start()
    try:
        await _drain(lambda: _stored(fakes.media_items) == ["emby-1"])
    finally:
        await supervisor.stop()
    assert SyncRunKind.DELTA in await _walked(fakes, source)


async def test_push_gap_close_always_walks_uncursored_and_says_so_first(fakes: _Fakes) -> None:
    """The escape hatch for an operator who wants the old behaviour back -- and it is not silent.

    The line goes out *before* the walk starts, at WARNING, naming the source and naming
    the size, because an operator who finds out from their media server's access log has
    found out too late.
    """
    source = _source("A")
    await _seed(fakes, source)
    fakes.adapters.stock(_item("emby-1"), _CHANGED_AT)
    sink = io.StringIO()
    supervisor = _supervisor(fakes, worker_enabled=False, push_gap_close="always")
    logger.remove()
    try:
        logger.add(sink, level="WARNING")
        await supervisor.start()
        await _drain(lambda: _stored(fakes.media_items) == ["emby-1"])
    finally:
        logger.remove()
        await supervisor.stop()
    logged = sink.getvalue()
    assert _GAP_MARKER in logged, logged
    assert "A" in logged, "the warning does not name the source it is about to walk"
    assert "entire library" in logged, "the warning does not say how big the walk is"


async def test_the_gap_closer_walks_one_stream_even_unbounded_and_uncursored(
    fakes: _Fakes,
) -> None:
    """The gap-closer never walks a plan, whatever it is configured to do.

    A planned walk is stored `planned` and stores its units before it reads a page, so
    the gap-closer's delta having neither is the whole claim.
    """
    source = _source("A")
    await _seed(fakes, source)
    fakes.adapters.stock(_item("emby-1"), _CHANGED_AT)
    supervisor = _supervisor(
        fakes, worker_enabled=False, push_gap_close="always", push_gap_max_items=0
    )
    await supervisor.start()
    try:
        await _drain(lambda: _stored(fakes.media_items) == ["emby-1"])
    finally:
        await supervisor.stop()
    assert fakes.gap_ceilings == [0], "the premise: the lane walked with no ceiling"
    [delta] = [
        run for run in await fakes.runs.list_for_source(source.id) if run.kind is SyncRunKind.DELTA
    ]
    assert delta.planned is False
    assert await fakes.runs.units_for(delta.id) == []


async def test_push_gap_close_never_closes_no_gap_at_all(fakes: _Fakes) -> None:
    """The other end of the switch: a deployment whose walks are a cron and nothing else.

    Costly and stated rather than hidden -- with no gap-closer, a change made while
    the socket was down is not seen until the next walk -- so the line is emitted
    every time the lane declines, at INFO rather than WARNING, because it is an answer
    the operator configured.
    """
    source = _source("A")
    await _seed(fakes, source)
    await _completed_walk(fakes, source)
    fakes.adapters.stock(_item("emby-1"), _CHANGED_AT)
    sink = io.StringIO()
    supervisor = _supervisor(fakes, worker_enabled=False, push_gap_close="never")
    logger.remove()
    try:
        logger.add(sink, level="INFO")
        await _drain_lane(supervisor, sink, fakes)
    finally:
        logger.remove()
        await supervisor.stop()
    assert _stored(fakes.media_items) == [], "`never` still walked"
    assert await _walked(fakes, source) == [SyncRunKind.FULL], "`never` still opened a run"
    assert _GAP_MARKER in sink.getvalue(), sink.getvalue()
    assert _PASS_NEVER_LINE.format("A") not in sink.getvalue(), sink.getvalue()


async def _drain_lane(supervisor: LaneSupervisor, sink: io.StringIO, fakes: _Fakes) -> None:
    await supervisor.start()
    await _drain(lambda: _GAP_MARKER in sink.getvalue() or bool(_stored(fakes.media_items)))


async def test_the_gap_close_is_logged_per_close_and_not_per_supervisor_poll(
    fakes: _Fakes,
) -> None:
    """A per-lane fact logged in a per-poll function is the ~17,280 warnings a day.

    `config-cli-and-deployment.md` records against `build_worker`.

    The refresher re-reads the source list every `push_source_refresh_seconds`
    and the lanes it finds are already running, so a line written there would
    repeat forever while the gap is closed exactly once. Asserting after one
    poll cannot tell "once" from "per poll", so this drains until the
    refresher has demonstrably polled several times -- every one of those
    opens a unit of work -- and asserts the *count*.
    """
    source = _source("A")
    await _seed(fakes, source)
    sink = io.StringIO()
    supervisor = _supervisor(fakes, worker_enabled=False, push_source_refresh_seconds=0.001)
    logger.remove()
    try:
        logger.add(sink, level="WARNING")
        await supervisor.start()
        await _drain(lambda: len(fakes.units_of_work) >= 12)
    finally:
        logger.remove()
        await supervisor.stop()
    logged = sink.getvalue()
    polls = len(fakes.units_of_work)
    assert logged.count(_GAP_MARKER) == 1, f"logged once per poll over {polls} of them: {logged}"


# -- the worker lane ----------------------------------------------------


async def test_the_worker_lane_runs_when_enabled(fakes: _Fakes) -> None:
    """The read-through loop only closes inside the process the SSE client is on.

    The event bus is in-memory, so this is what makes `title.updated` reach anybody.
    """
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    assert supervisor.worker_running() is True
    await supervisor.stop()
    assert supervisor.worker_running() is False


async def test_the_worker_lane_recovers_on_a_lease_and_not_on_every_pass(
    fakes: _Fakes,
) -> None:
    """PRD 08's recovery, in both of its halves."""
    supervisor = _supervisor(fakes, worker_idle_seconds=0.001)
    await supervisor.start()
    await _drain(lambda: fakes.queue.claims >= 3, bound=2.0)
    await supervisor.stop()
    assert fakes.queue.requeues == 1, (
        f"the worker lane requeued {fakes.queue.requeues} times over {fakes.queue.claims} passes"
    )
    assert fakes.queue.requeue_ages == [pytest.approx(DEFAULT_LEASE_SECONDS)], (
        "the lane recovered at an age that would take a live worker's claims: "
        f"{fakes.queue.requeue_ages}"
    )


async def test_a_cancel_in_the_idle_sleep_still_closes_the_worker_lanes_registry(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry holds one connection pool per adapter it built.

    `stop()` lands its cancel in the idle sleep nearly every time: a pass over an
    empty queue is milliseconds and the sleep after it is the shipped five seconds.
    The close therefore has to be a `finally` around the whole loop rather than an arm
    around the pass -- with the sleep outside that `try`, an ordinary shutdown is the
    one path that leaks every adapter.
    """
    closed: list[str] = []

    class _Registry(SourceRegistry):
        async def aclose(self) -> None:
            closed.append("aclose")
            await super().aclose()

    monkeypatch.setattr("usher.api.lanes.SourceRegistry", _Registry)
    # The shipped idle floor, deliberately not dialled down: a fast sleep is
    # what would let the cancel land in the pass instead.
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _drain(lambda: fakes.queue.claims >= 1, bound=2.0)
    assert fakes.queue.claims >= 1, "the premise: the lane ran a pass and is now sleeping"

    await supervisor.stop()

    assert closed == ["aclose"], (
        "the worker lane was cancelled in its idle sleep and never closed its registry, "
        "so every adapter it had built kept its connection pool for the life of the process"
    )


async def test_a_crashed_worker_pass_is_recorded_with_its_frames_and_the_lane_lives(
    fakes: _Fakes,
) -> None:
    """A crashed pass is recorded with its frames, and the lane survives it.

    Answering a crashed pass with `str(exc)` loses the stack, and the lane does not
    die either, so there is not even a dead process to notice -- a bug in this
    project's own code then produces a failure rate and no evidence. The type name
    is the discriminator, not the message: `str(exc)` carries no class name at all,
    so a case asserting on the message passes equally well against a bare
    `logger.warning`. The survival assertion is the positive control: an arm that
    re-raised would also stop discarding frames, and would take the lane with it.
    """
    fakes.queue.failure = ZeroDivisionError("a bug inside a pass")
    supervisor = _supervisor(fakes, worker_idle_seconds=0.001, push_enabled=False)
    lines: list[str] = []
    sink = logger.add(lines.append, level="TRACE", serialize=True)
    try:
        await supervisor.start()
        # One pass, which is reachable however the arm behaves -- so the
        # survival assertion below is what reports rather than `_drain`'s own
        # timeout, which says only that something did not happen.
        await _drain(lambda: fakes.queue.claims >= 1, bound=2.0)
        await _settle()
        assert supervisor.worker_running() is True, "one crashed pass ended the lane"
        await _drain(lambda: fakes.queue.claims >= 2, bound=2.0)
    finally:
        logger.remove(sink)
        await supervisor.stop()

    failures = [line for line in lines if "the worker lane's pass failed" in line]
    assert failures, f"a crashed pass was not recorded at all: {lines}"
    assert "ZeroDivisionError" in failures[0], (
        "the pass was logged as a message, so the record names neither the failure's "
        f"type nor a single frame: {failures[0]}"
    )
    assert "Traceback (most recent call last)" in failures[0], (
        f"no frames: this is the state that left issue #8 unanswerable: {failures[0]}"
    )


class _JustBooted:
    """`time`, with `monotonic()` frozen at a small uptime.

    Substituted for the **module's** `time`, never the global one:
    `asyncio`'s own timers resolve `time.monotonic` through `loop.time()` at
    call time, so patching `time.monotonic` globally freezes every sleep in
    the event loop and the case hangs instead of failing. The module is
    `services/jobs.py`, which is where the throttle both worker roots share
    reads the clock; `perf_counter` is carried because a job's duration
    histogram reads the same module attribute.
    """

    def __init__(self, uptime: float) -> None:
        self._uptime = uptime

    def monotonic(self) -> float:
        return self._uptime

    def perf_counter(self) -> float:
        return self._uptime


async def test_the_worker_lane_recovers_on_its_first_pass_on_a_host_that_just_booted(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The throttle's origin is the identity element of its own comparison.

    On a host that just booted that made the recovery field above report `null`.
    """
    monkeypatch.setattr("usher.services.jobs.time", _JustBooted(10.0))
    supervisor = _supervisor(fakes, worker_idle_seconds=0.001)
    assert _settings().job_lease_seconds / 2 > 10.0, (
        "the premise: the shimmed uptime is inside the window the throttle would skip"
    )

    await supervisor.start()
    try:
        await _drain(lambda: fakes.queue.claims >= 2, bound=2.0)
    finally:
        await supervisor.stop()

    assert fakes.queue.requeues == 1, (
        "a worker started within half a lease of boot never recovered, so its report "
        "of what it took back is `null` -- indistinguishable from a process running no worker"
    )
    # And still exactly once and still at the lease, so the fix did not buy the
    # first pass by removing the throttle.
    assert fakes.queue.requeue_ages == [pytest.approx(DEFAULT_LEASE_SECONDS)]
    assert supervisor.recovered_claims() == 0, "it asked; `null` would mean it never did"


async def test_a_missing_tmdb_key_is_not_re_reported_on_every_pass(fakes: _Fakes) -> None:
    """PRD 08's "TMDb key missing" degradation is worth surfacing once.

    Logged by `build_worker` it would come out once per pass -- so the default
    no-key deployment would produce a `WARNING` every `IDLE_SLEEP_SECONDS`, forever.
    A warning at that rate trains an operator to ignore warnings, which is the
    failure a log level exists to prevent. The line belongs in
    `composition.metadata_provider`, where the decision is made and which every
    composition root calls exactly once per process.

    Asserting after one pass could not tell "once" from "per pass", so this
    drains three the way the requeue case above does -- and it counts *any*
    warning rather than only the TMDb one, because a per-pass line about
    anything else would be the same defect wearing a different sentence.
    """
    sink = io.StringIO()
    supervisor = _supervisor(fakes, worker_idle_seconds=0.001)
    logger.remove()
    try:
        logger.add(sink, level="WARNING")
        await supervisor.start()
        await _drain(lambda: fakes.queue.claims >= 3, bound=2.0)
        await supervisor.stop()
    finally:
        logger.remove()
    logged = sink.getvalue()
    assert "TMDb" not in logged, (
        f"the worker lane re-reported the missing key over {fakes.queue.claims} passes: {logged}"
    )
    assert logged == "", f"the worker lane logged once per pass: {logged}"


async def test_the_lanes_are_settings_gated(fakes: _Fakes) -> None:
    """PRD 01: the lanes run behind `USHER_PUSH_ENABLED` and `USHER_WORKER_ENABLED`.

    Turning a lane off in the server is how it moves to a second container, so these
    two settings are the whole of the split.
    """
    await _seed(fakes, _source("A"))
    supervisor = _supervisor(fakes, push_enabled=False, worker_enabled=False)
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.running_sources() == []
        assert supervisor.worker_running() is False
        assert fakes.adapters.built == {}
    finally:
        await supervisor.stop()


# -- start() opens nothing ----------------------------------------------


async def test_start_creates_tasks_and_never_awaits_a_unit_of_work(fakes: _Fakes) -> None:
    """`create_app`'s lifespan builds an engine and opens no connection.

    That is load-bearing: `/health` answers 200 with Postgres down while
    `/health/ready` reports 503, and a `start()` that read the source list inline
    would turn a database outage into a failure to boot.

    Driven one step by hand rather than timed: `coro.send(None)` raises
    `StopIteration` for a coroutine that never awaited and hands back a
    future for one that parked. No scheduler, no clock, no timeout, and it
    cannot be satisfied by a slow-but-eventually-fine implementation --
    the same technique as the bus's own never-blocks claim. The plan's
    own draft of `start()` did `await self.refresh()`, which fails this
    on its first line.
    """
    await _seed(fakes, _source("A"))
    supervisor = _supervisor(fakes)
    coro = supervisor.start()
    try:
        with pytest.raises(StopIteration):
            coro.send(None)
        # And the lanes really were created, so this is not passing because
        # `start()` did nothing at all.
        assert supervisor.worker_running() is True
        await _settle()
        assert supervisor.running_sources() == ["A"]
    finally:
        await supervisor.stop()


# -- helpers ------------------------------------------------------------


def _stored(media_items: MediaItemRepository) -> list[str]:
    assert isinstance(media_items, FakeMediaItemRepository)
    return sorted(item.external_id for item in media_items._items.values())


async def _drain(
    until: Callable[[], bool], *, bound: float = 5.0, note: Callable[[], str] | None = None
) -> None:
    """Turn the loop until `until()` holds, bounded rather than open-ended.

    A supervisor that never runs the lane then fails the case instead of hanging the
    suite.

    `asyncio.wait_for` cannot bound a coroutine that never yields, which is
    why this is a deadline over `sleep(0)` rather than a timeout around one
    await -- the same reason `tests/integration/test_job_queue.py` bounds
    its claims explicitly.

    `note` is what the deadline says instead of nothing, and it exists because a
    timeout is the failure mode a mutation here most often produces: a downgraded
    refusal empties the list, so the *drain* expires and the count assertion the case
    was written for is never reached -- and "the lane never got there" tells a reader
    nothing about a log level. A `note` renders the same quantities the assertion
    downstream would have shown.
    """
    deadline = time.perf_counter() + bound
    while time.perf_counter() < deadline:
        if until():
            return
        await asyncio.sleep(0.005)
    detail = "" if note is None else f": {note()}"
    raise AssertionError(f"the lane never got there{detail}")


async def test_the_worker_lane_holds_one_embedder_across_every_pass(fakes: _Fakes) -> None:
    """The failure `composition.embedder` exists to prevent, at the lane layer.

    `_run_worker` rebuilds the pipeline, the registry and the worker every turn of a
    loop whose floor is `IDLE_SLEEP_SECONDS`. A model is the one collaborator that
    must *not* be rebuilt there: loading it takes seconds where a warm one takes
    milliseconds, so a per-pass build would spend more time loading than running
    jobs, forever, with nothing in the logs saying so. Three passes, not one, because
    a single pass cannot tell "once" from "per pass". Counted through an embedder
    that records its own construction, so the case fails against any spelling that
    calls the factory in the loop rather than holding what the composition root
    handed it.
    """
    builds: list[int] = []

    class _Loading(FakeEmbedder):
        def __init__(self) -> None:
            super().__init__()
            builds.append(1)

    supervisor = _supervisor(fakes, worker_idle_seconds=0.001, embedder=_Loading())
    await supervisor.start()
    await _drain(lambda: fakes.queue.claims >= 3, bound=2.0)
    await supervisor.stop()

    assert builds == [1], f"the lane built {len(builds)} embedders over {fakes.queue.claims} passes"


async def test_a_worker_lane_without_an_embedder_never_claims_index_work(
    fakes: _Fakes,
) -> None:
    """The guard, observed through the queue rather than through the wiring.

    `run_once` claims `list(self._handlers)`, so a lane with no model must
    not ask for `index` jobs at all -- claiming one it cannot run either
    crashes on the lookup or parks work whose only problem is that it was
    offered to the wrong process, and a job parked that way needs a human to
    release it. A deployment without the extra leaves that work for one that
    has it, and still has full-text and trigram over all 1.27M titles.
    """
    supervisor = _supervisor(fakes, worker_idle_seconds=0.001)
    await supervisor.start()
    await _drain(lambda: fakes.queue.claims >= 1, bound=2.0)
    await supervisor.stop()

    assert fakes.queue.claimed_kinds
    for kinds in fakes.queue.claimed_kinds:
        assert JobKind.INDEX not in kinds


async def test_a_worker_lane_without_an_llm_client_never_claims_curate_work(
    fakes: _Fakes,
) -> None:
    """The same guard as the embedder's, observed through what the lane asked for.

    `usher.composition.llm_client` answers `(None, no-op)` for
    `USHER_LLM_ENABLED=false`, which is the shipped default, so this is what
    nearly every deployment runs. A lane that claimed `curate` anyway would
    reach a handler it does not have -- and the composition root cannot even
    build the service, because `CurationService`'s client is `LLMClient` and
    not `LLMClient | None`.

    Enqueued rather than asserted against an empty queue: `claimed_kinds`
    records what was asked for whether or not anything was there, but a job
    surviving the pass is the operator-visible half -- curate work waits for a
    process that can run it instead of parking (parking is for work a human
    has to look at).
    """
    await fakes.queue.enqueue(
        [JobRequest(kind=JobKind.CURATE, key=str(USER_ID), priority=JobPriority.BACKFILL)]
    )

    supervisor = _supervisor(fakes, worker_idle_seconds=0.001)
    await supervisor.start()
    await _drain(lambda: fakes.queue.claims >= 1, bound=2.0)
    await supervisor.stop()

    assert fakes.queue.claimed_kinds
    for kinds in fakes.queue.claimed_kinds:
        assert JobKind.CURATE not in kinds
    assert [job.status for job in fakes.queue.jobs_of(JobKind.CURATE)] == [JobStatus.PENDING]


async def test_a_worker_lane_with_an_llm_client_claims_curate_work(fakes: _Fakes) -> None:
    """The control that makes the case above evidence rather than a tautology.

    It is also the only thing that proves the client the composition root built ever
    reaches `build_worker`. `LaneSupervisor` carries the client for the reason it carries the
    embedder: both are per-*process* resources, and `_run_worker` rebuilds
    everything else once per pass. A supervisor that accepted one and dropped
    it on the floor passes every other case in this file -- and turns
    `USHER_LLM_ENABLED=true` into a queue that grows forever.

    `INDEX` is asserted absent alongside it so the two cannot drift into "one
    optional collaborator turns both lanes on".
    """
    supervisor = _supervisor(fakes, worker_idle_seconds=0.001, client=FakeLLMClient())
    await supervisor.start()
    await _drain(lambda: fakes.queue.claims >= 1, bound=2.0)
    await supervisor.stop()

    assert fakes.queue.claimed_kinds
    for kinds in fakes.queue.claimed_kinds:
        assert JobKind.CURATE in kinds
        assert JobKind.INDEX not in kinds


# -- the rows.refresh lane ---------------------------------------------- PRD 06's
# "served stale while refreshing".


class _GatedRow(FakeRow):
    """A row whose build parks until a case opens the gate.

    It records the wall-clock window it spent inside `build`. Real time in a real
    `await`, for the reason `_SlowAdapter` above states: a
    fake that never truly suspends makes every concurrency window disjoint,
    and "these did not overlap" is then satisfied by the concurrency the case
    is trying to forbid.
    """

    def __init__(self, slug: str, *, cards: Sequence[RowCard] = ()) -> None:
        super().__init__(slug, cards=cards)
        self.gate = asyncio.Event()
        # Set on the way *in*, so a case can wait for the refresh to really be
        # in flight rather than sleeping and hoping. Waiting on the window --
        # which is recorded in the `finally` -- would mean waiting for the
        # thing the case exists to overlap with to be over.
        self.entered = asyncio.Event()
        self.windows: list[tuple[float, float]] = []
        self.failure: Exception | None = None

    async def build(self, ctx: RowContext) -> BuiltRow:
        started = time.perf_counter()
        self.entered.set()
        try:
            await self.gate.wait()
            if self.failure is not None:
                raise self.failure
            return await super().build(ctx)
        finally:
            self.windows.append((started, time.perf_counter()))


def _row_card(name: str) -> RowCard:
    return RowCard(
        title_id=new_id(),
        kind=TitleKind.MOVIE,
        name=name,
        enrichment_state=EnrichmentState.SKELETON,
    )


def _gated_provider(slug: str = "recently-added") -> tuple[FakeRowProvider, _GatedRow]:
    row = _GatedRow(slug, cards=(_row_card(slug),))
    return FakeRowProvider(proposals=(ScoredRow(row=row, score=0.9),), slug_prefix=slug), row


def _overlap(left: tuple[float, float], right: tuple[float, float]) -> float:
    """Seconds the two windows share.

    Zero when they merely touch.
    """
    return max(0.0, min(left[1], right[1]) - max(left[0], right[0]))


def _without_suspending(coro: Coroutine[object, object, object]) -> object:
    """Drive `coro` one step and require it to have finished.

    `tests/unit/test_services_home_stale.py`'s helper, copied for the reason
    the `_Clock` fixtures in this suite are copied. Here it does a second job:
    the read below happens while the lane is parked inside `build`, so an
    implementation that made that read a *rebuild* -- `read_screen` popping the
    entry it just served, say -- would park on the same gate and **hang the
    whole file** rather than fail it. Driven by hand it fails in microseconds,
    on its own message.
    """
    try:
        coro.send(None)
    except StopIteration as finished:
        return finished.value
    coro.close()
    raise AssertionError(
        "compose suspended: a read that should have been served from the cache "
        "rebuilt instead, and would have parked on the refresh's own gate"
    )


_HOUSEHOLD = User(id=USER_ID, name="default", is_default=True)


def _stale(cache: RowCache, screen: tuple[BuiltRow, ...]) -> None:
    """Plant a screen that is already expired and still inside its grace.

    A negative TTL rather than a stepped clock, because this file's caches run
    on the wall clock the server runs on -- the same shape
    `tests/integration/test_rows_refresh.py` plants with, and the arithmetic
    behind it is pinned in `tests/unit/test_services_home_stale.py`.
    """
    cache.put_screen(_HOUSEHOLD.id, screen, ttl=-timedelta(seconds=1))


def _context(user: User) -> RowContext:
    """A row context for that household.

    The stale-serve path reads none of its repositories -- `HomeService`
    answers out of the cache before the first `propose` -- so the only field
    that matters here is `user`, which is the cache key and the value the
    queue hands to the lane.
    """
    return dataclasses.replace(Library().context(), user=user)


async def test_a_stale_key_is_refreshed_on_the_lanes_own_unit_of_work(
    fakes: _Fakes,
) -> None:
    """The lane rebuilds the screen in a unit of work of its own.

    A refresh sharing the request's session passes almost every test that does
    not look for it, because the request's session usually still works for a
    moment after the handler returns. Here the assertion is that the lane
    opened one at all; `tests/integration/test_rows_refresh.py` is where it is
    made against real sessions, in both directions.
    """
    cache = RowCache(clock=lambda: datetime.now(UTC))
    queue = RefreshQueue()
    provider, row = _gated_provider()
    row.gate.set()
    _stale(cache, ())
    supervisor = _supervisor(
        fakes,
        rows=cache,
        refreshes=queue,
        providers=[provider],
        # Off so `units_of_work` counts refreshes and nothing else -- the
        # worker lane opens one per pass and the refresher one per interval.
        push_enabled=False,
        worker_enabled=False,
    )
    await supervisor.start()
    try:
        await _settle()
        assert fakes.units_of_work == [], "an idle refresh lane opens no session at all"
        queue.schedule(_HOUSEHOLD)
        await _drain(lambda: queue.pending == frozenset())
    finally:
        await supervisor.stop()

    assert len(fakes.units_of_work) == 1, "the refresh opened its own unit of work"
    read = cache.read_screen(_HOUSEHOLD.id)
    assert read.freshness is Freshness.FRESH
    assert read.screen is not None
    assert [one.slug for one in read.screen] == ["recently-added"]


async def test_a_refresh_composes_the_registry_minus_what_an_operator_disabled(
    fakes: _Fakes,
) -> None:
    """The hole a route-only toggle leaves, and it is the one that reopens itself.

    `PUT /admin/rows/providers/{slug}` clears `RowCache`, so the next request composes
    without the disabled provider and caches that. Thirty seconds later the screen is
    stale, a read serves it and schedules a refresh -- and a lane composing the
    unfiltered `pipeline.row_providers` writes the disabled shelf straight back into
    the same cache. Two providers, because one cannot distinguish a filter from a lane
    that composed nothing: `recently-added` has to be on the refreshed screen, or "the
    disabled slug is absent" is satisfied by a lane that failed, by a queue nothing
    drained, and by a cache entry nobody replaced.
    """
    cache = RowCache(clock=lambda: datetime.now(UTC))
    queue = RefreshQueue()
    stored = FakeRowProviderSettingsRepository()
    await stored.set_enabled("seasonal", enabled=False)
    off, off_row = _gated_provider(slug="seasonal")
    kept, kept_row = _gated_provider(slug="recently-added")
    off_row.gate.set()
    kept_row.gate.set()
    _stale(cache, ())
    supervisor = _supervisor(
        fakes,
        rows=cache,
        refreshes=queue,
        providers=[off, kept],
        provider_settings=stored,
        push_enabled=False,
        worker_enabled=False,
    )
    await supervisor.start()
    try:
        queue.schedule(_HOUSEHOLD)
        await _drain(lambda: queue.pending == frozenset())
    finally:
        await supervisor.stop()

    read = cache.read_screen(_HOUSEHOLD.id)
    assert read.screen is not None
    assert [one.slug for one in read.screen] == ["recently-added"], (
        "the refresh re-composed a provider a stored row disables"
    )


async def test_a_read_during_an_in_flight_refresh_schedules_nothing_and_they_overlap(
    fakes: _Fakes,
) -> None:
    """The concurrency claim, with observed overlap rather than a count.

    "Exactly one refresh for one key" is also what a serialised pair produces,
    so the case records the wall-clock interval the refresh occupied and the
    interval a second read occupied, and asserts they genuinely intersect
    before asserting there was one build.

    The pair is a *read against the refresh* rather than two reads, and that
    is not a weakening. A stale serve never suspends -- driven by hand in
    `tests/unit/test_services_home_stale.py` -- so two of them are disjoint by
    construction and `asyncio.gather` over them would produce exactly the
    disjoint windows `.claude/rules/rows-and-genome.md` records as the trap.
    What the dedup has to survive is a request arriving *while the refresh
    runs*, which is the window a queue that cleared its key at `take()` leaves
    open: that spelling schedules a second full compose over the same
    household, and it is invisible to any case that only counts.
    """
    cache = RowCache(clock=lambda: datetime.now(UTC))
    queue = RefreshQueue()
    provider, row = _gated_provider()
    _stale(cache, ())
    service = HomeService(providers=[provider], cache=cache, refresh=queue.schedule)
    supervisor = _supervisor(
        fakes,
        rows=cache,
        refreshes=queue,
        providers=[provider],
        push_enabled=False,
        worker_enabled=False,
    )
    await supervisor.start()
    try:
        first = await service.compose(_context(_HOUSEHOLD))
        assert first == (), "the first read was served the stale screen"
        assert queue.depth == 1, "and handed the key over"
        # Wait for the lane to be *inside* the build, not merely to have taken
        # the key: the window this case intersects against is the refresh's,
        # and a key off the queue is not yet a refresh in flight.
        await _drain(row.entered.is_set)

        started = time.perf_counter()
        served = _without_suspending(service.compose(_context(_HOUSEHOLD)))
        read_window = (started, time.perf_counter())

        assert queue.depth == 0, "a key already being refreshed must not be queued again"
        assert queue.dropped == 0, "and it was deduplicated, not dropped"
        assert served == (), "the household was served the stale screen it had"

        row.gate.set()
        await _drain(lambda: queue.pending == frozenset())
    finally:
        row.gate.set()
        await supervisor.stop()

    assert len(row.windows) == 1, "one build, over one key"
    assert _overlap(row.windows[0], read_window) > 0.0, (
        f"the read {read_window} and the refresh {row.windows[0]} did not overlap, "
        "so 'one refresh' is what a serialised pair would also produce"
    )


async def test_a_refresh_that_raises_leaves_the_stale_screen_and_names_the_lane(
    fakes: _Fakes,
) -> None:
    """A crashed refresh must cost the refresh and nothing else.

    Three things, and the third is the one a `while True` gets wrong: the
    stale entry survives so the next request is still served, the key is
    released so the household is not locked out of refreshes for the life of
    the process, and the failure is logged **with the lane's name**. Without
    the last, a lane that died leaves an unretrieved task exception CPython
    reports at GC time, to stderr, with no source in it -- the shape `_guard`
    exists for, arriving through a loop instead of through a task.
    """
    cache = RowCache(clock=lambda: datetime.now(UTC))
    queue = RefreshQueue()
    provider, row = _gated_provider()
    row.failure = ZeroDivisionError("a bug in a provider")
    row.gate.set()
    _stale(cache, ())
    supervisor = _supervisor(
        fakes,
        rows=cache,
        refreshes=queue,
        providers=[provider],
        push_enabled=False,
        worker_enabled=False,
    )
    lines: list[str] = []
    sink = logger.add(lines.append, level="TRACE", serialize=True)
    try:
        queue.schedule(_HOUSEHOLD)
        await supervisor.start()
        await _drain(lambda: queue.pending == frozenset())
        assert supervisor.rows_refreshing(), "one bad refresh must not end the lane"
    finally:
        logger.remove(sink)
        await supervisor.stop()

    failure = [line for line in lines if "rows.refresh" in line]
    assert failure, lines
    assert "ZeroDivisionError" in failure[0]
    stale = cache.read_screen(_HOUSEHOLD.id, grace=SCREEN_STALE_GRACE)
    assert stale.freshness is Freshness.STALE, "the stale entry must still be servable"


async def test_the_refresh_lane_is_not_a_source_lane(fakes: _Fakes) -> None:
    """A third lane kind must not change what `running_sources()` means.

    That list is what `/health/ready` reports as `lanes.push`, and it is also
    the mutation surface for "readiness gates on the lanes": a refresh lane
    that joined it would put a screen refresh into a load balancer's decision.
    `tests/integration/test_health.py` is where the status code half is
    settled, against a reachable database; this is the supervisor's own half.
    """
    cache = RowCache(clock=lambda: datetime.now(UTC))
    supervisor = _supervisor(
        fakes, rows=cache, refreshes=RefreshQueue(), push_enabled=False, worker_enabled=False
    )
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.rows_refreshing() is True
        assert supervisor.running_sources() == []
        assert supervisor.crashed_sources() == []
        assert supervisor.worker_running() is False
    finally:
        await supervisor.stop()
    assert supervisor.rows_refreshing() is False, "stop() takes the refresh lane with it"


async def test_no_cache_means_no_refresh_lane(fakes: _Fakes) -> None:
    """The control: the lane is gated on being handed the pair, not on a setting.

    `usher work` builds a supervisor that serves no screens, so it holds
    neither cache nor queue and must start no refresh lane -- a lane polling a
    queue nothing can ever fill is a task and a log line with no reader.
    """
    supervisor = _supervisor(fakes)
    await supervisor.start()
    await _settle()
    try:
        assert supervisor.rows_refreshing() is False
    finally:
        await supervisor.stop()


async def test_the_refresh_is_a_root_span_linked_to_the_request_that_served_stale(
    fakes: _Fakes,
) -> None:
    """PRD 10's `rows.refresh`, and the two invariants that move with it."""
    exporter = InMemorySpanExporter()
    tracers = TracerProvider()
    tracers.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(tracers)

    cache = RowCache(clock=lambda: datetime.now(UTC))
    queue = RefreshQueue()
    provider, row = _gated_provider()
    row.gate.set()
    _stale(cache, ())
    service = HomeService(providers=[provider], cache=cache, refresh=queue.schedule)
    supervisor = _supervisor(
        fakes,
        rows=cache,
        refreshes=queue,
        providers=[provider],
        push_enabled=False,
        worker_enabled=False,
    )
    await supervisor.start()
    try:
        with trace.get_tracer("test").start_as_current_span("GET /home") as request:
            _without_suspending(service.compose(_context(_HOUSEHOLD)))
            request_id = request.get_span_context().span_id
        await _drain(lambda: queue.pending == frozenset())
    finally:
        await supervisor.stop()

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert "rows.refresh" in spans, sorted(spans)
    refresh = spans["rows.refresh"]
    assert refresh.parent is None, "the refresh nested under a request that had already returned"
    assert [link.context.span_id for link in refresh.links] == [request_id]
    assert refresh.attributes is not None
    assert refresh.attributes["usher.home.rows"] == 1

    assert "home.compose" not in spans, (
        "a refresh minted a home.compose -- PRD 10 counts those as compositions a request paid for"
    )
    build = spans["row.build"]
    assert build.parent is not None
    assert build.parent.span_id == refresh.context.span_id


# -- the sync scheduler, and a connection's ask -------------------------


@pytest.fixture
def scheduler_gauges() -> Iterator[None]:
    """A gauge's reader outlives the case that registered it; the slots are module state."""
    yield
    telemetry._scheduler.clear()
    telemetry._sync_age.clear()


class _PresenceStandIn(ScheduledJob):
    """A presence job that records what it was asked and when it ran, and reads no database."""

    name = PRESENCE_JOB_NAME
    period = timedelta(hours=6)

    def __init__(
        self,
        *,
        last: datetime | None = None,
        ages: Mapping[tuple[str, str], float] | None = None,
        on_run: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.asked: list[uuid.UUID] = []
        self.windows: list[tuple[float, float]] = []
        self._last = last
        self._ages = dict(ages or {})
        self._on_run = on_run

    def ask(self, source_id: uuid.UUID) -> None:
        self.asked.append(source_id)

    def ages(self) -> Mapping[tuple[str, str], float]:
        return self._ages

    async def last_done(self) -> datetime | None:
        return self._last if self._last is not None else datetime.now(UTC)

    async def run(self) -> JobOutcome:
        loop = asyncio.get_running_loop()
        started = loop.time()
        if self._on_run is not None:
            await self._on_run()
        self.windows.append((started, loop.time()))
        return JobOutcome.DONE


class _GeneralStandIn(ScheduledJob):
    """A general job, due by `last`, whose run waits on `release` with a deadline that gives up."""

    name = "general.stand-in"
    period = timedelta(days=1)

    def __init__(self, *, last: datetime | None, release: asyncio.Event | None = None) -> None:
        self.windows: list[tuple[float, float]] = []
        self.started = asyncio.Event()
        self._last = last
        self._release = release

    async def last_done(self) -> datetime | None:
        return self._last

    async def run(self) -> JobOutcome:
        loop = asyncio.get_running_loop()
        started = loop.time()
        self.started.set()
        if self._release is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._release.wait(), timeout=2.0)
        self.windows.append((started, loop.time()))
        return JobOutcome.DONE


def _sync_builder(
    job: _PresenceStandIn | None,
) -> Callable[..., tuple[Scheduler, _PresenceStandIn | None]]:
    def build(
        settings: Settings, *, work: object, events: object, user_id: object
    ) -> tuple[Scheduler, _PresenceStandIn | None]:
        scheduler = Scheduler(tick_seconds=settings.scheduler_tick_seconds, lane="scheduler.sync")
        if job is not None:
            scheduler.register(job)
        return scheduler, job

    return build


def _general_builder(job: ScheduledJob) -> Callable[..., Scheduler]:
    def build(settings: Settings, **_: object) -> Scheduler:
        scheduler = Scheduler(tick_seconds=settings.scheduler_tick_seconds)
        scheduler.register(job)
        return scheduler

    return build


async def _delivers(fakes: _Fakes, supervisor: LaneSupervisor, name: str, external_id: str) -> None:
    """Wait for `name`'s lane to connect, then push it one item and wait for it to be stored.

    A lane that crashed instead says so in the deadline's message.
    """
    await _drain(lambda: name in fakes.adapters.built)
    adapter = fakes.adapters.built[name]
    adapter.seed(_item(external_id), datetime.now(UTC))
    adapter.push(SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=(external_id,)))
    await _drain(
        lambda: external_id in _stored(fakes.media_items),
        note=lambda: f"crashed: {supervisor.crashed_sources()}",
    )


async def test_a_connection_asks_the_presence_job_for_a_pass(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, scheduler_gauges: None
) -> None:
    source = _source("A")
    await _seed(fakes, source)
    job = _PresenceStandIn()
    monkeypatch.setattr("usher.api.lanes.build_sync_scheduler", _sync_builder(job))
    supervisor = _supervisor(fakes, worker_enabled=False, scheduler_enabled=True)
    await supervisor.start()
    try:
        await _delivers(fakes, supervisor, "A", "a-1")
    finally:
        await supervisor.stop()
    assert job.asked == [source.id]


async def test_under_never_a_connection_asks_for_nothing(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, scheduler_gauges: None
) -> None:
    await _seed(fakes, _source("A"))
    job = _PresenceStandIn()
    monkeypatch.setattr("usher.api.lanes.build_sync_scheduler", _sync_builder(job))
    supervisor = _supervisor(
        fakes, worker_enabled=False, scheduler_enabled=True, push_gap_close="never"
    )
    await supervisor.start()
    try:
        await _delivers(fakes, supervisor, "A", "a-1")
    finally:
        await supervisor.stop()
    assert job.asked == []


async def test_with_no_presence_job_a_connection_asks_nothing_and_raises_nothing(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, scheduler_gauges: None
) -> None:
    await _seed(fakes, _source("A"))
    built: list[tuple[Scheduler, object]] = []
    real = composition.build_sync_scheduler

    def spy(settings: Settings, **kwargs: Any) -> tuple[Scheduler, object]:
        pair = real(settings, **kwargs)
        built.append(pair)
        return pair

    monkeypatch.setattr("usher.api.lanes.build_sync_scheduler", spy)
    supervisor = _supervisor(
        fakes, worker_enabled=False, scheduler_enabled=True, presence_period_hours=0
    )
    await supervisor.start()
    try:
        await _delivers(fakes, supervisor, "A", "a-1")
        assert supervisor.crashed_sources() == []
        assert supervisor.running_sources() == ["A"]
    finally:
        await supervisor.stop()
    assert len(built) == 1
    scheduler, job = built[0]
    assert job is None
    assert scheduler.jobs == ()


async def test_a_due_pass_runs_while_a_blocked_job_holds_the_other_scheduler(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, scheduler_gauges: None
) -> None:
    """A pass never waits behind the rebuild: the two jobs' windows on the loop's clock overlap.

    The general job waits for the pass to release it, and gives up after two seconds, so
    one scheduler running both would record two disjoint windows rather than hang.
    """
    release = asyncio.Event()
    blocked = _GeneralStandIn(last=None, release=release)

    async def _pass() -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(blocked.started.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        release.set()

    passing = _PresenceStandIn(last=datetime.now(UTC) - timedelta(days=1), on_run=_pass)
    monkeypatch.setattr("usher.api.lanes.build_scheduler", _general_builder(blocked))
    monkeypatch.setattr("usher.api.lanes.build_sync_scheduler", _sync_builder(passing))
    supervisor = _supervisor(
        fakes, push_enabled=False, worker_enabled=False, scheduler_enabled=True
    )
    await supervisor.start()
    try:
        await _drain(lambda: bool(blocked.windows) and bool(passing.windows))
    finally:
        await supervisor.stop()
    assert len(blocked.windows) == 1 and len(passing.windows) == 1, "the premise: both ran once"
    (b_start, b_end), (p_start, p_end) = blocked.windows[0], passing.windows[0]
    overlap = min(b_end, p_end) - max(b_start, p_start)
    assert overlap > 0, (
        f"the pass waited behind the blocked job: {blocked.windows} {passing.windows}"
    )


async def test_stop_stops_both_schedulers(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, scheduler_gauges: None
) -> None:
    general = Scheduler(tick_seconds=300.0)
    sync = Scheduler(tick_seconds=300.0, lane="scheduler.sync")
    monkeypatch.setattr("usher.api.lanes.build_scheduler", lambda settings, **_: general)
    monkeypatch.setattr("usher.api.lanes.build_sync_scheduler", lambda settings, **_: (sync, None))
    supervisor = _supervisor(
        fakes, push_enabled=False, worker_enabled=False, scheduler_enabled=True
    )
    await supervisor.start()
    general_task, sync_task = general.task(), sync.task()
    assert general_task is not None and sync_task is not None, "the premise: both started"
    assert supervisor.scheduler_running() is True
    await supervisor.stop()
    assert general_task.done() and sync_task.done()
    assert supervisor.scheduler_running() is False


async def test_scheduler_running_needs_both_schedulers_live(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, scheduler_gauges: None
) -> None:
    general = Scheduler(tick_seconds=300.0)
    sync = Scheduler(tick_seconds=300.0, lane="scheduler.sync")
    monkeypatch.setattr("usher.api.lanes.build_scheduler", lambda settings, **_: general)
    monkeypatch.setattr("usher.api.lanes.build_sync_scheduler", lambda settings, **_: (sync, None))
    supervisor = _supervisor(
        fakes, push_enabled=False, worker_enabled=False, scheduler_enabled=True
    )
    await supervisor.start()
    try:
        assert supervisor.scheduler_running() is True
        await sync.stop()
        assert supervisor.scheduler_running() is False
    finally:
        await supervisor.stop()


async def test_the_due_gauge_reads_both_schedulers(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    meter_reader: InMemoryMetricReader,
    scheduler_gauges: None,
) -> None:
    hour_ago = datetime.now(UTC) - timedelta(hours=1)
    general = _GeneralStandIn(last=hour_ago)
    presence = _PresenceStandIn(last=hour_ago)
    monkeypatch.setattr("usher.api.lanes.build_scheduler", _general_builder(general))
    monkeypatch.setattr("usher.api.lanes.build_sync_scheduler", _sync_builder(presence))
    supervisor = _supervisor(
        fakes, push_enabled=False, worker_enabled=False, scheduler_enabled=True
    )
    await supervisor.start()
    try:
        await _drain(
            lambda: (
                {
                    labels["scheduled_job"]
                    for _, labels in gauge_readings(meter_reader, "usher.scheduler.job.due")
                }
                == {general.name, PRESENCE_JOB_NAME}
            ),
            note=lambda: f"{gauge_readings(meter_reader, 'usher.scheduler.job.due')}",
        )
    finally:
        await supervisor.stop()
    assert general.windows == [] and presence.windows == [], "the premise: neither was due"


async def test_the_age_gauge_reads_the_presence_job(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    meter_reader: InMemoryMetricReader,
    scheduler_gauges: None,
) -> None:
    job = _PresenceStandIn(ages={("A", "presence"): 4_321.0})
    monkeypatch.setattr("usher.api.lanes.build_sync_scheduler", _sync_builder(job))
    supervisor = _supervisor(
        fakes, push_enabled=False, worker_enabled=False, scheduler_enabled=True
    )
    assert gauge_readings(meter_reader, "usher.sync.age") == [], "the premise: no reading yet"
    await supervisor.start()
    try:
        assert gauge_readings(meter_reader, "usher.sync.age") == [
            (4_321.0, {"source": "A", "kind": "presence"})
        ]
    finally:
        await supervisor.stop()


async def test_a_pass_publishes_to_the_lanes_bus(fakes: _Fakes, scheduler_gauges: None) -> None:
    """The real sync scheduler over the fakes' unit of work: a due pass reads a missing item.

    The item changed before the walk began, so the gap close's delta does not list it, and
    the newest `PRESENCE` run matching it shows the read was the pass's own.
    """
    source = _source("A")
    await _seed(fakes, source)
    walked_at = datetime.now(UTC) - timedelta(hours=7)
    await fakes.runs.add(
        SyncRun(
            source_id=source.id,
            kind=SyncRunKind.FULL,
            status=SyncRunStatus.COMPLETED,
            started_at=walked_at,
            finished_at=walked_at,
        )
    )
    title = Title(
        kind=TitleKind.MOVIE, tmdb_id=329865, name="Arrival", sort_name="Arrival", year=2016
    )
    await fakes.titles.add(title)
    fakes.adapters.stock(_item("emby-new"), walked_at - timedelta(hours=1))
    assert await fakes.titles.get(title.id) is not None, "the premise: the title exists"
    assert _stored(fakes.media_items) == [], "the premise: the source holds no row for the item"
    supervisor = _supervisor(
        fakes, push_enabled=False, worker_enabled=False, scheduler_enabled=True
    )
    await supervisor.start()
    try:
        await _drain(lambda: any(event.title_id == title.id for event in fakes.events.published))
    finally:
        await supervisor.stop()
    updated = [event for event in fakes.events.published if event.title_id == title.id]
    assert [(event.kind, dict(event.data)) for event in updated] == [
        (ClientEventKind.TITLE_UPDATED, {"fields": ["availability"]})
    ]
    latest = await fakes.runs.latest_run(source.id, SyncRunKind.PRESENCE)
    assert latest is not None and latest.status is SyncRunStatus.COMPLETED
    assert latest.items_matched == 1


async def test_under_never_a_pass_logs_its_own_line_and_not_the_lanes(
    fakes: _Fakes, scheduler_gauges: None
) -> None:
    source = _source("A")
    await _seed(fakes, source)
    await _completed_walk(fakes, source)
    sink = io.StringIO()
    supervisor = _supervisor(
        fakes,
        push_enabled=False,
        worker_enabled=False,
        scheduler_enabled=True,
        push_gap_close="never",
    )
    line = _PASS_NEVER_LINE.format("A")
    logger.remove()
    try:
        logger.add(sink, level="INFO", format="{level.name}|{message}")
        await supervisor.start()
        await _drain(lambda: "A's presence pass:" in sink.getvalue(), note=sink.getvalue)
    finally:
        logger.remove()
        await supervisor.stop()
    assert sink.getvalue().splitlines().count(f"INFO|{line}") == 1, sink.getvalue()
    assert _GAP_MARKER not in sink.getvalue(), sink.getvalue()
