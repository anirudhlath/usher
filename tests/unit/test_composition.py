"""`usher.composition`'s process-level wiring."""

import ast
import asyncio
import dataclasses
import io
import os
import pathlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Annotated, Any, cast

import httpx
import pytest
from asgi_lifespan import LifespanManager
from fastapi import Depends, Request
from loguru import logger
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import usher
import usher.services.bootstrap
from tests.fakes.bulk_catalog_repository import FakeBulkCatalogRepository
from tests.fakes.collection_repository import FakeCollectionRepository
from tests.fakes.credit_repository import FakeCreditRepository
from tests.fakes.curated_row_repository import FakeCuratedRowRepository
from tests.fakes.embedding import FakeEmbedder
from tests.fakes.episode_repository import FakeEpisodeRepository
from tests.fakes.image_repository import FakeImageRepository
from tests.fakes.import_run_repository import FakeImportRunRepository
from tests.fakes.job_queue import FakeJobQueue
from tests.fakes.llm_call_repository import FakeLLMCallRepository
from tests.fakes.llm_client import FakeLLMClient, usage
from tests.fakes.media_item_repository import FakeMediaItemRepository
from tests.fakes.metadata_provider import FakeMetadataProvider
from tests.fakes.person_repository import FakePersonRepository
from tests.fakes.raw_payload_store import FakeRawPayloadStore
from tests.fakes.row_provider_settings_repository import FakeRowProviderSettingsRepository
from tests.fakes.seed_row_repository import FakeSeedRowRepository
from tests.fakes.source_adapter import FakeSourceAdapter
from tests.fakes.taste_repository import FakeTasteRepository
from tests.fakes.title_embedding_repository import FakeTitleEmbeddingRepository
from tests.fakes.title_repository import FakeTitleRepository
from tests.fakes.watch_state_repository import FakeWatchStateRepository
from usher.adapters.bulk.imdb import IMDbTitleDataset
from usher.adapters.bulk.tmdb_ids import TMDbIdDataset
from usher.adapters.emby.adapter import EmbyAdapter
from usher.api.app import create_app
from usher.api.deps import get_search_service, get_source_adapter_factory, get_source_gates
from usher.composition import (
    _READS,
    _WRITTEN_BY,
    BootstrapOutcome,
    ConcededImport,
    FailedImport,
    Pipeline,
    SkippedStep,
    SourceGateRegistry,
    SourceRegistry,
    UnitOfWork,
    _worker_handlers,
    adapter_factory,
    build_curation_service,
    build_enrich_service,
    build_pipeline,
    build_presence_pass,
    build_search_service,
    build_worker,
    embedder,
    llm_client,
    metadata_provider,
    nothing,
    run_bootstrap,
    source_gates,
    unit_of_work,
    worker_concurrency,
    worker_kinds,
)
from usher.config import Settings
from usher.db.base import build_session_factory
from usher.db.repositories.search_query import PostgresSearchQueryRepository
from usher.domain.bootstrap import (
    FULL_SEQUENCE,
    PHASE_ALIASES,
    BootstrapPhase,
    ImportRun,
    ImportRunStatus,
)
from usher.domain.curation import LLMPurpose
from usher.domain.enums import EnrichmentState, SourceKind, TitleKind
from usher.domain.ids import new_id
from usher.domain.jobs import JobKind, JobPriority, JobStatus
from usher.domain.rows import BuiltRow, DisplayHint, RowCard, RowFamily
from usher.domain.source import Source
from usher.domain.title import Title
from usher.ports.bulk import (
    GENOME_TAG_COUNT,
    BulkBatch,
    BulkCursor,
    BulkDataset,
    GenomeTag,
    ImdbTitle,
)
from usher.ports.credentials import SourceCredentials
from usher.ports.embedding import Embedder
from usher.ports.errors import (
    PortDataMalformed,
    PortUnavailable,
    RepositoryConflict,
    UsherPortError,
)
from usher.ports.events import ClientEvent, EventPublisher, NullEventPublisher
from usher.ports.ingest import MediaItemUpsert, WatchStateWrite
from usher.ports.jobs import JobQueue, JobRequest
from usher.ports.repository import (
    CrosswalkLinkResult,
    CuratedRowRepository,
    LLMCallRepository,
    MediaItemRepository,
    TitleRepository,
    WatchStateRepository,
)
from usher.ports.source import (
    SourceAdapter,
    SourceAdapterFactory,
    SourceItem,
    SourceItemKind,
)
from usher.services.bootstrap import RetryPolicy
from usher.services.curation_pool import CandidatePoolService
from usher.services.curation_validate import ITEM_IDS_KEY, REASON_KEY, ROWS_KEY, TITLE_KEY
from usher.services.events import DeferredEventPublisher
from usher.services.handlers import SourceBinding
from usher.services.rows import ROW_PROVIDERS
from usher.services.rows.cache import RowCache
from usher.services.taste import TasteService

#: The size of the pool `_pipeline_over_fakes` puts on the pipeline, deliberately
#: neither 200 nor the number of candidates any case seeds.
POOL_SIZE = 6


def _pipeline_over_fakes(
    *,
    titles: TitleRepository,
    queue: JobQueue,
    curated: CuratedRowRepository | None = None,
    ledger: LLMCallRepository | None = None,
    watch_states: WatchStateRepository | None = None,
    media_items: MediaItemRepository | None = None,
    commit: Callable[[], Awaitable[None]] | None = None,
    events: EventPublisher | None = None,
) -> Pipeline:
    """A `Pipeline` carrying the fields `build_worker`'s factories read.

    `cast` rather than a fake per field: every remaining slot is genuinely
    unused on this path, and filling twelve of them would make the case read
    as a test of `build_pipeline` rather than of one wiring decision.

    Nothing on the curation path is `unused`, unlike the four fields above it:
    `build_worker` constructs `CurationService` eagerly whenever a client exists, and a
    `None` there constructs perfectly well and fails an `AttributeError` deep inside the
    first generation. The four optional arguments exist so a case can hold the same
    objects the pipeline does and read back what the service wrote into *them*.
    """
    settled = _Recording() if commit is None else commit

    unused = cast(Any, None)
    # `build_derive_service` reads four more slots than
    # `build_enrich_service` does, so they are real fakes rather than
    # `unused`: `build_worker` constructs the service eagerly, and a `None`
    # there fails at construction rather than at the one wiring decision
    # under test.
    people = FakePersonRepository()
    titles_store = titles if isinstance(titles, FakeTitleRepository) else FakeTitleRepository()
    history = FakeWatchStateRepository() if watch_states is None else watch_states
    embeddings = FakeTitleEmbeddingRepository()
    taste = TasteService(
        watch_states=history,
        embeddings=embeddings,
        titles=titles,
        taste=FakeTasteRepository(history),
        # The shipped default. Curation has to run without one, and
        # `CandidatePoolService` then returns the base order whole.
        embedder=None,
        now=lambda: datetime(2026, 8, 7, tzinfo=UTC),
    )
    return Pipeline(
        sources=unused,
        credentials=unused,
        titles=titles,
        matching=unused,
        media_items=unused if media_items is None else media_items,
        episodes=FakeEpisodeRepository(),
        watch_states=history,
        payloads=FakeRawPayloadStore(),
        bulk=FakeBulkCatalogRepository(),
        import_runs=FakeImportRunRepository(),
        runs=unused,
        queue=queue,
        embeddings=embeddings,
        neighbors=unused,
        taste_rows=FakeTasteRepository(),
        curated_rows=FakeCuratedRowRepository() if curated is None else curated,
        seed_rows=FakeSeedRowRepository(),
        llm_calls=FakeLLMCallRepository() if ledger is None else ledger,
        people=people,
        credits=FakeCreditRepository(people, titles_store),
        collections=FakeCollectionRepository(),
        images=FakeImageRepository(),
        adapters=unused,
        matcher=unused,
        ingest=unused,
        reconcile=unused,
        watch=unused,
        search=unused,
        similar=unused,
        taste=taste,
        pool=CandidatePoolService(
            titles=titles, embeddings=embeddings, taste=taste, size=POOL_SIZE
        ),
        row_providers=ROW_PROVIDERS,
        row_provider_settings=FakeRowProviderSettingsRepository(),
        events=NullEventPublisher() if events is None else events,
        commit=settled,
        rollback=unused,
    )


#: `json_schema`'s own nesting key, spelled once rather than four times in one
#: subscript chain.
_PROPERTIES = "properties"

#: One shelf of five handles -- `DEFAULT_MIN_CARDS` exactly, so a validator floor
#: moving up is a failure here rather than a silently shorter screen -- and every one
#: of them inside `POOL_SIZE`.
_ROWS = {
    ROWS_KEY: [
        {
            TITLE_KEY: "Slow-burn science fiction",
            REASON_KEY: "Quiet, long, and mostly about one person and a machine.",
            ITEM_IDS_KEY: [1, 2, 3, 4, 5],
        }
    ]
}


async def _candidates(titles: FakeTitleRepository, *, count: int) -> list[Title]:
    """`count` unwatched, enriched films, seeded **worst first**.

    The pool ranks on `vote_count` descending, so an ascending seed makes pool order
    the reverse of the order `new_id()` minted these in -- the UUIDv7 trap. With a
    best-first fixture a 1-based handle map, a 0-based one and "insertion order" all
    agree, and the handle scheme rests on which one was sent.
    """
    seeded = []
    for index in range(count):
        one = Title(
            id=new_id(),
            kind=TitleKind.MOVIE,
            name=f"Candidate {index}",
            sort_name=f"candidate {index}",
            year=2019,
            tmdb_vote_count=index,
            enrichment_state=EnrichmentState.ENRICHED,
        )
        await titles.add(one)
        seeded.append(one)
    return seeded


class _Recording:
    """The pipeline's `commit`, counted.

    `CurationService` owes **one** commit per generation covering both of its
    writes: PRD 10's dashboard 5 is `llm_calls JOIN curated_rows USING
    (generation_id)`, so a commit between them is a window in which a screen
    exists with no cost attributed to it. A wiring that handed the service
    some other callable -- `session.commit` captured elsewhere, a no-op --
    would leave this at zero.
    """

    def __init__(self) -> None:
        self.commits = 0

    async def __call__(self) -> None:
        self.commits += 1


def _settings(tmdb_api_key: SecretStr | None = None, **rest: object) -> Settings:
    return Settings(
        database_url=SecretStr("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher"),
        secret_key=SecretStr("0" * 32),
        tmdb_api_key=tmdb_api_key,
        **rest,  # type: ignore[arg-type]
    )


@pytest.fixture
def warnings() -> Iterator[io.StringIO]:
    sink = io.StringIO()
    logger.remove()
    logger.add(sink, level="WARNING")
    yield sink
    logger.remove()


async def test_a_missing_tmdb_key_is_reported_where_the_decision_is_made(
    warnings: io.StringIO,
) -> None:
    """A missing TMDb key is a *narrowed* deployment, not a silent one.

    An operator whose enrich queue never drains has to be able to see why. Once per
    process is where that belongs -- this function is called exactly once by each of the
    three composition roots (`usher work`, `usher push`, and `create_app`'s lifespan).
    """
    settings = _settings()
    assert settings.tmdb_api_key is None

    provider, aclose = await metadata_provider(settings)
    await aclose()

    assert provider is None
    logged = warnings.getvalue()
    assert "TMDb" in logged
    assert logged.count("enrich") == 1, f"reported more than once: {logged}"


async def test_a_configured_tmdb_key_says_nothing(warnings: io.StringIO) -> None:
    """The other half: a configured provider says nothing.

    A warning every correctly-configured deployment sees is a warning nobody reads --
    the same rule `EmbyAdapter.verify` follows for its administrator probe.
    """
    settings = _settings(SecretStr("0" * 32))

    provider, aclose = await metadata_provider(settings)
    await aclose()

    assert provider is not None
    assert warnings.getvalue() == ""


async def test_the_enrich_service_enqueues_into_the_pipelines_own_queue() -> None:
    """Behavioural, never an identity check on a private attribute.

    An `EnrichService` built with a queue of its own passes every case in
    `tests/unit/test_services_enrich.py` and enqueues into an object nothing
    else reads -- so a running deployment enriches titles, indexes none of
    them, and reports no error anywhere. The only way to see that is to drive
    an enrichment through `build_enrich_service` and then read the *pipeline's*
    queue.

    Assembled over fakes rather than over a session: this is a wiring claim,
    and `build_enrich_service` takes a `Pipeline` whose fields are ports.
    """
    titles = FakeTitleRepository()
    title = Title(
        kind=TitleKind.MOVIE,
        tmdb_id=90000550,
        name="The Quiet Vacuum",
        sort_name="quiet vacuum, the",
        enrichment_state=EnrichmentState.STUB,
    )
    await titles.add(title)
    queue = FakeJobQueue()
    pipeline = _pipeline_over_fakes(titles=titles, queue=queue)

    service = build_enrich_service(
        pipeline, _settings(), FakeMetadataProvider(), events=NullEventPublisher()
    )
    await service.enrich(title.id)

    assert (await queue.depth())[JobKind.INDEX] == 1


async def test_the_worker_offers_an_enrichments_frame_after_the_jobs_own_commit() -> None:
    """An event is a statement about committed state, through the real wiring.

    This is the half `tests/unit/test_services_jobs.py` cannot make: that file
    pins `JobWorker`'s buffer against a handler written for it; this one
    asserts the *decision* `build_worker` makes -- that the `EnrichService` it
    constructs is handed `worker.events` rather than `pipeline.events`. The two
    are indistinguishable from inside either module: a worker that buffers
    correctly and a factory that hands the bare bus past it publishes exactly
    as it does today, and every case in both files stays green.

    Driven through `run_once` rather than by reading a private attribute off
    the service, for the reason
    `test_the_enrich_service_enqueues_into_the_pipelines_own_queue` states
    above it: the claim is about what a running deployment does.
    """
    log: list[str] = []

    class _Bus(NullEventPublisher):
        async def publish(self, event: ClientEvent) -> None:
            log.append("publish")

    async def _commit() -> None:
        log.append("commit")

    titles = FakeTitleRepository()
    title = Title(
        kind=TitleKind.MOVIE,
        tmdb_id=90000550,
        name="The Quiet Vacuum",
        sort_name="quiet vacuum, the",
        enrichment_state=EnrichmentState.STUB,
    )
    await titles.add(title)
    queue = FakeJobQueue()
    await queue.enqueue(
        [JobRequest(kind=JobKind.ENRICH, key=str(title.id), priority=JobPriority.DEMAND)]
    )
    pipeline = _pipeline_over_fakes(titles=titles, queue=queue, commit=_commit, events=_Bus())

    worker = build_worker(
        _work_for(pipeline),
        _settings(),
        provider=FakeMetadataProvider(),
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )
    assert await worker.run_once() == 1

    assert log.count("publish") == 1, f"the enrichment published {log.count('publish')} frames"
    assert log[-1] == "publish", f"the frame was offered mid-job: {log}"
    assert log[-2] == "commit", f"nothing was committed between the handler and the frame: {log}"


async def test_the_worker_hands_the_enrich_service_the_row_cache_it_was_built_with() -> None:
    """The whole chain, driven rather than read.

    `build_worker(rows=...)` -> `_worker_handlers` -> `build_enrich_service(cache=...)`
    -> `EnrichService`.

    `tests/unit/test_services_enrich.py` pins the service against a cache
    handed to it directly, which says nothing about whether any composition
    root ever hands it one -- and this file already records why that gap is
    the expensive kind: *"a dependency every test overrides is a dependency no
    test covers, and the type checker is what has been holding it."* Four
    `None`-able keyword arguments are threaded through three functions here,
    and `mypy` is happy with every one of them defaulting to `None` for ever.

    Driven through `run_once` for
    `test_the_worker_offers_an_enrichments_frame_after_the_jobs_own_commit`'s
    stated reason: the claim is about what a running deployment does, and
    reading `._cache` off the service would pass against a worker that never
    claims an enrich job at all.
    """
    titles = FakeTitleRepository()
    title = Title(
        kind=TitleKind.MOVIE,
        tmdb_id=90000550,
        name="The Quiet Vacuum",
        sort_name="quiet vacuum, the",
        enrichment_state=EnrichmentState.STUB,
    )
    await titles.add(title)
    queue = FakeJobQueue()
    await queue.enqueue(
        [JobRequest(kind=JobKind.ENRICH, key=str(title.id), priority=JobPriority.DEMAND)]
    )
    pipeline = _pipeline_over_fakes(titles=titles, queue=queue)

    cache = RowCache(clock=lambda: datetime.now(UTC))
    user_id = uuid.uuid4()
    row = BuiltRow(
        slug="because-you-watched",
        title="Because You Watched",
        family=RowFamily.SIMILARITY,
        display_hint=DisplayHint.PORTRAIT,
        ttl=timedelta(hours=6),
        cards=(
            RowCard(
                title_id=title.id,
                kind=TitleKind.MOVIE,
                name="The Quiet Vacuum",
                enrichment_state=EnrichmentState.SKELETON,
            ),
        ),
    )
    cache.put_row(user_id, row.slug, row, ttl=row.ttl)
    cache.put_screen(user_id, (row,), ttl=timedelta(seconds=30))

    worker = build_worker(
        _work_for(pipeline),
        _settings(),
        provider=FakeMetadataProvider(),
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
        rows=cache,
    )
    assert cache.size == 2, "the premise: the shelf and the screen are cached before the job runs"

    assert await worker.run_once() == 1

    assert cache.get_row(user_id, "because-you-watched") is None
    assert cache.get_screen(user_id) is None


async def test_a_worker_built_without_a_row_cache_still_enriches() -> None:
    """`usher work`'s arm.

    `rows` defaults to `None` all the way down, and a root that composes no screens must
    not acquire a required collaborator, which is why the parameter is optional rather
    than positional.
    """
    titles = FakeTitleRepository()
    title = Title(
        kind=TitleKind.MOVIE,
        tmdb_id=90000550,
        name="The Quiet Vacuum",
        sort_name="quiet vacuum, the",
        enrichment_state=EnrichmentState.STUB,
    )
    await titles.add(title)
    queue = FakeJobQueue()
    await queue.enqueue(
        [JobRequest(kind=JobKind.ENRICH, key=str(title.id), priority=JobPriority.DEMAND)]
    )
    pipeline = _pipeline_over_fakes(titles=titles, queue=queue)

    worker = build_worker(
        _work_for(pipeline),
        _settings(),
        provider=FakeMetadataProvider(),
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert await worker.run_once() == 1
    enriched = await titles.get(title.id)
    assert enriched is not None
    assert enriched.enrichment_state is EnrichmentState.ENRICHED


def test_only_the_worker_defers_and_the_push_and_reconcile_lanes_do_not() -> None:
    """The push and reconcile lanes publish as they go.

    That is a decision rather than an omission.
    """
    root = pathlib.Path(usher.__file__).parent
    sites = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "DeferredEventPublisher"
    )

    assert sites, "the scan found no construction at all; it would pass over an empty tree"
    assert sites == ["composition.py"], f"a second lane wraps its publisher: {sites}"


async def test_no_embedder_configured_degrades_rather_than_raising(
    warnings: io.StringIO,
) -> None:
    """The same shape `metadata_provider` has, for the same reason.

    A worker refusing to start without a model would take three working lanes down with
    the fourth. PRD 05's catalog-lookup tier -- full-text plus trigram -- needs no model
    at all, so "no embedder" is a *narrowed* deployment rather than a broken one.
    Reported here, once per process, and not in `build_worker`, which runs once per
    worker *pass* at a 5 s floor.
    """
    built, aclose = await embedder(_settings(embedding_enabled=False))
    await aclose()  # the no-op half of the pair, callable unconditionally

    assert built is None
    logged = warnings.getvalue()
    assert logged.count("index jobs") == 1, f"reported more than once: {logged}"


def test_a_worker_without_an_embedder_registers_no_index_handler() -> None:
    """`run_once` claims `list(self._handlers)`, so an unrunnable kind must stay out.

    Claiming a kind you cannot run either crashes on the lookup or parks work whose only
    problem is that it was offered to the wrong process, and a job parked that way needs
    a human to release it. Rules out registering `INDEX` unconditionally and letting
    `IndexService` hold `None`. The `ENRICH` and `CURATE` halves are asserted alongside
    it so the three guards cannot drift into "two guarded, one not", and `MATCH` is
    asserted so an implementation registering *nothing* cannot pass. This is the default
    deployment -- no key, no extra, no model -- and its five claimable kinds are the
    whole of what it can do. `bootstrap` is among them for `sync`'s reason: a bulk
    import needs only a writable data directory and an outbound client.
    """
    worker = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=None,
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert worker.registered_kinds == frozenset(
        {
            JobKind.MATCH,
            JobKind.WATCH_HISTORY,
            JobKind.WATCH_WRITEBACK,
            JobKind.SYNC,
            JobKind.BOOTSTRAP,
        }
    )


def test_a_write_back_handler_is_registered_in_every_build() -> None:
    """The kind a client's own press enqueues, so no deployment may lack it.

    A job kind whose registration is guarded is a queue that grows forever: `run_once`
    claims `list(self._handlers)`, so a `WATCH_WRITEBACK` behind any condition leaves
    the shipped default deployment enqueueing a job on every `PUT /watch/...` that
    nothing ever claims. That is not the benign "leave it for a worker that can run it"
    bargain `INDEX` makes, because there is no such worker: the handler needs a TMDb
    key, an embedder and an LLM endpoint exactly as much as `match` does, which is not
    at all. Asserted against the **bare** build, with the fully-equipped build beside it
    as the control that stops the case passing against a registration nothing reaches.
    """
    bare = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=None,
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )
    equipped = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=FakeMetadataProvider(),
        embedder=FakeEmbedder(),
        client=FakeLLMClient(),
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert JobKind.WATCH_WRITEBACK in bare.registered_kinds
    assert JobKind.WATCH_WRITEBACK in equipped.registered_kinds


async def test_a_write_back_job_reaches_the_source_through_the_pipelines_own_repositories() -> None:
    """The registration end to end: a real job, a real worker, a real adapter.

    Two things only this shape can say. `mypy` holds the *types* of the two
    repositories `build_worker` hands the handler and says nothing about them
    being the **pipeline's** -- a second `FakeMediaItemRepository` built here
    would type-check and would answer `None` for every key, so the case reads
    the state back through the objects the pipeline holds. And the `user_id`
    is the one the root bound, which is the half `watch_history` already
    depends on: a handler reading some other household's row would push a
    position this household never set.

    `run_once() == 1` is the premise, not the result -- a worker that never
    claimed the kind returns 0 and every later assertion would be about an
    empty ledger.
    """
    source = Source(
        kind=SourceKind.EMBY,
        name="Living Room",
        base_url="https://emby.example",
        credentials_ref="ref",
        device_id="device",
    )
    adapter = FakeSourceAdapter(source)
    adapter.seed(
        SourceItem(external_id="emby-1", name="A Film", kind=SourceItemKind.MOVIE),
        datetime(2026, 8, 11, tzinfo=UTC),
    )
    media_items = FakeMediaItemRepository()
    title_id = new_id()
    await media_items.upsert_many(
        [
            MediaItemUpsert(
                source_id=source.id,
                external_id="emby-1",
                title_id=title_id,
                episode_id=None,
                container=None,
                video_codec=None,
                audio_codec=None,
                width=None,
                height=None,
                hdr_format=None,
                audio_channels=None,
                file_size_bytes=None,
                runtime_seconds=None,
                added_at=None,
                last_seen_at=datetime(2026, 8, 11, tzinfo=UTC),
            )
        ]
    )
    watch_states = FakeWatchStateRepository()
    household = new_id()
    await watch_states.set_from_client(
        WatchStateWrite(
            user_id=household,
            title_id=title_id,
            episode_id=None,
            position_seconds=613,
            played=False,
        )
    )
    queue = FakeJobQueue()
    pipeline = _pipeline_over_fakes(
        titles=FakeTitleRepository(),
        queue=queue,
        watch_states=watch_states,
        media_items=media_items,
    )

    async def resolve(external_id: str) -> SourceBinding | None:
        return SourceBinding(source=source, adapter=adapter)

    worker = build_worker(
        _work_for(pipeline),
        _settings(),
        provider=None,
        embedder=None,
        client=None,
        registry=_ScriptedRegistry(resolve),
        user_id=household,
    )
    await queue.enqueue([JobRequest(kind=JobKind.WATCH_WRITEBACK, key="emby-1", priority=80)])

    assert await worker.run_once() == 1, "the worker never claimed the write-back job"

    assert adapter.recorded("emby-1") == (613, False)
    assert queue.jobs_of(JobKind.WATCH_WRITEBACK) == [], "a successful job kept its row"


def test_a_bare_build_registers_exactly_the_five_unconditional_kinds() -> None:
    """The four conditional kinds are `ENRICH`, `DERIVE`, `INDEX` and `CURATE`.

    A set equality rather than a membership check: a sixth kind registered
    unconditionally and a fifth one quietly made conditional are both failures,
    and only the equality catches the second. The three cases below are the
    controls that keep this from passing on a worker that registers nothing.
    """
    bare = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=None,
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert bare.registered_kinds == frozenset(
        {
            JobKind.BOOTSTRAP,
            JobKind.MATCH,
            JobKind.SYNC,
            JobKind.WATCH_HISTORY,
            JobKind.WATCH_WRITEBACK,
        }
    )


def test_a_worker_with_an_embedder_registers_the_index_handler() -> None:
    """The control that makes the case above evidence rather than a tautology.

    Without it, an implementation registering *nothing* passes.
    """
    worker = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=None,
        embedder=FakeEmbedder(),
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert JobKind.INDEX in worker.registered_kinds


def test_a_worker_without_a_provider_registers_no_derive_handler() -> None:
    """`DERIVE` is guarded on the **provider**, not on the embedder.

    The guard is correct rather than merely consistent: `DeriveService` holds a
    `MetadataProvider` for `to_derivation`, and a deployment with no key has no TMDb
    payloads in `raw_payloads` to derive from at all -- they exist only because a key
    once did. Rules out the unguarded registration, whose symptom is a parked job on a
    keyless deployment, needing a human to release work whose only problem was the
    process it was offered to. Leaving it pending for a worker that has a key is
    `INDEX`'s bargain, one lane over.
    """
    worker = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=None,
        embedder=FakeEmbedder(),
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert JobKind.DERIVE not in worker.registered_kinds
    # The embedder is present, so this is a guard on the provider rather than
    # on "anything optional" -- without this line the case passes against a
    # `DERIVE` registered under `embedder is not None`.
    assert JobKind.INDEX in worker.registered_kinds


def test_a_worker_with_a_provider_registers_the_derive_handler() -> None:
    """The control that makes the case above evidence rather than a tautology.

    Without it, an implementation registering *nothing* passes.
    """
    worker = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=FakeMetadataProvider(),
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert JobKind.DERIVE in worker.registered_kinds
    assert JobKind.INDEX not in worker.registered_kinds


# -- the LLM client, and the curate lane it turns on -----------------------


async def test_no_llm_configured_degrades_rather_than_raising(
    warnings: io.StringIO,
) -> None:
    """The shipped default: `(None, no-op)` rather than a raise.

    The same shape `metadata_provider` and `embedder` already have. Off by default is
    the honest default twice over: nine of the ten row providers need no model, so
    `GET /home` is a shorter screen rather than a broken one, and turning it on sends
    the household's watch history to whatever `USHER_LLM_BASE_URL` names, which may be
    a machine the household does not own. Reported here, once per process, and **not**
    in `build_worker`, which runs once per worker *pass* at a 5 s floor.
    """
    settings = _settings()
    assert settings.llm_enabled is False, "the premise: off is the shipped default"

    built, aclose = await llm_client(settings)
    await aclose()  # the no-op half of the pair, callable unconditionally

    assert built is None
    logged = warnings.getvalue()
    assert logged.count("curate and seed_row jobs") == 1, f"reported more than once: {logged}"


async def test_a_configured_llm_is_built_and_says_nothing(warnings: io.StringIO) -> None:
    """The other half, and the control that makes the case above evidence.

    Without it, a factory that answered `(None, warning)` for *every* deployment passes.
    A warning every correctly-configured deployment sees is a warning nobody reads --
    the rule `metadata_provider`'s pair already follows. Nothing here opens a socket:
    the client is an `httpx.AsyncClient` that has not been asked for anything.
    """
    built, aclose = await llm_client(_settings(llm_enabled=True))
    try:
        assert built is not None
    finally:
        await aclose()

    assert warnings.getvalue() == ""


async def test_a_credentialled_endpoint_with_no_prices_says_the_ledger_will_read_zero(
    warnings: io.StringIO,
) -> None:
    """`llm_price_*_per_mtok` both default to `Decimal(0)` and no provider reports one.

    So `cost_usd` is computed from those two numbers alone, and an operator who never
    set them gets `0.00000000` on every row -- a figure that reads as a number and is an
    absence. The credential is the gate, and it is what keeps this off the shipped
    deployment: zero is the honest value for a self-hosted endpoint, so warning on price
    alone would be the warning every correctly-configured deployment sees. A hosted
    provider requires an `llm_api_key` and a local one needs none, so the credential
    separates the two populations.
    """
    built, aclose = await llm_client(
        _settings(llm_enabled=True, llm_api_key=SecretStr("sk-" + "0" * 44)),
    )
    try:
        assert built is not None
    finally:
        await aclose()

    logged = warnings.getvalue()
    assert logged.count("cost_usd") == 1, f"reported more than once: {logged}"
    # Never the credential itself, on the one line that exists because a
    # credential is present.
    assert "sk-" not in logged


async def test_a_credentialled_endpoint_with_prices_set_says_nothing(
    warnings: io.StringIO,
) -> None:
    """The control that makes the case above evidence.

    Without it, a warning fired for every credentialled deployment would pass just as
    well.
    """
    built, aclose = await llm_client(
        _settings(
            llm_enabled=True,
            llm_api_key=SecretStr("sk-" + "0" * 44),
            llm_price_in_per_mtok=Decimal(3),
            llm_price_out_per_mtok=Decimal(15),
        ),
    )
    try:
        assert built is not None
    finally:
        await aclose()

    assert warnings.getvalue() == ""


def test_a_worker_without_an_llm_client_registers_no_curate_handler() -> None:
    """`CURATE` is guarded on the **client**, exactly as `INDEX` is on the embedder.

    `run_once` claims `list(self._handlers)`, so a worker with no model must not ask for
    work it cannot do: claiming it either crashes on the lookup or parks a job whose
    only problem is the process it was offered to. Rules out registering `CURATE`
    unconditionally, which cannot even be spelled without weakening
    `CurationService`'s `client: LLMClient` to `LLMClient | None` -- "no client, no
    curation" is a `mypy` fact at the one layer that can know it. The embedder is
    present, so this is a guard on the client rather than on "anything optional", and
    the `MATCH` line stops it passing against an implementation registering *nothing*.
    """
    worker = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=None,
        embedder=FakeEmbedder(),
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert JobKind.CURATE not in worker.registered_kinds
    assert JobKind.INDEX in worker.registered_kinds
    assert JobKind.MATCH in worker.registered_kinds


def test_a_worker_with_an_llm_client_registers_the_curate_handler() -> None:
    """The control that makes the case above evidence rather than a tautology.

    `INDEX` is asserted absent alongside it, so the two guards cannot drift into "one
    client turns both on".
    """
    worker = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())),
        _settings(),
        provider=None,
        embedder=None,
        client=FakeLLMClient(),
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )

    assert JobKind.CURATE in worker.registered_kinds
    assert JobKind.INDEX not in worker.registered_kinds


async def test_the_worker_runs_a_curate_job_into_the_pipelines_own_curated_rows() -> None:
    """Behavioural, never an identity check on a private attribute.

    Driven through `run_once` rather than through a handler this file reached for, so
    registration, claiming, the key conversion and the write are one assertion instead
    of four hopeful ones. A `CurationService` wired to repositories of its own passes
    every case in `tests/unit/test_services_curation.py` -- the screen is written, the
    ledger row is written, nothing raises -- while a running deployment generates a
    household's shelves into an object nothing serves from. The household is the job's
    key and nothing else, which is the other half: `build_worker` is handed a `user_id`
    for `watch_history`'s handler, and a curate handler that took *that* would write
    household B's generation onto household A's screen.
    """
    titles = FakeTitleRepository()
    await _candidates(titles, count=POOL_SIZE + 2)
    curated = FakeCuratedRowRepository()
    ledger = FakeLLMCallRepository()
    queue = FakeJobQueue()
    pipeline = _pipeline_over_fakes(titles=titles, queue=queue, curated=curated, ledger=ledger)
    bound = new_id()
    household = new_id()
    assert household != bound, "the premise: the key names a household the root did not bind"
    worker = build_worker(
        _work_for(pipeline),
        _settings(),
        provider=None,
        embedder=None,
        client=FakeLLMClient.returning(_ROWS, usages=[usage(model="test/answered-1")]),
        registry=_no_sources(),
        user_id=bound,
    )
    await queue.enqueue([JobRequest(kind=JobKind.CURATE, key=str(household), priority=20)])

    assert await worker.run_once() == 1, "the worker never claimed the curate job"

    assert [row.user_id for row in curated.rows] == [household]
    assert [call.ok for call in ledger.calls] == [True]
    assert queue.jobs_of(JobKind.CURATE) == [], "a successful job kept its row"


async def test_the_curation_service_is_built_over_the_pipelines_pool_and_commits_once() -> None:
    """The two collaborators a second copy would be invisible against.

    And the one call that has to cover both writes.
    `build_curation_service` must take `pipeline.pool` rather than construct a
    `CandidatePoolService` over the same repositories: a second one would be
    built at `settings.curation_pool_size`, which is 200, and would answer
    *identically* on every fixture seeding fewer than that. The pool's size is
    the only thing that separates them, and `_schema(len(candidates))` puts it
    on the wire where a case can read it -- so the fixture seeds more
    candidates than `POOL_SIZE` admits and asserts on the handle ceiling the
    model was actually sent.

    One commit, because PRD 10's dashboard 5 is `llm_calls JOIN curated_rows
    USING (generation_id)`: a commit between the two writes is a window in
    which a screen exists with no cost attributed to it. A wiring that handed
    the service some other callable would leave this at zero, and the count is
    what tells "the pipeline's commit" from "a commit".
    """
    titles = FakeTitleRepository()
    seeded = await _candidates(titles, count=POOL_SIZE + 2)
    assert len(seeded) > POOL_SIZE, "the premise: more candidates exist than the pool admits"
    ledger = FakeLLMCallRepository()
    commits = _Recording()
    pipeline = _pipeline_over_fakes(
        titles=titles, queue=FakeJobQueue(), ledger=ledger, commit=commits
    )
    client = FakeLLMClient.returning(_ROWS, usages=[usage(model="test/answered-1")])

    await build_curation_service(pipeline, _settings(), client).generate(new_id())

    assert len(client.calls) == 1, "one generation is one billed call"
    handles = client.calls[0].schema[_PROPERTIES][ROWS_KEY]["items"][_PROPERTIES][ITEM_IDS_KEY]
    assert handles["items"]["maximum"] == POOL_SIZE, (
        "the model was offered a pool this factory built rather than the pipeline's"
    )
    assert len(ledger.calls) == 1, "one generation is one ledger row"
    assert commits.commits == 1, "the screen and its cost must land in one transaction"


async def test_a_curate_job_for_an_empty_catalog_parks_and_buys_nothing() -> None:
    """Every command works against an empty database, including the one that spends.

    A generation for a household with nothing to recommend is a charge with a
    guaranteed empty answer, so `CurationService` raises **before** the client
    is touched, and it is the one failure path that writes no `llm_calls` row
    at all: nothing was attempted for a ledger to hold a row about.
    `PortDataMalformed` rather than `PortUnavailable`, so `JobWorker` parks it
    instead of spending four more completions reaching the same answer -- an
    empty catalog is an operator's problem and does not improve on a backoff
    schedule.

    Asserted on the diagnostics rather than on the verdict: an implementation
    that called the model and *then* found nothing usable parks with the same
    status, and `client.calls == []` is what tells the two apart.
    """
    ledger = FakeLLMCallRepository()
    client = FakeLLMClient.returning(_ROWS)
    queue = FakeJobQueue()
    worker = build_worker(
        _work_for(_pipeline_over_fakes(titles=FakeTitleRepository(), queue=queue, ledger=ledger)),
        _settings(),
        provider=None,
        embedder=None,
        client=client,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )
    await queue.enqueue([JobRequest(kind=JobKind.CURATE, key=str(new_id()), priority=20)])

    assert await worker.run_once() == 1

    assert [job.status for job in queue.jobs_of(JobKind.CURATE)] == [JobStatus.PARKED]
    assert client.calls == [], "an empty catalog bought a completion"
    assert ledger.calls == [], "a ledger row for a call that was never attempted"


async def test_a_curate_job_that_could_not_reach_the_model_backs_off_and_still_bills() -> None:
    """The other side of the classification, and the control for the case above.

    Without it that case is about "curation fails" rather than about
    `PortDataMalformed`. An endpoint that refused the connection is `PortUnavailable`,
    which
    `JobWorker` backs off rather than parks -- it may well answer on the next
    attempt, unlike an empty catalog. And the ledger still gets its row:
    `llm_calls` is one row per *attempt*, so a call that never got an answer
    is a row with zeroed tokens, `ok = false`, and **the model this deployment
    asked for**. That last field is why this case reads it: on the success
    path the honest value is whatever answered, and this is the only path
    where `settings.llm_model` is the sole truthful answer -- so a wiring that
    defaulted the model, or passed the neighbouring `embedding_model`, is
    green on every case that scripts a response.
    """
    titles = FakeTitleRepository()
    await _candidates(titles, count=POOL_SIZE)
    ledger = FakeLLMCallRepository()
    queue = FakeJobQueue()
    settings = _settings(llm_model="test/asked-for-this-one")
    assert settings.llm_model != settings.embedding_model, "the premise: the two fields differ"
    worker = build_worker(
        _work_for(_pipeline_over_fakes(titles=titles, queue=queue, ledger=ledger)),
        settings,
        provider=None,
        embedder=None,
        client=FakeLLMClient.returning(PortUnavailable("the endpoint refused the connection")),
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )
    await queue.enqueue([JobRequest(kind=JobKind.CURATE, key=str(new_id()), priority=20)])

    assert await worker.run_once() == 1

    assert [job.status for job in queue.jobs_of(JobKind.CURATE)] == [JobStatus.PENDING]
    assert [(call.ok, call.model) for call in ledger.calls] == [(False, "test/asked-for-this-one")]


async def test_the_model_is_loaded_once_across_three_worker_passes() -> None:
    """The model is loaded once per process, never once per worker pass.

    `build_worker` runs once per worker *pass* -- `lanes._run_worker` rebuilds it every
    turn of a loop whose floor is 5.0 s -- so a per-pass model load would have the lane
    spending more time loading than working, forever, with nothing in the logs saying
    so. Three passes, not one: a single pass cannot tell "once" from "per pass".
    Counted through a *loading* embedder rather than read off the source, so the case
    fails against any spelling that builds one here.
    """
    loads: list[int] = []

    class _Loading(FakeEmbedder):
        def __init__(self) -> None:
            super().__init__()
            loads.append(1)

    model = _Loading()
    pipeline = _pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())
    for _ in range(3):
        build_worker(
            _work_for(pipeline),
            _settings(),
            provider=None,
            embedder=model,
            client=None,
            registry=_no_sources(),
            user_id=uuid.uuid4(),
        )

    assert loads == [1], "the model was loaded per worker pass, not per process"


async def test_the_factory_sets_hf_hub_offline_before_importing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warm cache with no network and the flag unset raises a bare `RuntimeError`.

    "Cannot send a request, as the client has been closed", from huggingface_hub
    reusing a closed client on the retry path -- a message naming neither the network
    nor the cache. The flag is also the only setting under which a genuine cache miss
    produces a comprehensible `OSError`. `_load_embedder` is replaced rather than left
    to import a real model: this case is about the environment variable, and nothing
    here downloads a checkpoint or makes a network request.
    """
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.setattr("usher.composition._load_embedder", lambda _: FakeEmbedder())

    built, aclose = await embedder(_settings(embedding_enabled=True))
    try:
        assert os.environ["HF_HUB_OFFLINE"] == "1"
    finally:
        await aclose()
    assert built is not None


async def test_an_operators_own_hf_hub_offline_value_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`setdefault`, not assignment.

    An operator warming the cache for the first time runs one command with
    `HF_HUB_OFFLINE=0`, and a container may set its own; either must survive. Its own
    case because `os.environ[...] = "1"` passes the case above.
    """
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setattr("usher.composition._load_embedder", lambda _: FakeEmbedder())

    _, aclose = await embedder(_settings(embedding_enabled=True, embedding_offline=True))
    await aclose()

    assert os.environ["HF_HUB_OFFLINE"] == "0"


async def test_an_embedder_that_cannot_load_degrades_rather_than_crashing(
    monkeypatch: pytest.MonkeyPatch, warnings: io.StringIO
) -> None:
    """A missing extra, a missing model file, or a cache miss under `HF_HUB_OFFLINE=1`.

    All three are `ImportError`/`OSError` at *build* time in a process whose other three
    lanes are fine. Rules out letting it propagate out of `create_app`'s lifespan, which
    turns
    "the embedding extra is not installed" into a server that will not boot
    -- the degradation-into-outage trade PRD 08 forbids.

    Both arms, because they are different exception hierarchies and catching
    one is the natural half-fix: an absent package raises `ImportError` and a
    cache miss raises `OSError`.
    """
    for failure in (ImportError("no module named fastembed"), OSError("model not in cache")):
        monkeypatch.setattr("usher.composition._load_embedder", _raising(failure), raising=True)

        built, aclose = await embedder(_settings(embedding_enabled=True))
        await aclose()

        assert built is None
    assert "index jobs will not be claimed" in warnings.getvalue()


def _raising(exc: Exception) -> Callable[[Settings], Embedder]:
    def _load(_: Settings) -> Embedder:
        raise exc

    return _load


async def _never_resolves(_: str) -> SourceBinding | None:
    return None


def _work_for(pipeline: Pipeline) -> UnitOfWork:
    """A `UnitOfWork` handing back one already-built pipeline.

    `build_worker` opens a scope per claim and per job, so it takes a factory rather
    than a pipeline. Against fakes there is no session to open and no `AsyncSession` to
    keep two coroutines off, so every scope here is the same object -- which is exactly
    what `tests/integration/test_services_jobs.py` must **not** do, and does not: the
    property that concurrent jobs get *different sessions* is only expressible against a
    real engine, and it is asserted there.
    """

    @asynccontextmanager
    async def _open() -> AsyncIterator[Pipeline]:
        yield pipeline

    return _open


class _ScriptedRegistry(SourceRegistry):
    """A `SourceRegistry` whose resolver is given rather than looked up.

    The real one reads `sources` and `media_items` and then builds an adapter
    through `open_adapter`, which needs a source row, a credential row and a
    factory -- three things none of the cases below are about. Subclassing
    rather than passing a bare callable keeps `build_worker`'s signature
    honest about what it takes: the registry is a process-lifetime resource
    with an adapter cache, and a `Callable` argument would have let a caller
    hand it something rebuilt per job.
    """

    def __init__(self, resolve: Callable[[str], Awaitable[SourceBinding | None]]) -> None:
        super().__init__()
        self._scripted = resolve

    def bound(self, pipeline: Pipeline) -> Callable[[str], Awaitable[SourceBinding | None]]:
        return self._scripted


def _no_sources() -> SourceRegistry:
    """The shipped default deployment's answer: nothing addresses that id."""
    return _ScriptedRegistry(_never_resolves)


async def test_the_pool_and_the_screen_read_one_taste_service() -> None:
    """`Pipeline.taste` and `Pipeline.pool.taste` are wired to the **same object**.

    Two `TasteService` instances over one session are not merely wasteful.
    `centroid()` *writes*: it reads `user_taste`, and on a miss recomputes and
    `put`s -- including the written refusal for a household below
    `_MIN_TITLES`. Two of them in one generation means two reads and up to two
    writes of one row, and the second is computed against a watermark the first
    may already have moved, which is the self-certifying staleness that
    method's own docstring exists to rule out.

    A real `AsyncSession` over a real engine, because the claim is about
    identity in the wiring rather than about a fake: `create_async_engine` does
    not connect, and nothing here issues a statement, so this stays in the unit
    suite where a wiring assertion belongs.
    """
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    try:
        pipeline = build_pipeline(AsyncSession(engine), _settings())

        assert pipeline.pool.taste is pipeline.taste
    finally:
        await engine.dispose()


async def test_a_presence_pass_reads_its_ceiling_and_its_read_bound_from_settings() -> None:
    """`None` reads `sync_max_retract_fraction`, a value is kept, and the bound is the gap's."""
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    try:
        settings = _settings(sync_max_retract_fraction=0.1, push_gap_max_items=7)
        pipeline = build_pipeline(AsyncSession(engine), settings)

        async def close_gap(source: Source, adapter: SourceAdapter) -> None:
            return None

        guarded = build_presence_pass(pipeline, settings, pipeline.events, close_gap=close_gap)
        opened = build_presence_pass(
            pipeline, settings, pipeline.events, close_gap=close_gap, max_retract_fraction=1.0
        )
        assert guarded._max_retract_fraction == 0.1
        assert opened._max_retract_fraction == 1.0
        assert guarded._max_items == 7 and opened._max_items == 7
    finally:
        await engine.dispose()


async def test_a_pipeline_with_no_llm_client_gives_search_nothing_to_expand_with() -> None:
    """The shipped default, at the wiring layer.

    `USHER_LLM_ENABLED` is `false`, so `llm_client` answers `(None, no-op)` and no
    caller has one to pass. What this pins is that the *absence* survives: with no
    `llm=`, `SearchService` holds no expander and every search on every default
    deployment embeds the query exactly as typed. Reaching `_expander` is deliberate --
    a wiring assertion has nothing else to look at, since the behavioural half needs a
    real `PostgresSearchIndex`.
    """
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    try:
        pipeline = build_pipeline(AsyncSession(engine), _settings())

        assert pipeline.search._expander is None
    finally:
        await engine.dispose()


async def test_an_expansion_is_billed_to_the_pipelines_own_ledger_and_model() -> None:
    """Three wirings, and each is a different way for the spend to go missing.

    A ledger that is **not** `pipeline.llm_calls` writes into a repository over
    another session, so the row never reaches the transaction the search
    commits. A commit that is not the session's leaves the row to be rolled
    back when the read closes -- and a search writes nothing else, so there is
    no second write to carry it. And a `model` that is not `settings.llm_model`
    is a `llm_calls.model` disagreeing with the string the client was built
    with, on exactly the path where no response came back to read one from,
    which is the column PRD 10 groups spend by.
    """
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    client = FakeLLMClient()
    try:
        session = AsyncSession(engine)
        pipeline = build_pipeline(session, _expanding(llm_model="wired/asked-1"), llm=client)

        expander = pipeline.search._expander
        assert expander is not None
        assert expander._client is client
        # Through `_spend`, which is where the three of them live now that the ledger
        # rule is `services/llm_ledger.py`'s rather than each spender's. These are
        # still the objects `build_pipeline` is on the hook for wiring.
        assert expander._spend._ledger is pipeline.llm_calls
        assert expander._spend._commit == session.commit
        assert expander._spend._model == "wired/asked-1"
        assert expander._spend._purpose is LLMPurpose.QUERY_EXPANSION
    finally:
        await engine.dispose()


async def test_a_client_is_necessary_and_not_sufficient_for_an_expander() -> None:
    """The second switch, at the wiring layer, for an ordinary deployment.

    `USHER_LLM_ENABLED=true` with `USHER_QUERY_EXPANSION_ENABLED=false` is a household
    that wants curated rows and does not want its searches rewritten -- the default
    rather than an eccentric choice, because expansion degrades retrieval here. The
    distinction this case exists for is that the client is **present**: the case above
    reaches the same `None` through the `llm is None` arm, so it is satisfied by a
    `build_pipeline` that ignores the setting entirely, and only a fixture holding a
    real client can tell the two arms apart.
    """
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    settings = _settings(llm_enabled=True)
    assert settings.query_expansion_enabled is False, "the premise: off even with the LLM on"
    try:
        pipeline = build_pipeline(AsyncSession(engine), settings, llm=FakeLLMClient())

        assert pipeline.search._expander is None
    finally:
        await engine.dispose()


async def test_a_switch_on_with_no_client_to_hand_still_builds_no_expander() -> None:
    """The mirror of the case above, over an ordinary configuration.

    `unit_of_work` -- what `usher.api.lanes` and `usher work` build every unit of work
    through -- calls `build_pipeline` with **no `llm`**, because a lane has no use for a
    completion client. On a deployment with both switches on, that is
    `query_expansion_enabled=True` arriving beside `llm is None`, which is exactly the
    state a `build_pipeline` consulting only the setting would construct a
    `QueryExpansionService(client=None)` for: a service whose first `complete_json` is
    an `AttributeError` inside a search. `mypy` narrows `client` only through the
    `is None` test, so "mypy holds it" is a claim about one tool rather than the wiring.
    """
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    settings = _expanding()
    assert settings.query_expansion_enabled is True, "the premise: the switch really is on"
    try:
        pipeline = build_pipeline(AsyncSession(engine), settings)

        assert pipeline.search._expander is None
    finally:
        await engine.dispose()


async def test_only_the_root_with_no_commit_boundary_commits_the_analytics_row() -> None:
    """PRD 10's `search_queries`, on the three roots that build a `SearchService`.

    The *commit* is the half that decides the shape.
    Three ways for the row to go missing and every one of them is silent: no
    analytics at all, a repository over another session, or a commit belonging
    to some other session -- a search writes nothing else, so nothing carries
    the row.

    `usher search` reaches this directly and through `build_pipeline`, and
    neither of those roots ever commits, so the service does. The request root
    has `get_session` and passes `nothing`: a row that committed itself would
    end the request's transaction and leave the demand promotion after it in a
    second one, which is two WAL flushes per keystroke.
    """
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    try:
        session = AsyncSession(engine)
        for service in (
            build_search_service(session, _settings()),
            build_pipeline(session, _settings()).search,
        ):
            analytics = service._analytics
            assert analytics is not None
            assert isinstance(analytics.queries, PostgresSearchQueryRepository)
            assert analytics.queries._session is session
            assert analytics.commit == session.commit

        state = SimpleNamespace(embedder=None, search_queries=None)
        request = cast("Request", SimpleNamespace(app=SimpleNamespace(state=state)))
        requested = get_search_service(request, session, _settings())._analytics
        assert requested is not None
        assert requested.queries._session is session  # type: ignore[attr-defined]
        assert requested.commit is nothing
    finally:
        await engine.dispose()


def _expanding(**rest: object) -> Settings:
    """The only configuration that buys a rewrite: both switches on.

    A helper rather than a literal pair at each call site because `config.py`
    refuses `query_expansion_enabled` without `llm_enabled`, so the two always
    travel together and a case that set one would fail on validation rather
    than on its own subject.
    """
    return _settings(
        llm_enabled=True,
        query_expansion_enabled=True,
        **rest,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# `run_bootstrap` -- one dispatch, two roots.
# ---------------------------------------------------------------------------


class _JournallingCatalog(FakeBulkCatalogRepository):
    """Records when the load window opens and closes, and when the crosswalk is linked.

    The window's two edges are recorded separately rather than as one entry, because
    "the window wraps both IMDb passes" and "the window wraps each pass" differ only in
    where the closes fall.
    """

    def __init__(self, journal: list[str]) -> None:
        super().__init__()
        self._journal = journal

    def bulk_load_window(self) -> AbstractAsyncContextManager[None]:
        return self._journalled_window()

    @asynccontextmanager
    async def _journalled_window(self) -> AsyncIterator[None]:
        self._journal.append("window-open")
        async with super().bulk_load_window():
            yield
        self._journal.append("window-close")

    async def link_crosswalk(self) -> CrosswalkLinkResult:
        self._journal.append("link-crosswalk")
        return await super().link_crosswalk()


class _JournallingRuns(FakeImportRunRepository):
    """Every dataset this run touched, in the order it touched them.

    The transport in these cases refuses every request, so `BulkDataset.
    revision()` raises `PortUnavailable` and `BootstrapService.
    import_dataset` records a `FAILED` run rather than downloading 335 MiB --
    except for the datasets `_prerequisites_complete` stands in for. A dataset
    that gets as far as `start()` writes more than once, and consecutive repeats
    are collapsed, because this case is about the order of the phases and not
    about how many writes each one makes.
    """

    def __init__(self, journal: list[str]) -> None:
        super().__init__()
        self._journal = journal

    def _note(self, entry: str) -> None:
        if not self._journal or self._journal[-1] != entry:
            self._journal.append(entry)

    async def start(self, dataset: str, revision: str) -> ImportRun:
        self._note(dataset)
        return await super().start(dataset, revision)

    async def save(self, run: ImportRun) -> None:
        self._note(run.dataset)
        await super().save(run)


#: One title, invented, so a phase that refuses an empty catalog will proceed.
#: Every value here is synthetic (`tests/fixtures/README.md`'s rule) and none
#: of them is read by anything below -- the only property under test is that
#: `count_titles()` answers non-zero, which is the whole of what the four
#: `imdb_id`-joining phases guard on.
_A_SEEDED_TITLE = ImdbTitle(
    imdb_id="tt99000101",
    kind=TitleKind.MOVIE,
    name="The Quiet Vacuum",
    original_name=None,
    year=1994,
    end_year=None,
    runtime_minutes=101,
)


def _offline_client(*_: object, **__: object) -> httpx.AsyncClient:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("the bootstrap dispatch reached the network")

    return httpx.AsyncClient(transport=httpx.MockTransport(refuse))


class _Completes(BulkDataset[Any]):
    """A dataset that imports nothing and completes: a finished prerequisite, offline."""

    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def attribution(self) -> str:
        return self._name

    async def revision(self) -> str:
        return "fixture-revision"

    def batches(
        self, *, resume_from: BulkCursor | None = None, revision: str | None = None
    ) -> AsyncIterator[BulkBatch[Any]]:
        return self._one(revision or "fixture-revision")

    async def _one(self, revision: str) -> AsyncIterator[BulkBatch[Any]]:
        yield BulkBatch(rows=(), cursor=BulkCursor(revision=revision, position=1, rows_seen=0))

    async def aclose(self) -> None:
        return None


def _prerequisites_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """IMDb's titles and both TMDb exports complete, and nothing else can.

    Those three are what later phases read, so over a transport that refuses
    everything this is the fixture in which no phase is skipped -- which is what a case
    about the *order* of the whole dispatch needs. Neither writes a title, so the
    catalog-joining phases still refuse an empty catalog in a sentence that names them.
    """
    monkeypatch.setattr(
        usher.composition, "IMDbTitleDataset", lambda *_, **__: _Completes("imdb.title.basics")
    )
    monkeypatch.setattr(
        usher.composition,
        "TMDbIdDataset",
        lambda *_, kind, **__: _Completes(f"tmdb.ids.{kind.value}"),
    )


async def _journal_of_a_full_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    *,
    through_the_worker: bool,
    phase: BootstrapPhase = BootstrapPhase.ALL,
    over_a_populated_catalog: bool = False,
    prerequisites_complete: bool = False,
) -> list[str]:
    """One bootstrap run's datasets and window edges.

    Driven either the way `usher bootstrap` drives it or the way the `bootstrap` job
    handler does, over the same fakes.
    """
    journal: list[str] = []
    catalog = _JournallingCatalog(journal)
    runs = _JournallingRuns(journal)
    settings = _settings(bulk_data_dir=tmp_path)
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    if prerequisites_complete:
        _prerequisites_complete(monkeypatch)
    if over_a_populated_catalog:
        await catalog.upsert_titles([_A_SEEDED_TITLE])

    if not through_the_worker:
        # Byte for byte what `cli._bootstrap` calls, minus the engine it owns
        # and with the report sink pointed at the same journal -- which is
        # what makes the three catalog-dependent phases visible at all, since
        # each of them refuses an empty catalog with a sentence rather than
        # touching a dataset.
        await run_bootstrap(
            catalog,
            runs,
            _nothing,
            settings,
            phase,
            report=journal.append,
            events=NullEventPublisher(),
        )
        return journal

    queue = FakeJobQueue()
    pipeline = _pipeline_over_fakes(titles=FakeTitleRepository(), queue=queue)
    monkeypatch.setattr(usher.composition, "_log_bootstrap_line", journal.append)
    worker = build_worker(
        _work_for(dataclasses.replace(pipeline, bulk=catalog, import_runs=runs)),
        settings,
        provider=None,
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )
    await queue.enqueue(
        [JobRequest(kind=JobKind.BOOTSTRAP, key=phase.value, priority=JobPriority.DEMAND)]
    )
    assert await worker.run_once() == 1, "the premise: the worker claimed the bootstrap job"
    return journal


async def _nothing() -> None:
    return None


def _without_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """One attempt per dataset, for the cases whose transport refuses every request.

    Those cases are about which datasets a phase reaches and in what order; a retry
    of the crosswalk's refused query would add four journal lines and four real
    waits to a case that is not about retrying. Retrying has its own cases.
    """
    monkeypatch.setattr(usher.services.bootstrap, "DEFAULT_RETRY", RetryPolicy(attempts=1))


#: Which phase each journal entry belongs to. The three catalog-dependent
#: phases contribute a refusal *sentence* rather than a dataset name against
#: an empty catalog, which is what makes all six visible in one run.
_PHASE_OF = (
    (BootstrapPhase.IMDB, ("window-", "imdb.title.")),
    (BootstrapPhase.CREDIT_NAMES, ("credit-names", "imdb.credit_names")),
    (BootstrapPhase.ALIASES, ("aliases", "imdb.title.akas")),
    (BootstrapPhase.TMDB_IDS, ("tmdb.ids.",)),
    (BootstrapPhase.CROSSWALK, ("wikidata.crosswalk", "link-crosswalk")),
    (BootstrapPhase.MOVIELENS, ("movielens",)),
)


def _phases_in(journal: list[str]) -> list[BootstrapPhase]:
    """The journal's entries collapsed to the phase each belongs to, in first order.

    An entry nothing claims raises rather than being silently dropped: a mapping that
    fell through would turn a reordered phase into a missing one, which reads as a
    shorter list rather than as a wrong one.
    """
    seen: list[BootstrapPhase] = []
    for entry in journal:
        phase = next(
            (one for one, prefixes in _PHASE_OF if entry.startswith(prefixes)),
            None,
        )
        assert phase is not None, f"no phase claims the journal entry {entry!r}"
        if phase not in seen:
            seen.append(phase)
    return seen


async def test_the_cli_and_the_handler_run_the_same_phase_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The proof is behavioural, not structural.

    The same phases, in the same order, whichever root drove them. Over prerequisites
    that complete, since a failed one would skip the phases that read it.
    """
    through_cli = await _journal_of_a_full_bootstrap(
        monkeypatch, tmp_path, through_the_worker=False, prerequisites_complete=True
    )
    through_worker = await _journal_of_a_full_bootstrap(
        monkeypatch, tmp_path, through_the_worker=True, prerequisites_complete=True
    )

    assert through_cli, "the premise: driving the dispatch records something"
    assert through_worker == through_cli

    window = through_cli.index("window-open"), through_cli.index("window-close")
    inside = through_cli[window[0] + 1 : window[1]]
    assert inside == ["imdb.title.basics", "imdb.title.ratings"]
    assert through_cli.count("window-open") == 1
    assert through_cli.count("window-close") == 1
    # "The ratings file is imported once" is deliberately not asserted here; the
    # reason is this case's own fixture.

    assert through_cli[through_cli.index("wikidata.crosswalk") + 1] == "link-crosswalk"
    assert _phases_in(through_cli) == list(FULL_SEQUENCE)


async def test_every_phase_a_phase_reads_names_the_checkpoints_that_stand_for_it(
    tmp_path: pathlib.Path,
) -> None:
    """`_READS` and `_WRITTEN_BY` are two tables, and the first is read through the second.

    A prerequisite `_READS` names that `_WRITTEN_BY` lacks is a `KeyError` in the middle
    of a bootstrap, at the first phase that reads it -- so every value of one is a key
    of the other. And each checkpoint name is the one the importing dataset writes,
    since a name no dataset uses blocks nothing: no checkpoint by it ever exists.
    """
    prerequisites = {one for reads in _READS.values() for one in reads}
    assert prerequisites, "the premise: some phase reads what another writes"
    assert prerequisites <= set(_WRITTEN_BY)

    async with httpx.AsyncClient() as client:
        importing = {
            BootstrapPhase.IMDB: (IMDbTitleDataset(client, tmp_path, batch_size=1),),
            BootstrapPhase.TMDB_IDS: tuple(
                TMDbIdDataset(client, tmp_path, kind=kind, batch_size=1)
                for kind in (TitleKind.MOVIE, TitleKind.SERIES)
            ),
        }
    assert {
        phase: tuple(one.name for one in datasets) for phase, datasets in importing.items()
    } == dict(_WRITTEN_BY)


def test_every_phase_is_either_a_step_of_the_full_run_or_a_declared_alias() -> None:
    """The partition, asserted rather than maintained.

    `BootstrapPhase` holds steps and aliases, and the dispatch case above can only
    assert the steps. A member added to neither collection is the defect that reads as
    working: the CLI offers it, the parser accepts it, `run_bootstrap` has no arm for
    it, and it silently does nothing. What this cannot see is a member added to
    `PHASE_ALIASES` with no arm in `run_bootstrap`, since an alias legitimately has no
    place in the sequence; that half is covered for `RATINGS` by
    `test_the_ratings_phase_imports_the_ratings_file_and_nothing_else` below.
    """
    assert set(FULL_SEQUENCE) | PHASE_ALIASES == set(BootstrapPhase)
    assert set(FULL_SEQUENCE).isdisjoint(PHASE_ALIASES)
    # The premise: both halves are non-empty, so the equality above is not
    # satisfied by an empty set on either side.
    assert FULL_SEQUENCE and PHASE_ALIASES
    # And the two orders are one order. The three assertions above are about
    # *membership* and cannot see a permutation, so the enum's declaration order and
    # `FULL_SEQUENCE`'s could otherwise drift apart while every case stayed green.
    assert tuple(one for one in BootstrapPhase if one not in PHASE_ALIASES) == FULL_SEQUENCE


@pytest.mark.parametrize("through_the_worker", [False, True])
async def test_the_ratings_phase_imports_the_ratings_file_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, through_the_worker: bool
) -> None:
    """The point of the phase, asserted rather than described."""
    journal = await _journal_of_a_full_bootstrap(
        monkeypatch,
        tmp_path,
        through_the_worker=through_the_worker,
        phase=BootstrapPhase.RATINGS,
        over_a_populated_catalog=True,
    )
    # The refusing transport fails the import, so the dispatch's closing line for it
    # shares the journal; the datasets touched are everything else.
    assert [entry for entry in journal if _RESUME not in entry] == ["imdb.title.ratings"]


async def test_a_full_run_imports_the_ratings_file_exactly_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The forbidden edit, over the only fixture that can see it."""
    journal: list[str] = []
    catalog = _JournallingCatalog(journal)
    runs = _JournallingRuns(journal)
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    _prerequisites_complete(monkeypatch)
    await catalog.upsert_titles([_A_SEEDED_TITLE])

    await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.ALL,
        report=journal.append,
        events=NullEventPublisher(),
    )

    assert "imdb.title.ratings" in journal, "the premise: a full run reaches the ratings file"
    assert journal.count("imdb.title.ratings") == 1, journal


async def test_the_ratings_phase_refuses_an_empty_catalog_before_downloading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The damage lands on a phase other than the one mis-run.

    Which is what makes this the worst outcome available here.
    """

    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"the ratings phase reached the network: {request.url}")

    def refusing_client(*_: object, **__: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(refuse))

    monkeypatch.setattr(usher.composition, "bulk_client", refusing_client)
    catalog = FakeBulkCatalogRepository()
    runs = FakeImportRunRepository()
    printed: list[str] = []

    await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.RATINGS,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert await catalog.count_titles() == 0, "the premise: the catalog under test is empty"
    assert await runs.list_runs() == []
    assert [one for one in printed if "titles is empty" in one and "--phase imdb" in one], printed


async def test_one_client_serves_the_whole_run_and_is_closed_however_it_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """One `httpx.AsyncClient` for seven datasets, closed in a `finally`.

    A client per *phase* would defeat connection reuse across the whole run;
    a client per worker *pass* would be built ~17,280 times a day at the
    lane's 5 s floor, which is the arithmetic `build_worker`'s own docstring
    records for a log line. The `finally` is the other half: the phase that
    raises here is `bulk_load_window` itself, which is the one thing in the
    dispatch outside `import_dataset`'s `except UsherPortError` and therefore
    the only way a bootstrap run ends by raising.
    """
    built: list[httpx.AsyncClient] = []

    def recording(*args: object, **kwargs: object) -> httpx.AsyncClient:
        client = _offline_client()
        built.append(client)
        return client

    monkeypatch.setattr(usher.composition, "bulk_client", recording)
    _without_retries(monkeypatch)
    journal: list[str] = []
    settings = _settings(bulk_data_dir=tmp_path)

    await run_bootstrap(
        _JournallingCatalog(journal),
        _JournallingRuns(journal),
        _nothing,
        settings,
        BootstrapPhase.ALL,
        report=lambda _: None,
        events=NullEventPublisher(),
    )
    assert len(built) == 1
    assert built[0].is_closed

    class _WindowRaises(_JournallingCatalog):
        def bulk_load_window(self) -> AbstractAsyncContextManager[None]:
            raise RuntimeError("the window could not be opened")

    with pytest.raises(RuntimeError, match="the window could not be opened"):
        await run_bootstrap(
            _WindowRaises(journal),
            _JournallingRuns(journal),
            _nothing,
            settings,
            BootstrapPhase.IMDB,
            report=lambda _: None,
            events=NullEventPublisher(),
        )
    assert len(built) == 2
    assert built[1].is_closed


#: `run_bootstrap`'s one line per failed dataset, whose last clause is the command.
_RESUME = "; resume with: usher bootstrap --phase "


def _recording_offline_client(requests: list[str]) -> Callable[..., httpx.AsyncClient]:
    """`_offline_client`, noting the file each refused request asked for."""

    def refuse(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path.rsplit("/", 1)[-1])
        raise httpx.ConnectError("the bootstrap dispatch reached the network")

    return lambda *_, **__: httpx.AsyncClient(transport=httpx.MockTransport(refuse))


def _skip_line(step: str, blockers: str, noun: str, resume: str) -> str:
    return (
        f"{step} skipped: {blockers}, and {step} reads what {noun} write"
        f"{'s' if noun == 'that import' else ''}; resume with: {resume}"
    )


async def test_a_failed_import_skips_every_later_phase_that_reads_what_it_wrote(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """`--phase all` stops what a failure would poison, and runs everything else.

    A phase joining `titles` over a partial IMDb import checkpoints `completed` and
    every later run resumes past the titles it missed -- so a failed `imdb` skips
    `ratings`, `credit-names`, `aliases` and `movielens`, and the crosswalk, whose link
    also stamps `tmdb_ids`' popularity, waits on both TMDb exports as well. `tmdb-ids`
    reads nothing another phase writes, so it still runs.

    Every failure and every skip closes the run in dispatch order -- the order to
    resume them in -- each ending with the commands that continue it.
    """
    requests: list[str] = []
    monkeypatch.setattr(usher.composition, "bulk_client", _recording_offline_client(requests))
    _without_retries(monkeypatch)
    runs = FakeImportRunRepository()
    printed: list[str] = []

    outcome = await run_bootstrap(
        FakeBulkCatalogRepository(),
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.ALL,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert [(one.run.dataset, one.phase) for one in outcome.failed] == [
        ("imdb.title.basics", BootstrapPhase.IMDB),
        ("tmdb.ids.movie", BootstrapPhase.TMDB_IDS),
        ("tmdb.ids.series", BootstrapPhase.TMDB_IDS),
    ]
    basics, movie, series = (one.run for one in outcome.failed)
    assert all(one.status is ImportRunStatus.FAILED for one in (basics, movie, series))
    assert outcome.skipped == (
        SkippedStep(BootstrapPhase.RATINGS, (basics,), (BootstrapPhase.IMDB,)),
        SkippedStep(
            BootstrapPhase.CREDIT_NAMES,
            (basics,),
            (BootstrapPhase.IMDB, BootstrapPhase.CREDIT_NAMES),
        ),
        SkippedStep(
            BootstrapPhase.ALIASES, (basics,), (BootstrapPhase.IMDB, BootstrapPhase.ALIASES)
        ),
        SkippedStep(
            BootstrapPhase.CROSSWALK,
            (basics, movie, series),
            (BootstrapPhase.IMDB, BootstrapPhase.TMDB_IDS, BootstrapPhase.CROSSWALK),
        ),
        SkippedStep(
            BootstrapPhase.MOVIELENS,
            (basics,),
            (BootstrapPhase.IMDB, BootstrapPhase.MOVIELENS),
        ),
    )
    # A skipped phase asked the network nothing and started no checkpoint.
    assert requests[0] == "title.basics.tsv.gz"
    assert {one.split("_ids_", 1)[0] for one in requests[1:]} == {"movie", "tv_series"}, requests
    assert sorted(run.dataset for run in await runs.list_runs()) == [
        "imdb.title.basics",
        "tmdb.ids.movie",
        "tmdb.ids.series",
    ]

    imdb, then = "usher bootstrap --phase imdb", ", then usher bootstrap --phase "
    closing = [line for line in printed if _RESUME in line]
    assert closing == [
        f"imdb.title.basics failed at position 0: {basics.error}; resume with: {imdb}",
        _skip_line("ratings", "imdb.title.basics is failed at position 0", "that import", imdb),
        _skip_line(
            "credit-names",
            "imdb.title.basics is failed at position 0",
            "that import",
            f"{imdb}{then}credit-names",
        ),
        _skip_line(
            "aliases",
            "imdb.title.basics is failed at position 0",
            "that import",
            f"{imdb}{then}aliases",
        ),
        f"tmdb.ids.movie failed at position 0: {movie.error}"
        "; resume with: usher bootstrap --phase tmdb-ids",
        f"tmdb.ids.series failed at position 0: {series.error}"
        "; resume with: usher bootstrap --phase tmdb-ids",
        _skip_line(
            "crosswalk",
            "imdb.title.basics is failed at position 0, tmdb.ids.movie is failed at "
            "position 0, tmdb.ids.series is failed at position 0",
            "those imports",
            f"{imdb}{then}tmdb-ids{then}crosswalk",
        ),
        _skip_line(
            "movielens",
            "imdb.title.basics is failed at position 0",
            "that import",
            f"{imdb}{then}movielens",
        ),
    ]
    # The closing lines are the report's last, after every phase has spoken.
    assert printed[-len(closing) :] == closing


#: The dataset each catalog-reading phase imports, which is how a case tells that it ran.
_DATASET_OF = {
    BootstrapPhase.RATINGS: "imdb.title.ratings",
    BootstrapPhase.CREDIT_NAMES: "imdb.credit_names",
    BootstrapPhase.ALIASES: "imdb.title.akas",
    BootstrapPhase.CROSSWALK: "wikidata.crosswalk",
    BootstrapPhase.MOVIELENS: "movielens.genome",
}


async def _checkpoint(
    runs: FakeImportRunRepository, dataset: str, status: ImportRunStatus, position: int
) -> ImportRun:
    """An earlier run's checkpoint, whose hold that run gave back as it ended."""
    started = await runs.start(dataset, "an-earlier-revision")
    stored = started.evolve(
        status=status,
        position=position,
        error="an earlier run's failure" if status is ImportRunStatus.FAILED else None,
    )
    await runs.save(stored)
    await runs.release(dataset)
    return stored


def _network_is_an_error(*_: object, **__: object) -> httpx.AsyncClient:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a skipped phase reached the network: {request.url}")

    return httpx.AsyncClient(transport=httpx.MockTransport(refuse))


@pytest.mark.parametrize("status", [ImportRunStatus.FAILED, ImportRunStatus.RUNNING])
@pytest.mark.parametrize("step", list(_DATASET_OF))
async def test_one_phase_refuses_to_run_over_an_unfinished_imdb_import(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    step: BootstrapPhase,
    status: ImportRunStatus,
) -> None:
    """The same guard when the failure was an earlier run's, not this one's.

    `--phase crosswalk` after a failed `--phase imdb` would link only the titles that
    landed; `credit-names` would checkpoint `completed` over them. The catalog is not
    empty, so the empty-catalog refusal cannot see it. `running` is a killed import or
    another process mid-load: the same partial catalog.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _network_is_an_error)
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    basics = await _checkpoint(runs, "imdb.title.basics", status, 500)
    printed: list[str] = []

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        step,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert await catalog.count_titles() == 1, "the premise: the catalog is not empty"
    resume = (
        (BootstrapPhase.IMDB,) if step is BootstrapPhase.RATINGS else (BootstrapPhase.IMDB, step)
    )
    assert outcome.failed == ()
    assert outcome.skipped == (SkippedStep(step, (basics,), resume),)
    assert printed == [
        _skip_line(
            step.value,
            f"imdb.title.basics is {status.value} at position 500",
            "that import",
            ", then ".join(f"usher bootstrap --phase {one.value}" for one in resume),
        )
    ]
    assert await runs.list_runs() == [basics], "nothing else was started"


@pytest.mark.parametrize("basics_status", [ImportRunStatus.COMPLETED, None])
@pytest.mark.parametrize("step", list(_DATASET_OF))
async def test_a_finished_or_absent_imdb_import_blocks_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    step: BootstrapPhase,
    basics_status: ImportRunStatus | None,
) -> None:
    """The case above, one checkpoint state over: the phase runs.

    Absent too: a catalog a source sync filled has no IMDb checkpoint, and nothing in it
    is partial. Each phase then fails at its own first request -- recorded, not raised,
    `movielens` included -- which is how this case knows it ran.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    if basics_status is not None:
        await _checkpoint(runs, "imdb.title.basics", basics_status, 500)

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        step,
        report=lambda _: None,
        events=NullEventPublisher(),
    )

    assert outcome.skipped == ()
    assert [(one.run.dataset, one.phase) for one in outcome.failed] == [(_DATASET_OF[step], step)]


async def test_the_crosswalk_also_waits_on_the_tmdb_exports_and_nothing_else_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The link stamps `tmdb_ids`' popularity onto each title it links, once.

    A title linked while the export is partial keeps a `NULL` popularity, and every
    later link passes over it (`WHERE t.tmdb_id IS NULL`). No other phase reads
    `tmdb_ids`, so the same checkpoint must not stop `credit-names`.
    """
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    await _checkpoint(runs, "imdb.title.basics", ImportRunStatus.COMPLETED, 9)
    series = await _checkpoint(runs, "tmdb.ids.series", ImportRunStatus.FAILED, 3)
    printed: list[str] = []
    monkeypatch.setattr(usher.composition, "bulk_client", _network_is_an_error)

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.CROSSWALK,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert outcome.skipped == (
        SkippedStep(
            BootstrapPhase.CROSSWALK,
            (series,),
            (BootstrapPhase.TMDB_IDS, BootstrapPhase.CROSSWALK),
        ),
    )
    assert printed == [
        _skip_line(
            "crosswalk",
            "tmdb.ids.series is failed at position 3",
            "that import",
            "usher bootstrap --phase tmdb-ids, then usher bootstrap --phase crosswalk",
        )
    ]

    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    names = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.CREDIT_NAMES,
        report=lambda _: None,
        events=NullEventPublisher(),
    )
    assert names.skipped == ()
    assert [one.run.dataset for one in names.failed] == ["imdb.credit_names"]


async def test_the_ratings_alias_resumes_as_itself(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """`--phase ratings` failing must not tell the operator to run `--phase imdb`.

    That is 214 MiB and a rewrite of every name and year -- the cost the alias exists
    to avoid -- for a dataset `ratings` resumes on its own.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    printed: list[str] = []

    outcome = await run_bootstrap(
        catalog,
        FakeImportRunRepository(),
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.RATINGS,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert [(one.run.dataset, one.phase) for one in outcome.failed] == [
        ("imdb.title.ratings", BootstrapPhase.RATINGS)
    ]
    assert printed[-1].endswith(f"{_RESUME}ratings")


@pytest.mark.parametrize("phase", [BootstrapPhase.IMDB, BootstrapPhase.ALL])
async def test_a_failed_ratings_file_resumes_as_ratings_whichever_phase_imported_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, phase: BootstrapPhase
) -> None:
    """Under `--phase imdb` or `all` too, once the titles themselves are complete.

    Settled as `imdb`, its resume line said `--phase imdb`: 214 MiB and a rewrite of
    every name and year, for an 8 MiB file the alias re-imports alone.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    _prerequisites_complete(monkeypatch)
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    printed: list[str] = []

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        phase,
        report=printed.append,
        events=NullEventPublisher(),
    )

    basics = await runs.get("imdb.title.basics")
    assert basics is not None and basics.status is ImportRunStatus.COMPLETED, "the premise"
    ratings = [one for one in outcome.failed if one.run.dataset == "imdb.title.ratings"]
    assert [one.phase for one in ratings] == [BootstrapPhase.RATINGS]
    assert [line for line in printed if line.startswith("imdb.title.ratings failed")] == [
        f"imdb.title.ratings failed at position 0: {ratings[0].run.error}{_RESUME}ratings"
    ]


async def test_a_revision_blip_over_a_completed_import_fails_the_run_and_blocks_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """IMDb's `HEAD` unreachable on a re-run of `--phase imdb`, over imports that finished.

    Nothing was written, so both checkpoints stay `COMPLETED` with the error beside
    them, and the command still fails -- it did not refresh what it was asked to. A
    later `--phase credit-names` then runs rather than being skipped; downgraded to
    `FAILED`, it was skipped until 214 MiB had been imported again.
    """
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    basics = await _checkpoint(runs, "imdb.title.basics", ImportRunStatus.COMPLETED, 12_345)
    ratings = await _checkpoint(runs, "imdb.title.ratings", ImportRunStatus.COMPLETED, 99)
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    printed: list[str] = []

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.IMDB,
        report=printed.append,
        events=NullEventPublisher(),
    )

    stood: list[ImportRun] = []
    for one in (basics, ratings):
        stored = await runs.get(one.dataset)
        assert stored is not None
        stood.append(stored)
    assert [(one.status, one.position) for one in stood] == [
        (ImportRunStatus.COMPLETED, 12_345),
        (ImportRunStatus.COMPLETED, 99),
    ]
    assert [one.error for one in stood] == [
        f"HEAD https://datasets.imdbws.com/{name} failed: ConnectError "
        "(gave up after 1 attempt over 0s)"
        for name in ("title.basics.tsv.gz", "title.ratings.tsv.gz")
    ]
    assert outcome.failed == (
        FailedImport(BootstrapPhase.IMDB, stood[0]),
        FailedImport(BootstrapPhase.RATINGS, stood[1]),
    )
    assert outcome.skipped == ()
    assert printed == [
        f"{one.dataset} failed, and its completed import at position {one.position} "
        f"stands: {one.error}{_RESUME}{phase}"
        for one, phase in zip(stood, ("imdb", "ratings"), strict=True)
    ]

    later = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.CREDIT_NAMES,
        report=lambda _: None,
        events=NullEventPublisher(),
    )
    assert later.skipped == ()
    assert [one.run.dataset for one in later.failed] == ["imdb.credit_names"]


@pytest.mark.parametrize(
    ("step", "resume"),
    [
        (BootstrapPhase.RATINGS, "usher bootstrap --phase imdb"),
        (
            BootstrapPhase.CREDIT_NAMES,
            "usher bootstrap --phase imdb, then usher bootstrap --phase credit-names",
        ),
        (
            BootstrapPhase.ALIASES,
            "usher bootstrap --phase imdb, then usher bootstrap --phase aliases",
        ),
        (
            BootstrapPhase.MOVIELENS,
            "usher bootstrap --phase imdb, then usher bootstrap --phase movielens",
        ),
    ],
)
async def test_a_phase_refusing_an_empty_catalog_leaves_the_run_unfinished(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, step: BootstrapPhase, resume: str
) -> None:
    """It imported nothing, so the command did not do what it was asked.

    On a fresh database each of these printed its refusal and exited 0, and a cron
    reading the exit status saw a bootstrap that had worked. The refusal now closes the
    run like a skip, with the commands that fill the catalog and then run the phase.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _network_is_an_error)
    runs = FakeImportRunRepository()
    printed: list[str] = []

    outcome = await run_bootstrap(
        FakeBulkCatalogRepository(),
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        step,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert (outcome.failed, outcome.skipped) == ((), ())
    assert [one.phase for one in outcome.refused] == [step]
    assert not outcome.succeeded
    assert printed[-1] == (
        f"{step.value} refused: titles is empty, and {step.value} joins against it"
        f"; resume with: {resume}"
    )
    assert await runs.list_runs() == [], "a refusal starts no checkpoint"


async def test_an_import_another_process_holds_is_left_to_it_whatever_its_row_says(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The holder's row carries its own error, and this run neither owns nor failed it.

    Read as this run's failure, the concede printed the holder's error as its own and
    said the dataset failed. It is unfinished all the same -- this run did not import
    it -- so the command exits 1 and says to resume once the holder ends.
    """
    catalog = FakeBulkCatalogRepository()
    runs = FakeImportRunRepository()
    holder = FakeImportRunRepository(shares=runs)
    started = await holder.start("tmdb.ids.movie", "fixture-revision")
    held = started.evolve(error="the holder's own retry, still going")
    await holder.save(held)
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _prerequisites_complete(monkeypatch)
    printed: list[str] = []

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.TMDB_IDS,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert await runs.get("tmdb.ids.movie") == held, "the holder's row, untouched"
    series = await runs.get(f"tmdb.ids.{TitleKind.SERIES.value}")
    assert series is not None and series.status is ImportRunStatus.COMPLETED
    assert outcome.unfinished == (ConcededImport(BootstrapPhase.TMDB_IDS, held),)
    assert printed == [_left_alone_line("tmdb.ids.movie", BootstrapPhase.TMDB_IDS)]


def _left_alone_line(dataset: str, phase: BootstrapPhase) -> str:
    return (
        f"{dataset} was left alone: another process is importing it or running a phase "
        f"that reads it; once that process ends, resume with: usher bootstrap --phase "
        f"{phase.value}"
    )


def _held_skip_line(step: BootstrapPhase) -> str:
    return (
        f"{step.value} skipped: imdb.title.basics is being imported by another process, "
        f"and {step.value} reads what that import writes; once that process ends, resume "
        f"with: usher bootstrap --phase {step.value}"
    )


@pytest.mark.parametrize("row", [ImportRunStatus.COMPLETED, None], ids=["refresh", "first"])
@pytest.mark.parametrize("step", list(_DATASET_OF))
async def test_a_dataset_another_process_is_importing_blocks_every_phase_that_reads_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    step: BootstrapPhase,
    row: ImportRunStatus | None,
) -> None:
    """Whatever its row says: a refresh reads `completed` until its first batch lands.

    Read by status alone, `--phase credit-names` joined `titles` while a worker's `imdb`
    refresh was upserting them. The hold is what says an import is live, so a held
    prerequisite is unfinished -- and a first import not yet committed has no row at all.
    Released, it blocks nothing again.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _network_is_an_error)
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    holder = FakeImportRunRepository(shares=runs)
    if row is not None:
        await _checkpoint(holder, "imdb.title.basics", row, 9)
    await holder.hold("imdb.title.basics")
    before = await runs.list_runs()
    printed: list[str] = []

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        step,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert outcome.skipped == (SkippedStep(step, (), (step,), ("imdb.title.basics",)),)
    assert outcome.unfinished == outcome.skipped
    assert printed == [_held_skip_line(step)]
    assert await runs.list_runs() == before, "nothing was started"

    await holder.release("imdb.title.basics")
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    after = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        step,
        report=lambda _: None,
        events=NullEventPublisher(),
    )
    assert after.skipped == ()
    assert [one.run.dataset for one in after.failed] == [_DATASET_OF[step]]


async def test_a_failure_meeting_a_dataset_another_process_holds_writes_nothing_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """This run's `HEAD` fails while another process is importing the same dataset.

    The failure was written onto the holder's row, and the line told the operator to
    resume a dataset that was being imported. Only a holder writes a row: this run is
    refused the hold, writes nothing, and its line says another process has it.
    """
    catalog = FakeBulkCatalogRepository()
    runs = FakeImportRunRepository()
    holder = FakeImportRunRepository(shares=runs)
    live = await _checkpoint(holder, "imdb.title.basics", ImportRunStatus.RUNNING, 40)
    await holder.hold("imdb.title.basics")
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    printed: list[str] = []

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.IMDB,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert await runs.get("imdb.title.basics") == live, "the holder's row, untouched"
    assert outcome.unfinished == (
        ConcededImport(BootstrapPhase.IMDB, live),
        SkippedStep(BootstrapPhase.RATINGS, (), (BootstrapPhase.RATINGS,), ("imdb.title.basics",)),
    )
    assert printed == [
        _left_alone_line("imdb.title.basics", BootstrapPhase.IMDB),
        _held_skip_line(BootstrapPhase.RATINGS),
    ]


#: Where each catalog-reading phase builds its dataset, for a case to replace it.
_BUILT_BY = {
    BootstrapPhase.RATINGS: "IMDbRatingDataset",
    BootstrapPhase.CREDIT_NAMES: "IMDbCreditNamesDataset",
    BootstrapPhase.ALIASES: "IMDbAkaDataset",
    BootstrapPhase.CROSSWALK: "WikidataCrosswalkDataset",
    BootstrapPhase.MOVIELENS: "MovieLensGenomeDataset",
}


async def _nothing_else() -> None:
    return None


class _Probe(BulkDataset[Any]):
    """A catalog-reading phase's dataset, offline, running `during` as its fetch begins.

    It then completes -- after one empty batch at position 1 when `batch` is set -- and
    names the vocabulary a `movielens` run loads.
    """

    def __init__(
        self,
        name: str,
        during: Callable[[], Awaitable[None]] = _nothing_else,
        *,
        batch: bool = False,
    ) -> None:
        self._name, self._during, self._batch = name, during, batch

    @property
    def name(self) -> str:
        return self._name

    @property
    def attribution(self) -> str:
        return "synthetic, never redistributed"

    async def revision(self) -> str:
        return "R2"

    def batches(
        self, *, resume_from: BulkCursor | None = None, revision: str | None = None
    ) -> AsyncIterator[BulkBatch[Any]]:
        return self._fetch()

    async def _fetch(self) -> AsyncIterator[BulkBatch[Any]]:
        await self._during()
        if self._batch:
            yield BulkBatch(rows=(), cursor=BulkCursor(revision="R2", position=1, rows_seen=0))

    async def tag_vocabulary(self, revision: str) -> tuple[GenomeTag, ...]:
        return _vocabulary_of(revision)

    async def aclose(self) -> None:
        return None


def _probing(monkeypatch: pytest.MonkeyPatch, step: BootstrapPhase, probe: _Probe) -> None:
    monkeypatch.setattr(usher.composition, "bulk_client", _network_is_an_error)
    monkeypatch.setattr(usher.composition, _BUILT_BY[step], lambda *_, **__: probe)


def _reads_of(step: BootstrapPhase) -> list[str]:
    return [dataset for prerequisite in _READS[step] for dataset in _WRITTEN_BY[prerequisite]]


@pytest.mark.parametrize("step", list(_DATASET_OF))
async def test_a_phase_holds_what_it_reads_until_it_ends_so_no_import_of_it_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, step: BootstrapPhase
) -> None:
    """Checked once as the phase began, an import started a moment later went unseen.

    The phase then joined `titles` while that import rewrote them. Each dataset the phase
    reads is now held shared from before it is checked until the phase ends: an import
    of it tried from another process mid-phase is refused, and taken once the phase ends.
    """
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    rival = FakeImportRunRepository(shares=runs)
    read = _reads_of(step)
    refused: list[str] = []
    live: list[bool] = []

    async def import_elsewhere() -> None:
        live.append(not await rival.hold_for_reading(_DATASET_OF[step]))
        await rival.release_reads()
        for dataset in read:
            try:
                await rival.hold(dataset)
            except RepositoryConflict:
                refused.append(dataset)
            else:
                await rival.release(dataset)

    _probing(monkeypatch, step, _Probe(_DATASET_OF[step], import_elsewhere))

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        step,
        report=lambda _: None,
        events=NullEventPublisher(),
    )

    assert outcome.succeeded, outcome
    assert live == [True], "the premise: the attempt was made inside the phase's own import"
    assert refused == read
    for dataset in read:
        await rival.hold(dataset)


@pytest.mark.parametrize("ending", ["completed", "failed", "skipped", "raised", "cancelled"])
async def test_every_way_a_phase_ends_gives_back_what_it_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, ending: str
) -> None:
    """A read left behind refuses every later import of the dataset, in any process.

    The Postgres arm keeps it on a checked-out connection, so it outlives the run for as
    long as the connection does.
    """
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    started = asyncio.Event()
    during: list[frozenset[str]] = []

    async def fetch() -> None:
        during.append(runs.reading)
        if ending == "raised":
            raise RuntimeError("a bug in a writer")
        if ending == "cancelled":
            started.set()
            await asyncio.Event().wait()

    if ending == "failed":
        monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
        _without_retries(monkeypatch)
    else:
        _probing(monkeypatch, BootstrapPhase.CREDIT_NAMES, _Probe("imdb.credit_names", fetch))
    if ending == "skipped":
        await _checkpoint(runs, "imdb.title.basics", ImportRunStatus.FAILED, 7)
    task = asyncio.create_task(
        run_bootstrap(
            catalog,
            runs,
            _nothing,
            _settings(bulk_data_dir=tmp_path),
            BootstrapPhase.CREDIT_NAMES,
            report=lambda _: None,
            events=NullEventPublisher(),
        )
    )

    if ending == "cancelled":
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
    if ending in ("raised", "cancelled"):
        with pytest.raises(RuntimeError if ending == "raised" else asyncio.CancelledError):
            await task
    else:
        outcome = await task
        assert [type(one).__name__ for one in outcome.unfinished] == {
            "completed": [],
            "failed": ["FailedImport"],
            "skipped": ["SkippedStep"],
        }[ending], "the premise: the phase ended the way this case is about"

    if ending not in ("failed", "skipped"):
        assert during == [frozenset({"imdb.title.basics"})], "the premise: it was read"
    assert runs.reading == frozenset()
    await FakeImportRunRepository(shares=runs).hold("imdb.title.basics")


async def test_under_phase_all_no_import_meets_a_read_of_the_runs_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A phase's reads are its own and end with it, so no later step of the run meets them.

    Taken for the whole run, they refuse the run's own imports: `imdb` concedes to the
    read `ratings` takes beside it, and `tmdb-ids` to the crosswalk's.
    """
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()
    _prerequisites_complete(monkeypatch)
    for step, dataset in _DATASET_OF.items():
        _probing(monkeypatch, step, _Probe(dataset))

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.ALL,
        report=lambda _: None,
        events=NullEventPublisher(),
    )

    assert outcome.unfinished == ()
    assert sorted((run.dataset, run.status) for run in await runs.list_runs()) == sorted(
        (dataset, ImportRunStatus.COMPLETED)
        for dataset in (
            "imdb.title.basics",
            "tmdb.ids.movie",
            "tmdb.ids.series",
            *_DATASET_OF.values(),
        )
    )
    assert runs.reading == frozenset()


async def test_an_import_meeting_a_phase_that_reads_it_elsewhere_is_left_alone_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The reader is joining against that dataset, so importing it now is the race.

    It is not being imported, so the line must not say it is.
    """
    runs = FakeImportRunRepository()
    reader = FakeImportRunRepository(shares=runs)
    assert await reader.hold_for_reading("tmdb.ids.movie") is True
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _prerequisites_complete(monkeypatch)
    printed: list[str] = []

    outcome = await run_bootstrap(
        FakeBulkCatalogRepository(),
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.TMDB_IDS,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert [(type(one), one.run.dataset) for one in outcome.conceded] == [
        (ConcededImport, "tmdb.ids.movie")
    ]
    assert outcome.unfinished == outcome.conceded
    assert await runs.get("tmdb.ids.movie") is None, "nothing was written"
    assert printed == [_left_alone_line("tmdb.ids.movie", BootstrapPhase.TMDB_IDS)]


async def test_a_phase_whose_read_is_lost_mid_import_stops_before_its_next_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The connection its reads live on ended, and the phase went on joining regardless.

    Against titles any process could by then be importing. The beat before a write
    confirms the reads beside the hold, so the batch is never written.
    """
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    runs = FakeImportRunRepository()

    async def lose() -> None:
        runs.lose_reads()

    _probing(
        monkeypatch,
        BootstrapPhase.CREDIT_NAMES,
        _Probe("imdb.credit_names", lose, batch=True),
    )

    outcome = await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.CREDIT_NAMES,
        report=lambda _: None,
        events=NullEventPublisher(),
    )

    stored = await runs.get("imdb.credit_names")
    assert stored is not None
    assert outcome.failed == (FailedImport(BootstrapPhase.CREDIT_NAMES, stored),)
    assert (stored.status, stored.position, stored.error) == (
        ImportRunStatus.FAILED,
        0,
        "lost the shared hold on imdb.title.basics, which this reads",
    )
    assert runs.reading == frozenset()


class _Genome(BulkDataset[Any]):
    """`movielens.genome` at `R2`, offline; the fetch and the vocabulary are scripted.

    `fetch` fails the first fetch with that error, or with none the drain yields nothing
    and completes. `vocabulary` likewise fails `tag_vocabulary`. `watch` asks, while the
    vocabulary loads, to read the dataset: refused, somebody holds it.
    """

    def __init__(
        self,
        *,
        fetch: UsherPortError | None = None,
        vocabulary: UsherPortError | None = None,
        watch: FakeImportRunRepository | None = None,
    ) -> None:
        self._fetch, self._vocabulary, self._watch = fetch, vocabulary, watch
        self.asked: list[str] = []
        self.held_while_loading: list[bool] = []

    @property
    def name(self) -> str:
        return "movielens.genome"

    @property
    def attribution(self) -> str:
        return "synthetic, never redistributed"

    async def revision(self) -> str:
        return "R2"

    def batches(
        self, *, resume_from: BulkCursor | None = None, revision: str | None = None
    ) -> AsyncIterator[BulkBatch[Any]]:
        return self._none()

    async def _none(self) -> AsyncIterator[BulkBatch[Any]]:
        if self._fetch is not None:
            raise self._fetch
        for _ in ():
            yield BulkBatch(rows=(), cursor=BulkCursor(revision="R2", position=0, rows_seen=0))

    async def tag_vocabulary(self, revision: str) -> tuple[GenomeTag, ...]:
        self.asked.append(revision)
        if self._watch is not None:
            self.held_while_loading.append(not await self._watch.hold_for_reading(self.name))
            await self._watch.release_reads()
        if self._vocabulary is not None:
            raise self._vocabulary
        return _vocabulary_of(revision)

    async def aclose(self) -> None:
        return None


def _vocabulary_of(revision: str) -> tuple[GenomeTag, ...]:
    return tuple(
        GenomeTag(tag_id=n, tag=f"{revision} tag {n}") for n in range(1, GENOME_TAG_COUNT + 1)
    )


async def _genome_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    dataset: _Genome,
    catalog: FakeBulkCatalogRepository,
    runs: FakeImportRunRepository,
    printed: list[str],
) -> BootstrapOutcome:
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    monkeypatch.setattr(usher.composition, "MovieLensGenomeDataset", lambda *_, **__: dataset)
    _without_retries(monkeypatch)
    return await run_bootstrap(
        catalog,
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.MOVIELENS,
        report=printed.append,
        events=NullEventPublisher(),
    )


async def _a_genome_at_r1(runs: FakeImportRunRepository) -> FakeBulkCatalogRepository:
    """A catalog whose vectors and vocabulary are `R1`'s, and the checkpoint that says so."""
    catalog = FakeBulkCatalogRepository()
    await catalog.upsert_titles([_A_SEEDED_TITLE])
    await catalog.replace_genome_tags(_vocabulary_of("R1"), revision="R1")
    await runs.save(
        ImportRun(
            dataset="movielens.genome",
            revision="R1",
            status=ImportRunStatus.COMPLETED,
            position=2,
        )
    )
    return catalog


@pytest.mark.parametrize(
    "error",
    [
        PortDataMalformed("a malformed run in R2's scores"),
        PortUnavailable("GET ml-latest.zip failed: ConnectTimeout"),
    ],
    ids=["malformed", "download-never-lands"],
)
async def test_a_movielens_refresh_that_landed_no_batch_keeps_the_vocabulary_it_had(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, error: UsherPortError
) -> None:
    """The refresh stands `completed` at `R1`, and so must `R1`'s vocabulary.

    Read off the returned status, the phase loaded `R2`'s vocabulary over `R1`'s vectors
    and the verdict read `mismatched`; with the download down, loading it downloaded the
    archive again, outside the hold, and its second failure raised out of the run.
    """
    runs = FakeImportRunRepository()
    catalog = await _a_genome_at_r1(runs)
    dataset = _Genome(fetch=error, vocabulary=error)
    printed: list[str] = []

    outcome = await _genome_run(monkeypatch, tmp_path, dataset, catalog, runs, printed)

    stored = await runs.get("movielens.genome")
    assert stored is not None
    assert (stored.status, stored.revision) == (ImportRunStatus.COMPLETED, "R1"), "the premise"
    assert [one.run for one in outcome.failed] == [stored]
    assert dataset.asked == [], "a vocabulary was loaded for a run that did not complete"
    assert {revision for _, _, revision in catalog.genome_tags()} == {"R1"}


async def test_a_movielens_import_another_process_holds_loads_no_vocabulary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The holder's row reads `completed` at the very revision this run resolved.

    So the returned status could not tell a concede from a completion, and this run
    loaded a vocabulary beside the holder's own writes.
    """
    runs = FakeImportRunRepository()
    catalog = await _a_genome_at_r1(runs)
    holder = FakeImportRunRepository(shares=runs)
    stored = await runs.get("movielens.genome")
    assert stored is not None
    held = stored.evolve(revision="R2")
    await holder.save(held)
    await holder.hold("movielens.genome")
    dataset = _Genome()
    printed: list[str] = []

    outcome = await _genome_run(monkeypatch, tmp_path, dataset, catalog, runs, printed)

    assert outcome.unfinished == (ConcededImport(BootstrapPhase.MOVIELENS, held),)
    assert dataset.asked == []
    assert {revision for _, _, revision in catalog.genome_tags()} == {"R1"}


async def test_the_vocabulary_is_loaded_under_the_hold_by_the_run_that_completed_the_vectors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Loaded after the hold was given back, it raced whichever process took it next."""
    runs = FakeImportRunRepository()
    catalog = await _a_genome_at_r1(runs)
    dataset = _Genome(watch=FakeImportRunRepository(shares=runs))
    printed: list[str] = []

    outcome = await _genome_run(monkeypatch, tmp_path, dataset, catalog, runs, printed)

    assert outcome.succeeded, outcome
    assert dataset.asked == ["R2"]
    assert dataset.held_while_loading == [True]
    assert {revision for _, _, revision in catalog.genome_tags()} == {"R2"}


async def test_a_vocabulary_that_fails_after_the_vectors_completed_is_recorded_not_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Every other failure of the phase is recorded; this one raised out of the whole run."""
    runs = FakeImportRunRepository()
    catalog = await _a_genome_at_r1(runs)
    dataset = _Genome(vocabulary=PortDataMalformed("genome-tags.csv names 1127 tags"))
    printed: list[str] = []

    outcome = await _genome_run(monkeypatch, tmp_path, dataset, catalog, runs, printed)

    stored = await runs.get("movielens.genome")
    assert stored is not None
    assert (stored.status, stored.revision, stored.error) == (
        ImportRunStatus.COMPLETED,
        "R2",
        "genome-tags.csv names 1127 tags",
    )
    assert outcome.failed == (FailedImport(BootstrapPhase.MOVIELENS, stored),)
    assert printed[-1] == (
        "movielens.genome failed, and its completed import at position 0 stands: "
        "genome-tags.csv names 1127 tags; resume with: usher bootstrap --phase movielens"
    )


class _WindowFailsToClose(FakeBulkCatalogRepository):
    """A load window whose index rebuild raises on the way out."""

    def bulk_load_window(self) -> AbstractAsyncContextManager[None]:
        return self._failing()

    @asynccontextmanager
    async def _failing(self) -> AsyncIterator[None]:
        yield
        raise RuntimeError("the index rebuild failed")


async def test_failures_and_skips_are_still_reported_when_the_run_then_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A raise after a failure must not swallow the lines saying what to resume.

    The window closes after both IMDb passes, so a rebuild that raises there does so
    after `imdb.title.basics` has failed and `ratings` has been skipped.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    _without_retries(monkeypatch)
    printed: list[str] = []

    with pytest.raises(RuntimeError, match="the index rebuild failed"):
        await run_bootstrap(
            _WindowFailsToClose(),
            FakeImportRunRepository(),
            _nothing,
            _settings(bulk_data_dir=tmp_path),
            BootstrapPhase.IMDB,
            report=printed.append,
            events=NullEventPublisher(),
        )

    assert [line.split(" ", 1)[0] for line in printed] == ["imdb.title.basics", "ratings"]
    assert all(_RESUME in line for line in printed), printed


async def test_a_retry_inside_the_dispatch_reaches_the_report_sink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """`run_bootstrap` hands its own sink to the service, so a retry prints where the run does.

    WDQS answers the first query with its query-timeout 504 and every later one with
    an empty page: one retry, then a completed crosswalk and nothing returned.
    """
    answered: list[int] = []

    def wdqs(request: httpx.Request) -> httpx.Response:
        answered.append(len(answered))
        if len(answered) == 1:
            return httpx.Response(504, text="upstream request timeout")
        return httpx.Response(200, json={"results": {"bindings": []}})

    monkeypatch.setattr(
        usher.composition,
        "bulk_client",
        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(wdqs)),
    )
    monkeypatch.setattr(
        usher.services.bootstrap, "DEFAULT_RETRY", RetryPolicy(first_delay=0.0, max_delay=0.0)
    )
    runs = FakeImportRunRepository()
    printed: list[str] = []

    outcome = await run_bootstrap(
        FakeBulkCatalogRepository(),
        runs,
        _nothing,
        _settings(bulk_data_dir=tmp_path),
        BootstrapPhase.CROSSWALK,
        report=printed.append,
        events=NullEventPublisher(),
    )

    assert (outcome.failed, outcome.skipped) == ((), ())
    stored = await runs.get("wikidata.crosswalk")
    assert stored is not None and stored.status is ImportRunStatus.COMPLETED
    assert printed == [
        "wikidata.crosswalk: attempt 1 of 5 failed at position 0: "
        "WDQS returned HTTP 504 for P4947 page 0; retrying in 0s"
    ]
    assert len(answered) == 4, "the premise: one refused query, then one per property"


async def test_the_worker_logs_a_retry_as_a_warning_like_every_other_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A retry is a WARNING whichever root drove the phase.

    `BootstrapService` logs one at WARNING when handed no sink, and the worker handed it
    the INFO sink its phase reports go to -- so the same notice was a warning in one
    process and routine chatter in another. Read at DEBUG, so that a notice logged at
    both levels, or moved below WARNING, cannot pass for this.
    """
    answered: list[int] = []

    def wdqs(request: httpx.Request) -> httpx.Response:
        answered.append(len(answered))
        if len(answered) == 1:
            return httpx.Response(504, text="upstream request timeout")
        return httpx.Response(200, json={"results": {"bindings": []}})

    monkeypatch.setattr(
        usher.composition,
        "bulk_client",
        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(wdqs)),
    )
    monkeypatch.setattr(
        usher.services.bootstrap, "DEFAULT_RETRY", RetryPolicy(first_delay=0.0, max_delay=0.0)
    )
    records: list[tuple[str, str]] = []
    handle = logger.add(
        lambda message: records.append((message.record["level"].name, message.record["message"])),
        level="DEBUG",
        filter="usher",
    )
    try:
        queue = FakeJobQueue()
        pipeline = _pipeline_over_fakes(titles=FakeTitleRepository(), queue=queue)
        worker = build_worker(
            _work_for(
                dataclasses.replace(
                    pipeline,
                    bulk=FakeBulkCatalogRepository(),
                    import_runs=FakeImportRunRepository(),
                )
            ),
            _settings(bulk_data_dir=tmp_path),
            provider=None,
            embedder=None,
            client=None,
            registry=_no_sources(),
            user_id=uuid.uuid4(),
        )
        await queue.enqueue(
            [
                JobRequest(
                    kind=JobKind.BOOTSTRAP,
                    key=BootstrapPhase.CROSSWALK.value,
                    priority=JobPriority.DEMAND,
                )
            ]
        )
        assert await worker.run_once() == 1
    finally:
        logger.remove(handle)

    retry = (
        "wikidata.crosswalk: attempt 1 of 5 failed at position 0: "
        "WDQS returned HTTP 504 for P4947 page 0; retrying in 0s"
    )
    assert len(answered) == 4, "the premise: one refused query, then one per property"
    assert [level for level, message in records if message == retry] == ["WARNING"]


async def test_the_worker_reports_a_phase_to_the_log_and_never_to_stdout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The two roots want the same sentences in different places, so the sink is passed.

    This is the half a default argument would have got wrong.
    `usher bootstrap` prints; a worker inside the server process must not,
    because its stdout is a log stream and a bare line in it has no level, no
    timestamp and no trace id. The refusal sentence is the one that always
    renders against an empty catalog, so it is what this case reads back.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    sink: list[str] = []
    handle = logger.add(lambda message: sink.append(message.record["message"]), level="INFO")
    try:
        queue = FakeJobQueue()
        pipeline = _pipeline_over_fakes(titles=FakeTitleRepository(), queue=queue)
        worker = build_worker(
            _work_for(
                dataclasses.replace(
                    pipeline,
                    bulk=FakeBulkCatalogRepository(),
                    import_runs=FakeImportRunRepository(),
                )
            ),
            _settings(bulk_data_dir=tmp_path),
            provider=None,
            embedder=None,
            client=None,
            registry=_no_sources(),
            user_id=uuid.uuid4(),
        )
        capsys.readouterr()
        await queue.enqueue(
            [
                JobRequest(
                    kind=JobKind.BOOTSTRAP,
                    key=BootstrapPhase.MOVIELENS.value,
                    priority=JobPriority.DEMAND,
                )
            ]
        )
        assert await worker.run_once() == 1
    finally:
        logger.remove(handle)

    assert capsys.readouterr().out == ""
    assert any("titles is empty" in line for line in sink)


async def test_the_bootstrap_handler_publishes_to_the_bus_and_not_to_the_workers_buffer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The one registration handed `pipeline.events` rather than `worker.events`.

    Pinned from **both** sides.
    """
    monkeypatch.setattr(usher.composition, "bulk_client", _offline_client)
    seen: list[EventPublisher] = []

    async def record(*args: object, **kwargs: object) -> None:
        publisher = kwargs["events"]
        assert isinstance(publisher, EventPublisher)
        seen.append(publisher)

    monkeypatch.setattr(usher.composition, "run_bootstrap", record)
    queue = FakeJobQueue()
    pipeline = _pipeline_over_fakes(titles=FakeTitleRepository(), queue=queue, events=_Recorder())
    worker = build_worker(
        _work_for(pipeline),
        _settings(bulk_data_dir=tmp_path),
        provider=None,
        embedder=None,
        client=None,
        registry=_no_sources(),
        user_id=uuid.uuid4(),
    )
    await queue.enqueue(
        [
            JobRequest(
                kind=JobKind.BOOTSTRAP, key=BootstrapPhase.IMDB.value, priority=JobPriority.DEMAND
            )
        ]
    )

    assert await worker.run_once() == 1, "the premise: the worker claimed the bootstrap job"
    assert len(seen) == 1, "the handler did not reach run_bootstrap exactly once"
    assert seen[0] is pipeline.events, "the handler was not handed the process bus"
    assert not isinstance(seen[0], DeferredEventPublisher), (
        "the bootstrap frames were handed the scope's deferred buffer, which holds them "
        "until the whole phase completes -- a progress bar that jumps from 0% to 100%"
    )


class _Recorder(NullEventPublisher):
    """Distinguishable from every other publisher by identity, which is all that is needed.

    `NullEventPublisher()` instances compare equal to nothing but themselves, and an
    assertion spelled against the *class* would pass against the scope buffer's inner
    publisher as readily as against the bus itself.
    """


def test_every_configuration_registers_exactly_the_kinds_it_claims() -> None:
    """`worker_kinds` and `_worker_handlers` must agree, and both failures are quiet.

    `JobWorker` claims `list(self._concurrency)`, whose keys come from `worker_kinds`;
    the callables come from `_worker_handlers`. They cannot be one expression, because
    the handler map needs a `Pipeline` -- i.e. a session -- and the claimable kinds have
    to be known before any session is opened. So a kind in `worker_kinds` with no
    handler is a `KeyError` inside a claimed job, which parks nothing and crashes the
    worker, and a handler with no entry in `worker_kinds` is work nothing ever claims.
    Neither is visible from the outside, which is why this walks all eight
    provider/embedder/client configurations: three independent guards make eight states,
    and the interesting ones are the mixed builds nothing else constructs.
    """
    checked = 0
    for provider in (None, FakeMetadataProvider()):
        for model in (None, FakeEmbedder()):
            for llm in (None, FakeLLMClient()):
                pipeline = _pipeline_over_fakes(titles=FakeTitleRepository(), queue=FakeJobQueue())
                handlers = _worker_handlers(
                    pipeline,
                    _settings(),
                    provider=provider,
                    embedder=model,
                    client=llm,
                    registry=_no_sources(),
                    user_id=uuid.uuid4(),
                    events=DeferredEventPublisher(NullEventPublisher()),
                )
                claimed = worker_kinds(provider=provider, embedder=model, client=llm)
                assert set(handlers) == claimed, (
                    f"provider={provider is not None} embedder={model is not None} "
                    f"client={llm is not None}: claims {sorted(k.value for k in claimed)} "
                    f"and registers {sorted(k.value for k in handlers)}"
                )
                checked += 1

    assert checked == 8, f"the premise: all eight configurations were built -- {checked}"


def test_the_seed_row_kind_is_claimed_exactly_when_there_is_a_client() -> None:
    with_client = worker_kinds(provider=None, embedder=None, client=FakeLLMClient())
    without = worker_kinds(provider=FakeMetadataProvider(), embedder=FakeEmbedder(), client=None)
    assert JobKind.SEED_ROW in with_client
    assert JobKind.SEED_ROW not in without


def test_the_concurrency_table_covers_exactly_the_kinds_a_build_claims() -> None:
    """The third list in the same rule, one layer down.

    `worker_concurrency` resolves `KIND_CONCURRENCY` against the deployment's own
    global, and a kind missing from it would be a `KeyError` at *build* time
    rather than inside a job -- loud, but only for the configuration that
    registers it, which for `curate` is the one nobody runs by default.

    The clamp is asserted beside it because it is the half nothing else can
    see: a per-kind constant chosen for a bigger box must not quietly override
    an operator who set `USHER_JOB_CONCURRENCY=2`.
    """
    everything = worker_kinds(
        provider=FakeMetadataProvider(), embedder=FakeEmbedder(), client=FakeLLMClient()
    )
    assert everything == set(JobKind), "the premise: a fully-equipped build claims every kind"

    generous = worker_concurrency(_settings(), everything)
    assert set(generous) == everything
    assert generous[JobKind.ENRICH] == _settings().job_concurrency
    assert generous[JobKind.INDEX] == 1

    pinched = worker_concurrency(_settings(job_concurrency=2), everything)
    assert max(pinched.values()) == 2, (
        f"a per-kind constant outran the configured global: {pinched}"
    )


# ---------------------------------------------------------------------------
# The outbound gate's owner


_GATED = Source(
    id=new_id(),
    kind=SourceKind.EMBY,
    name="Living Room Emby",
    base_url="https://emby.invalid",
    credentials_ref="ref-1",
    device_id=str(new_id()),
)
_SECOND_SERVER = Source(
    id=new_id(),
    kind=SourceKind.EMBY,
    name="Bedroom Emby",
    base_url="https://bedroom.invalid",
    credentials_ref="ref-2",
    device_id=str(new_id()),
)
_GATE_CREDENTIALS = SourceCredentials(username="usher", password=SecretStr("correct-horse-battery"))


def _emby_gate(adapter: SourceAdapter) -> object:
    assert isinstance(adapter, EmbyAdapter), "the premise: the factory built an Emby adapter"
    return adapter._session._limiter


#: Where each `SourceKind`'s adapter keeps the gate it was handed.
_GATE_READERS: dict[SourceKind, Callable[[SourceAdapter], object]] = {
    SourceKind.EMBY: _emby_gate,
}


def _gate_of(adapter: SourceAdapter, kind: SourceKind = SourceKind.EMBY) -> object:
    """The `SourceGate` one adapter paces its outbound calls through.

    Reached through two private attributes because there is no public
    accessor and inventing one purely so a test could read it would be a
    wider API for a narrower reason -- the argument
    `test_the_deployment_tuning_reaches_the_adapter` already makes one
    module over. Returned as `object` because every assertion about it here
    is an **identity** assertion.
    """
    return _GATE_READERS[kind](adapter)


async def test_the_walker_setting_reaches_every_adapter_the_deployment_builds() -> None:
    """`USHER_SYNC_WALKERS`, from `Settings` through `adapter_factory` to the listing limit.

    The factory's own test hands it the value directly, so a composition root that
    dropped it would leave every deployment on the adapter's default of four.
    """
    settings = _settings(sync_walkers=3)
    adapter = adapter_factory(settings, source_gates(settings)).build(_GATED, _GATE_CREDENTIALS)
    try:
        assert isinstance(adapter, EmbyAdapter), "the premise: the factory built an Emby adapter"
        assert adapter._listing_limit.limit == 3
    finally:
        await adapter.aclose()


async def test_the_composition_root_carries_both_page_size_bounds() -> None:
    """`USHER_SOURCE_PAGE_SIZE` and `USHER_SOURCE_PAGE_SIZE_MAX`, through `adapter_factory`.

    The factory's own test hands it both directly, so a composition root that dropped
    either would leave every deployment on the factory's default for it.
    """
    settings = _settings(source_page_size=300, source_page_size_max=4321)
    adapter = adapter_factory(settings, source_gates(settings)).build(_GATED, _GATE_CREDENTIALS)
    try:
        assert isinstance(adapter, EmbyAdapter), "the premise: the factory built an Emby adapter"
        assert (adapter._sizer.floor, adapter._sizer.ceiling) == (300, 4321)
    finally:
        await adapter.aclose()


async def test_the_walk_settings_reach_the_reconciler_and_the_adapter() -> None:
    """`USHER_SYNC_WALKERS` reaches `ReconcileService`, `USHER_SYNC_UNIT_MAX_ITEMS` the adapter.

    `create_async_engine` does not connect, and nothing here issues a statement.
    """
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    try:
        pipeline = build_pipeline(
            AsyncSession(engine), _settings(sync_walkers=3, sync_unit_max_items=5_000)
        )
        assert pipeline.reconcile._walkers == 3
        adapter = pipeline.adapters.build(_GATED, _GATE_CREDENTIALS)
        try:
            assert isinstance(adapter, EmbyAdapter), (
                "the premise: the factory built an Emby adapter"
            )
            assert adapter._unit_max_items == 5_000
        finally:
            await adapter.aclose()
    finally:
        await engine.dispose()


async def test_both_sync_lanes_commit_and_roll_back_through_the_pipelines_session() -> None:
    """A cancelled walk's close rolls back the session its walk wrote through.

    Commit and rollback are one type, so a swapped pair type-checks.
    """
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    try:
        session = AsyncSession(engine)
        pipeline = build_pipeline(session, _settings())
        wired = (session.commit, session.rollback)
        assert (pipeline.reconcile._commit, pipeline.reconcile._rollback) == wired
        assert (pipeline.watch._commit, pipeline.watch._rollback) == wired
    finally:
        await engine.dispose()


def _source_of(kind: SourceKind, name: str, ref: str) -> Source:
    return Source(
        id=new_id(),
        kind=kind,
        name=name,
        base_url="https://emby.invalid",
        credentials_ref=ref,
        device_id=str(new_id()),
    )


def test_every_source_kind_has_a_gate_reader() -> None:
    """The premise the parametrisation below rests on.

    Asserted rather than left to `list(SourceKind)` quietly covering one member.
    A `SourceKind` with no row in `_GATE_READERS` is a kind whose adapter
    nobody has checked shares a gate -- and since `SourceKind` is the seam
    `factory.py` says a Jellyfin adapter arrives at, that is precisely the
    moment the check is wanted.
    """
    assert set(_GATE_READERS) == set(SourceKind), (
        "a `SourceKind` member has no gate reader, so the parametrised case below silently "
        f"stopped covering it: {sorted(k.value for k in set(SourceKind) - set(_GATE_READERS))}"
    )


def _kind_id(kind: object) -> str:
    return kind.value if isinstance(kind, SourceKind) else repr(kind)


@pytest.mark.parametrize("kind", list(SourceKind), ids=_kind_id)
async def test_two_adapters_for_one_source_share_one_gate_and_two_sources_do_not(
    kind: SourceKind,
) -> None:
    """The gate is a process resource; the obvious placement is per request."""
    gated = _source_of(kind, "Living Room", "ref-1")
    second_server = _source_of(kind, "Bedroom", "ref-2")
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    try:
        work = unit_of_work(build_session_factory(engine), _settings(), events=NullEventPublisher())
        async with work() as first:
            one = first.adapters.build(gated, _GATE_CREDENTIALS)
        async with work() as second:
            two = second.adapters.build(gated, _GATE_CREDENTIALS)
            elsewhere = second.adapters.build(second_server, _GATE_CREDENTIALS)
        try:
            assert one is not two, (
                "the premise: two pipelines really did build two adapters -- "
                "`SourceAdapterFactory.build`'s contract is that the caller owns each one"
            )
            gate_a = _gate_of(one, kind)
            gate_b = _gate_of(two, kind)
            gate_c = _gate_of(elsewhere, kind)

            assert gate_a is gate_b, (
                "two pipelines from one composition root gave one source two gates, "
                "so the configured rate is multiplied by however many pipelines are open"
            )
            assert gate_a is not gate_c, (
                "two sources sharing one gate is a limiter that halves itself per source"
            )
        finally:
            await one.aclose()
            await two.aclose()
            await elsewhere.aclose()
    finally:
        await engine.dispose()


async def test_every_composition_root_that_dials_a_source_reaches_one_gate_per_source(
    tmp_path: pathlib.Path,
) -> None:
    """The four roots, driven rather than argued."""
    settings = _settings(
        push_enabled=False,
        worker_enabled=False,
        image_cache_dir=tmp_path / "images",
        source_requests_per_second=0.4,
    )

    # -- 1. the server: the lanes' unit of work and the request path -------
    app = create_app(settings)
    # The request path, driven rather than re-derived.
    resolved: list[SourceAdapterFactory] = []

    @app.get("/_probe/adapter-factory")
    def _probe(
        adapters: Annotated[SourceAdapterFactory, Depends(get_source_adapter_factory)],
    ) -> dict[str, bool]:
        resolved.append(adapters)
        return {"resolved": True}

    async with LifespanManager(app) as manager:
        gates = app.state.source_gates
        transport = httpx.ASGITransport(app=manager.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            probe = await client.get("/_probe/adapter-factory")
        assert probe.status_code == 200, f"the probe route did not run: {probe.text}"
        assert len(resolved) == 1, (
            "the premise: the dependency graph resolved exactly one factory, so the gate "
            "asserted below came through `api/deps.py` rather than from this file"
        )
        through_a_request = resolved[0].build(_GATED, _GATE_CREDENTIALS)
        # The lanes, through the supervisor's own unit of work -- the object
        # `_start_lane` (push) and `_run_worker` both open their pipelines
        # from. Two scopes, because the two lanes never share one.
        async with app.state.lanes._work() as push_scope:
            through_the_push_lane = push_scope.adapters.build(_GATED, _GATE_CREDENTIALS)
        async with app.state.lanes._work() as worker_scope:
            through_the_worker_lane = worker_scope.adapters.build(_GATED, _GATE_CREDENTIALS)
        try:
            server_gate = _gate_of(through_a_request)
            assert _gate_of(through_the_push_lane) is server_gate, (
                "the push lane paces independently of the request path, so an admin "
                "status probe and a reconnect gap-closer spend two budgets"
            )
            assert _gate_of(through_the_worker_lane) is server_gate, (
                "the worker lane paces independently of the push lane, so a source is "
                "paced by two budgets rather than one"
            )
            assert server_gate is gates.gate(_GATED.id, _GATED.name)
            assert server_gate._rate == 0.4, (
                "the premise: these gates carry the configured rate, so the identity "
                "above is not three unthrottled defaults agreeing by accident"
            )
        finally:
            await through_a_request.aclose()
            await through_the_push_lane.aclose()
            await through_the_worker_lane.aclose()

    # -- 2. `usher work`: one registry for the daemon, a scope per job -----
    engine = create_async_engine("postgresql+asyncpg://usher:usher@127.0.0.1:1/usher")
    try:
        work = unit_of_work(build_session_factory(engine), settings, events=NullEventPublisher())
        async with work() as one_job:
            first = one_job.adapters.build(_GATED, _GATE_CREDENTIALS)
        async with work() as another_job:
            second = another_job.adapters.build(_GATED, _GATE_CREDENTIALS)
        try:
            assert _gate_of(first) is _gate_of(second)
            assert _gate_of(first) is not server_gate, (
                "the premise, and the honest half of the claim: a second process is a "
                "second registry -- these two roots are only ever in one process here "
                "because a test is a process that runs everything"
            )
        finally:
            await first.aclose()
            await second.aclose()

        # -- 3. `usher sync`: one pipeline, the sources looped inside it ----
        sync = build_pipeline(AsyncSession(engine), settings)
        walking = sync.adapters.build(_GATED, _GATE_CREDENTIALS)
        watching = sync.adapters.build(_GATED, _GATE_CREDENTIALS)
        elsewhere = sync.adapters.build(_SECOND_SERVER, _GATE_CREDENTIALS)
        try:
            assert _gate_of(walking) is _gate_of(watching), (
                "`usher sync` walks items and then watch state through one pipeline; "
                "two gates there is one command spending twice its own ceiling"
            )
            assert _gate_of(walking) is not _gate_of(elsewhere), (
                "two sources sharing one gate is a limiter that halves itself per source"
            )
        finally:
            await walking.aclose()
            await watching.aclose()
            await elsewhere.aclose()
    finally:
        await engine.dispose()


#: The three composition roots in `usher.cli`, and the call each one builds its
#: registry with. **Keyed by function rather than by command**, because that is
#: what the assertion below can see: `usher push` with no `--probe` reaches
#: `_run_lanes`, which is a root an operator cannot name.
_CLI_ROOTS: dict[str, str] = {
    "_work": "unit_of_work",  # `usher work`
    "_run_lanes": "unit_of_work",  # bare `usher push`
    "_sync": "build_pipeline",  # `usher sync`
}


def _cli_function(module: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    """The top-level `def`/`async def` named `name`, or an assertion failure."""
    for node in module.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(
        f"`usher.cli` has no top-level `{name}` -- this table names a root that has been "
        "renamed or moved, so the assertions below are about nothing"
    )


def _calls_of(root: ast.AST, callee: str) -> tuple[int, int]:
    """`(in the function's own body, inside a nested definition)`.

    The split *is* the assertion: a builder called from the function's own body
    runs once when the command starts; the identical call moved inside a
    `def`, an `async def` or a `lambda` runs once per invocation of that
    closure -- which for a `@asynccontextmanager`-wrapped `work()` is once per
    scope, i.e. per claim and per job.
    """
    own = nested = 0

    def walk(node: ast.AST, inside: bool) -> None:
        nonlocal own, nested
        for child in ast.iter_child_nodes(node):
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == callee
            ):
                if inside:
                    nested += 1
                else:
                    own += 1
            walk(child, inside or isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef))

    walk(root, False)
    return own, nested


def test_the_cli_roots_compose_once_rather_than_per_scope() -> None:
    """Rows 4 and 5 of the table above are re-derivations.

    The defect they miss is the one row 3 already shipped with.
    """
    source = pathlib.Path(usher.__file__).parent / "cli.py"
    module = ast.parse(source.read_text(encoding="utf-8"), str(source))

    for root, builder in _CLI_ROOTS.items():
        own, nested = _calls_of(_cli_function(module, root), builder)
        assert own + nested >= 1, (
            f"the premise: `cli.{root}` does not call `{builder}` at all, so the assertion "
            "below is an absence proved by a scan that found nothing"
        )
        assert nested == 0, (
            f"`cli.{root}` calls `{builder}` inside a nested definition, so the registry is "
            f"built once per invocation of that closure rather than once for the process -- "
            f"{nested} of {own + nested} calls. That is a fresh outbound gate per scope, "
            "which is what one shared registry per process exists to prevent"
        )

    walk, _ = _calls_of(_cli_function(module, "_sync"), "_open_adapter")
    assert walk == 1, (
        "`usher sync` opens more than one adapter per source, so the reconcile walk and the "
        f"watch lane no longer share one -- {walk} calls to `_open_adapter`"
    )


async def test_a_request_without_the_lifespan_is_refused_rather_than_quietly_ungated() -> None:
    """`api/deps.get_source_gates`' `RuntimeError` arm, which nothing ran."""
    settings = _settings(push_enabled=False, worker_enabled=False)
    app = create_app(settings)

    @app.get("/_probe/gates")
    def _probe(gates: Annotated[SourceGateRegistry, Depends(get_source_gates)]) -> dict[str, bool]:
        return {"resolved": True}  # pragma: no cover -- the point is that it does not

    assert not hasattr(app.state, "source_gates"), (
        "the premise: the lifespan really has not run, so the refusal below is the "
        "dependency's own and not an artefact of this case clearing state"
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(RuntimeError, match="source_gates is not set") as caught:
            await client.get("/_probe/gates")

    assert "LifespanManager" in str(caught.value), (
        "the message names the attribute and not the remedy, which is the half a "
        "reader needs -- `asgi_lifespan.LifespanManager` is what a bare ASGI "
        "transport is missing"
    )


def test_get_source_gates_is_the_only_reader_of_app_state_source_gates() -> None:
    """The registry reaches a request through the dependency and no other way.

    A second reader — a router doing `request.app.state.source_gates` inline — would
    resolve, pass mypy and behave identically today, and it is exactly how the
    `RuntimeError` above stops being the only answer to a missing lifespan. Asserted as
    a source scan rather than argued.
    """
    api = pathlib.Path(usher.__file__).parent / "api"
    readers = sorted(
        path.relative_to(api).as_posix()
        for path in api.rglob("*.py")
        if "state.source_gates" in path.read_text(encoding="utf-8")
    )
    assert readers == ["app.py", "deps.py"], (
        "`app.state.source_gates` is written by `create_app`'s lifespan and read by "
        f"`get_source_gates`, and by nothing else: {readers}"
    )
