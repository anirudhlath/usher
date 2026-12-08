"""The CLI's ingest commands, run for real against a live PostgreSQL."""

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.fakes.embedding import FakeEmbedder
from tests.fakes.llm_client import FakeLLMClient, usage
from tests.fakes.source_adapter import FakeSourceAdapter
from usher.cli import (
    _curate,
    _home,
    _open_adapter,
    _push,
    _search,
    _session_for,
    _similar,
    _suggest,
    _sync,
    _sync_status,
    _unmatched,
    _work,
)
from usher.composition import build_pipeline, nothing, selected_sources
from usher.config import Settings, get_settings
from usher.db.repositories.source import PostgresSourceRepository
from usher.db.repositories.sync import PostgresSyncRunRepository
from usher.db.users import DEFAULT_USER_NAME, ensure_default_user
from usher.domain.enums import EnrichmentState, SourceKind, TitleKind
from usher.domain.ids import new_id
from usher.domain.jobs import JobKind, JobPriority
from usher.domain.seed_rows import (
    MIN_SEED_ROW_CARDS,
    CardSource,
    SeedRow,
    SeedRowCard,
    SeedRowOutcome,
)
from usher.domain.source import Source
from usher.domain.sync import (
    STALE_AFTER,
    SyncRun,
    SyncRunKind,
    SyncRunStatus,
    SyncRunUnit,
    SyncRunUnitStatus,
    WalkStage,
)
from usher.domain.title import Title
from usher.ports.ingest import MediaItemUpsert
from usher.ports.jobs import JobRequest
from usher.ports.repository import ScoredNeighbor, TitleEmbeddingUpsert
from usher.ports.search import SearchFilters, SuggestTier
from usher.ports.source import DEFAULT_UNIT_KEY, SourceItem, SourceItemKind, SourceWatchState
from usher.services.curation_validate import (
    ITEM_IDS_KEY,
    REASON_KEY,
    ROWS_KEY,
    TITLE_KEY,
    DropReason,
)
from usher.services.similar import blend_fingerprint

# The blend these arranged rows claim to have been computed under. A literal,
# never `blend_fingerprint()`: a case that inherits today's fingerprint cannot
# express "this row came from a different blend", which is the whole state the
# column exists to describe.
_FP = "arranged-by-a-test"

# The shape every `(thing, close it)` pair in `usher.composition` returns.
AsyncCloser = Callable[[], Awaitable[None]]


@pytest.fixture
def cli_settings(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    """`Settings` as `usher.cli.main` builds them, through the cached `get_settings()`.

    The CLI reads `get_settings()` and the API reads `app.state.settings`, and that
    asymmetry is deliberate: `Depends(get_settings)` re-reads `os.environ`. Building
    them the same way the CLI does is what makes this a test of the CLI's own root.
    """
    monkeypatch.setenv("USHER_DATABASE_URL", postgres_url)
    monkeypatch.setenv("USHER_SECRET_KEY", "0" * 32)
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def clean_slate(cli_settings: Settings) -> AsyncIterator[None]:
    """Undo what a committing test wrote, in both directions.

    Runs before as well as after: a previous run of this file that died
    between the two would otherwise leave rows that make the next run's
    counts wrong, and a test whose isolation depends on the last one having
    finished cleanly is not isolated.
    """
    await _purge(cli_settings)
    yield
    await _purge(cli_settings)


async def _purge(settings: Settings) -> None:
    async with _session_for(settings) as session:
        for statement in (
            "DELETE FROM jobs",
            # The cost ledger, which cascades from nothing and has no
            # `user_id` to scope a delete by -- so a committing curate case
            # has to clear the table.
            "DELETE FROM llm_calls",
            "DELETE FROM watch_states",
            "DELETE FROM media_items",
            # The analytics table, and it has to precede the users delete below:
            # `search_queries.user_id` is `ON DELETE RESTRICT` on purpose, so a row
            # `usher search` committed turns that statement into a foreign-key
            # violation.
            "DELETE FROM search_queries",
            "DELETE FROM users WHERE name = 'default'",
            "DELETE FROM sources WHERE name LIKE 'cli-%'",
            # `LIKE 'cli-%'`, not `= 'cli-orphan'`, and the difference is a whole-suite
            # outage.
            "DELETE FROM titles WHERE sort_name LIKE 'cli-%'",
            # The overrides table. It ships **empty** and is never seeded, so
            # `DELETE FROM` restores the shipped state exactly -- and it is what
            # makes `usher home`'s provider count a fact rather than a hope
            # about whether an earlier case in this file disabled something.
            "DELETE FROM row_provider_settings",
        ):
            await session.execute(text(statement))
        await session.commit()


async def test_sync_status_works_before_any_sync_has_run(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A command that only works after a successful sync cannot diagnose a failed one.

    Every `JobKind` is reported, including the empty ones -- a queue that stops
    reporting a kind is indistinguishable from one reporting zero.
    """
    await _sync_status(cli_settings)
    printed = capsys.readouterr().out
    for kind in JobKind:
        assert f"queue {kind.value}" in printed
    assert "parked jobs: 0" in printed


async def test_sync_status_prints_where_a_whole_library_walks_plan_stands(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A planned run gets a plan line under it; a single walk's run gets none."""
    source = Source(
        kind=SourceKind.EMBY,
        name="cli-planned",
        base_url="https://emby.invalid",
        credentials_ref=f"ref-{new_id()}",
        device_id=str(new_id()),
    )
    planned = SyncRun(
        source_id=source.id, kind=SyncRunKind.FULL, started_at=datetime(2026, 9, 2, tzinfo=UTC)
    )
    single = SyncRun(
        source_id=source.id,
        kind=SyncRunKind.DELTA,
        status=SyncRunStatus.COMPLETED,
        started_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    async with _session_for(cli_settings) as session:
        await PostgresSourceRepository(session).add(source)
        runs = PostgresSyncRunRepository(session)
        await runs.add(single)
        await runs.add(planned)
        await runs.add_units(
            [
                SyncRunUnit(
                    run_id=planned.id,
                    unit_key="seed",
                    stage=WalkStage.SEED,
                    label="seed",
                    status=SyncRunUnitStatus.COMPLETED,
                ),
                SyncRunUnit(
                    run_id=planned.id,
                    unit_key="titles:a",
                    stage=WalkStage.TITLES,
                    label="titles a",
                    expected_items=4,
                    status=SyncRunUnitStatus.RUNNING,
                ),
                SyncRunUnit(
                    run_id=planned.id,
                    unit_key="episodes:a",
                    stage=WalkStage.EPISODES,
                    label="episodes a",
                    expected_items=6,
                ),
            ]
        )
        await session.commit()

    await _sync_status(cli_settings)

    lines = capsys.readouterr().out.splitlines()
    at = next(
        index
        for index, line in enumerate(lines)
        if line.startswith("cli-planned") and " full " in line
    )
    assert lines[at + 1].strip() == "plan: stage=titles units=1/3 expected=10"
    assert lines[at + 2].startswith("cli-planned") and " delta " in lines[at + 2], (
        "the premise: the single walk is listed next"
    )
    assert not lines[at + 3].strip().startswith("plan:"), "a single walk printed a plan line"


@pytest.mark.parametrize("newer", [4, 5])
async def test_sync_status_lists_a_live_whole_library_walk_newer_runs_push_out(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str], newer: int
) -> None:
    """Five newer runs push a live walk out of the five newest, and it is listed after them.

    With four, it is the fifth, and is listed once.
    """
    source = Source(
        kind=SourceKind.EMBY,
        name="cli-live",
        base_url="https://emby.invalid",
        credentials_ref=f"ref-{new_id()}",
        device_id=str(new_id()),
    )
    now = datetime.now(UTC)
    walk = SyncRun(
        source_id=source.id,
        kind=SyncRunKind.FULL,
        started_at=now - timedelta(hours=3),
        heartbeat_at=now,
        planned=True,
    )
    watched = [
        SyncRun(
            source_id=source.id,
            kind=SyncRunKind.WATCH_STATE,
            status=SyncRunStatus.COMPLETED,
            started_at=now - timedelta(hours=2, minutes=-index),
        )
        for index in range(newer)
    ]
    async with _session_for(cli_settings) as session:
        await PostgresSourceRepository(session).add(source)
        runs = PostgresSyncRunRepository(session)
        for one in (walk, *watched):
            await runs.add(one)
        await runs.add_units(
            [
                SyncRunUnit(
                    run_id=walk.id,
                    unit_key="titles:a",
                    stage=WalkStage.TITLES,
                    label="titles a",
                    expected_items=4,
                    status=SyncRunUnitStatus.RUNNING,
                )
            ]
        )
        await session.commit()
        recent = {run.id for run in await runs.list_for_source(source.id, limit=5)}
    assert (walk.id in recent) is (newer < 5), "the premise: where the five newest end"

    await _sync_status(cli_settings)

    lines = capsys.readouterr().out.splitlines()
    listed = [index for index, line in enumerate(lines) if line.startswith("cli-live")]
    assert [lines[index].split()[1] for index in listed] == ["watch_state"] * newer + ["full"]
    assert lines[listed[-1] + 1].strip() == "plan: stage=titles units=0/1 expected=4"


async def test_unmatched_reports_an_empty_review_queue(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    await _unmatched(cli_settings, limit=50, offset=0, resolve=None, title=None)
    assert "nothing unmatched" in capsys.readouterr().out


async def test_work_runs_a_pass_over_an_empty_queue(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """`work --once` against an empty database.

    It builds every service and a handler per kind this deployment can serve -- **two**
    of the six here, since `enrich` and `derive` want a TMDb key, `index` wants the
    embedding extra and `curate` wants `USHER_LLM_ENABLED`, and this fixture configures
    none of the three -- requeues whatever a previous process left `running`, claims
    nothing, and exits. It creates the singleton default user on the way, without which
    `watch_states.user_id` has no row to point at.
    """
    await _work(cli_settings, once=True)
    assert "0 jobs" in capsys.readouterr().out
    async with _session_for(cli_settings) as session:
        stored = (
            await session.execute(
                text("SELECT id FROM users WHERE name = :name"), {"name": DEFAULT_USER_NAME}
            )
        ).scalar_one()
    assert stored is not None


async def test_work_parks_a_curate_job_it_cannot_serve_and_buys_nothing(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
    clean_slate: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`usher work` is the second composition root, and it builds an `LLMClient`."""
    monkeypatch.setenv("USHER_DATABASE_URL", postgres_url)
    monkeypatch.setenv("USHER_SECRET_KEY", "0" * 32)
    monkeypatch.setenv("USHER_LLM_ENABLED", "true")
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.llm_enabled is True, "the premise: the fixture really turned it on"
    household = new_id()
    async with _session_for(settings) as session:
        await build_pipeline(session, settings).queue.enqueue(
            [JobRequest(kind=JobKind.CURATE, key=str(household), priority=JobPriority.BACKFILL)]
        )
        await session.commit()

    await _work(settings, once=True)

    assert "1 jobs" in capsys.readouterr().out
    async with _session_for(settings) as session:
        status = (
            await session.execute(
                text("SELECT status FROM jobs WHERE kind = 'curate' AND key = :k"),
                {"k": str(household)},
            )
        ).scalar_one()
        # The whole table: `llm_calls` carries no `user_id` -- `generation_id`
        # is its only correlation key -- and `_purge` empties it either side.
        billed = (await session.execute(text("SELECT count(*) FROM llm_calls"))).scalar_one()
    assert status == "parked", "the curate job was never claimed; this root built no LLM client"
    assert int(billed) == 0, "an empty catalog was billed for a completion"
    get_settings.cache_clear()


async def test_work_releases_every_process_resource_it_built(
    cli_settings: Settings, monkeypatch: pytest.MonkeyPatch, clean_slate: None
) -> None:
    """The `usher work` half of `create_app`'s own release claim.

    The two are one claim about two roots, which is what `usher.composition` exists to
    keep in step. Deleting any one of `aclose()`, `aclose_model()` or `aclose_client()`
    from `_work`'s `finally` leaves both suites green, so all three are pinned here.

    The three factories are substituted for the reason the API case states:
    on this deployment's settings the real ones all answer
    `(None, composition.nothing)`, and `nothing` is one shared module-level
    no-op, so a real run cannot tell "released the thing" from "awaited the
    no-op". `--once` so the loop exits and the `finally` actually runs.
    """
    calls: list[str] = []

    def _factory(name: str) -> Callable[..., Awaitable[tuple[None, AsyncCloser]]]:
        async def _build(*_: object, **__: object) -> tuple[None, AsyncCloser]:
            async def _close() -> None:
                calls.append(name)

            return None, _close

        return _build

    monkeypatch.setattr("usher.cli.metadata_provider", _factory("provider"))
    monkeypatch.setattr("usher.cli.embedder", _factory("embedder"))
    monkeypatch.setattr("usher.cli.llm_client", _factory("client"))

    await _work(cli_settings, once=True)

    assert sorted(calls) == ["client", "embedder", "provider"], (
        "`usher work` built three process-lifetime resources and did not release all three"
    )


async def test_the_default_user_is_created_once_and_is_stable(
    cli_settings: Settings, clean_slate: None
) -> None:
    """Two runs of the same command must write history to the same user.

    `is_default` is a plain boolean with no partial unique index behind it, so "the
    default user" is a stable *choice* rather than a constraint.
    """
    async with _session_for(cli_settings) as session:
        first = await ensure_default_user(session)
        await session.commit()
    async with _session_for(cli_settings) as session:
        second = await ensure_default_user(session)
        await session.commit()
        count = (
            await session.execute(
                text("SELECT count(*) FROM users WHERE name = :name"),
                {"name": DEFAULT_USER_NAME},
            )
        ).scalar_one()
    assert first == second
    assert count == 1


async def test_work_completes_a_job_for_an_item_no_source_addresses(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `match` job no configured source addresses completes rather than parks.

    PRD 08 names the case -- *"one no configured source addresses, completes"* -- and
    the worker's loop is exercised end to end without a network call:
    `SourceRegistry.resolve` answers `None` from local state alone.
    """
    async with _session_for(cli_settings) as session:
        pipeline = build_pipeline(session, cli_settings)
        await pipeline.queue.enqueue(
            [JobRequest(kind=JobKind.MATCH, key="nobody-has-this", priority=JobPriority.NEW)]
        )
        await session.commit()
    await _work(cli_settings, once=True)
    assert "1 jobs" in capsys.readouterr().out
    async with _session_for(cli_settings) as session:
        remaining = (await session.execute(text("SELECT count(*) FROM jobs"))).scalar_one()
    assert remaining == 0, "a job for an item nothing addresses is done, not poison"


#: Backdated an hour, past `USHER_JOB_LEASE_SECONDS`' 300 s default without
#: moving the setting. A **raw `INSERT`** because that is the only way to own
#: `jobs.updated_at`: every statement in `PostgresJobQueue` stamps it
#: `clock_timestamp()` itself, so a claim made through the port is by
#: construction fresh and can never be older than the lease.
_PLANT_AN_ORPHAN = """
INSERT INTO jobs (id, kind, key, priority, status, attempts, created_at, updated_at)
VALUES (
    :id, :kind, :key, :priority, 'running', 0,
    clock_timestamp() - interval '1 hour',
    clock_timestamp() - interval '1 hour'
)
"""


async def test_work_names_the_claims_it_took_back_from_a_process_that_stopped(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """`recover()`'s return value has a reader at both call sites, this being one.

    Discarding it leaves a worker that died holding claims traceable only through a
    WARNING that fires when the count is non-zero. The server reports the total in
    `/health/ready`'s body; this command has no readiness route, so it says so in the
    pass line it already prints rather than growing a surface.

    The premise is asserted first and from the command's own session: a row
    recovery cannot see recovers `0`, and `0` is also what a discarded return
    value prints.
    """
    key = f"an-orphan-{new_id()}"
    async with _session_for(cli_settings) as session:
        await session.execute(
            text(_PLANT_AN_ORPHAN),
            {
                "id": new_id(),
                "kind": JobKind.MATCH.value,
                "key": key,
                "priority": int(JobPriority.NEW),
            },
        )
        await session.commit()
    async with _session_for(cli_settings) as session:
        stale = (
            await session.execute(
                text(
                    "SELECT status, updated_at <= clock_timestamp() - "
                    "make_interval(secs => :lease) AS stale FROM jobs WHERE key = :key"
                ),
                {"lease": cli_settings.job_lease_seconds, "key": key},
            )
        ).one()
    assert (stale.status, stale.stale) == ("running", True), (
        "the premise: an abandoned claim older than the lease is what recovery takes back"
    )

    await _work(cli_settings, once=True)

    out = capsys.readouterr().out
    assert "1 recovered claims" in out, out
    # And the recovered claim really was re-run in the same pass, which is
    # what makes the number a recovery rather than a count of anything.
    assert "1 jobs" in out, out


class _JustBooted:
    """`time`, with `monotonic()` frozen at a small uptime.

    Substituted for `usher.services.jobs`'s **module** attribute, never the
    global one: `asyncio` resolves `time.monotonic` through `loop.time()` at
    call time, so a global patch freezes every sleep in the event loop and this
    hangs rather than fails. That module is where the throttle both worker
    roots share reads the clock, and it reads `perf_counter` for a job's
    duration histogram, so the shim carries both.
    """

    def __init__(self, uptime: float) -> None:
        self._uptime = uptime

    def monotonic(self) -> float:
        return self._uptime

    def perf_counter(self) -> float:
        return self._uptime


async def test_work_recovers_on_its_first_pass_on_a_host_that_just_booted(
    cli_settings: Settings,
    clean_slate: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`usher work --once` inside the first 150 s of host uptime still recovers.

    `time.monotonic()` on Linux is seconds since boot, so a throttle whose origin is
    `0.0` makes `now - origin >= lease / 2` false for half a lease after the machine
    came up, and a cron run at boot prints `0 recovered claims` -- `0` asserting "no
    orphans" about a question it never asked. The `api/lanes.py` twin carries the full
    argument; this is the call site a scheduler starts at boot.
    """
    monkeypatch.setattr("usher.services.jobs.time", _JustBooted(10.0))
    assert cli_settings.job_lease_seconds / 2 > 10.0, (
        "the premise: the shimmed uptime is inside the window the throttle would skip"
    )
    key = f"an-orphan-{new_id()}"
    async with _session_for(cli_settings) as session:
        await session.execute(
            text(_PLANT_AN_ORPHAN),
            {
                "id": new_id(),
                "kind": JobKind.MATCH.value,
                "key": key,
                "priority": int(JobPriority.NEW),
            },
        )
        await session.commit()

    await _work(cli_settings, once=True)

    out = capsys.readouterr().out
    assert "1 recovered claims" in out, out


async def test_the_work_daemon_reports_a_recovery_that_happens_after_it_started(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A daemon prints its recovery total on every pass, not once at startup.

    A single startup line lands when the total is almost always zero, so every later
    recovery is invisible in the only mode a container runs. `usher work --once`
    prints the total in its pass line, and that has to hold for the daemon too.

    Two recoveries are needed to see the difference, and the second has to
    happen *after* the daemon is already running, so the lease is dialled to
    its floor (`ge=10.0`) and the throttle with it. The second orphan is
    planted mid-run and backdated an hour, which is what makes it recoverable
    against a 10 s lease rather than a live claim of this very worker's.

    The premise -- that the first line really did print before the second
    orphan existed -- is asserted before the plant, because a case that only
    read the final buffer could not tell "reported twice" from "reported once,
    late".
    """
    monkeypatch.setenv("USHER_DATABASE_URL", postgres_url)
    monkeypatch.setenv("USHER_SECRET_KEY", "0" * 32)
    monkeypatch.setenv("USHER_JOB_LEASE_SECONDS", "10")
    get_settings.cache_clear()
    settings = get_settings()
    try:
        await _purge(settings)
        first, second = f"orphan-a-{new_id()}", f"orphan-b-{new_id()}"
        await _plant_orphan(settings, first)

        daemon = asyncio.create_task(_work(settings, once=False))
        try:
            startup = await _until(
                lambda out: "1 recovered claims" in out, capsys, note="the first pass"
            )
            # The premise, asserted rather than described: at this point only
            # one orphan has ever existed, so a case that ends up green cannot
            # have been satisfied by the startup line alone.
            assert "2 recovered claims" not in startup, startup

            await _plant_orphan(settings, second)
            await _until(
                lambda out: "2 recovered claims" in out,
                capsys,
                bound=30.0,
                note="a recovery after startup never reached stdout",
            )
        finally:
            daemon.cancel()
            with suppress(asyncio.CancelledError):
                await daemon
        await _purge(settings)
    finally:
        get_settings.cache_clear()


async def _plant_orphan(settings: Settings, key: str) -> None:
    async with _session_for(settings) as session:
        await session.execute(
            text(_PLANT_AN_ORPHAN),
            {
                "id": new_id(),
                "kind": JobKind.MATCH.value,
                "key": key,
                "priority": int(JobPriority.NEW),
            },
        )
        await session.commit()


async def _until(
    matches: Callable[[str], bool],
    capsys: pytest.CaptureFixture[str],
    *,
    bound: float = 30.0,
    note: str = "",
) -> str:
    """Poll `capsys` for a daemon's line, handing back everything seen so far.

    Accumulating rather than re-reading: `readouterr()` **drains** the buffer,
    so a poll loop that tested only the latest chunk would miss a line printed
    between two reads -- the same trap as a `_drain` that reads a counter
    instead of a total. Returning the accumulation is what lets the caller
    assert a premise about what had *not* arrived yet.
    """
    seen = ""
    deadline = time.perf_counter() + bound
    while time.perf_counter() < deadline:
        seen += capsys.readouterr().out
        if matches(seen):
            return seen
        await asyncio.sleep(0.05)
    seen += capsys.readouterr().out
    raise AssertionError(f"{note}; stdout was {seen!r}")


async def _an_unmatched_item(settings: Settings) -> uuid.UUID:
    """One source and one item on the review queue, committed.

    The id is what `--resolve` is given, so a case can name a *held* item and vary only
    the title -- which is what tells the three refusals below apart.
    """
    async with _session_for(settings) as own:
        source = Source(
            kind=SourceKind.EMBY,
            name=f"cli-source-{new_id()}",
            base_url="https://emby.invalid",
            credentials_ref=f"ref-{new_id()}",
            device_id=str(new_id()),
        )
        await PostgresSourceRepository(own).add(source)
        pipeline = build_pipeline(own, settings)
        await pipeline.media_items.upsert_many(
            [
                MediaItemUpsert(
                    source_id=source.id,
                    external_id="unmatched-1",
                    title_id=None,
                    episode_id=None,
                    container="mkv",
                    video_codec=None,
                    audio_codec=None,
                    width=None,
                    height=None,
                    hdr_format=None,
                    audio_channels=None,
                    file_size_bytes=None,
                    runtime_seconds=None,
                    added_at=None,
                    last_seen_at=source.created_at,
                )
            ]
        )
        await own.commit()
        stored = await pipeline.media_items.get_by_external_id(source.id, "unmatched-1")
    assert stored is not None, "the premise: the item being resolved is on the queue"
    return stored.id


async def _a_title(settings: Settings) -> uuid.UUID:
    """A `titles` row `--title` can legitimately name."""
    title_id = new_id()
    async with _session_for(settings) as own:
        await own.execute(
            text(
                "INSERT INTO titles (id, kind, name, sort_name, enrichment_state) "
                "VALUES (:id, 'movie', 'cli-orphan', 'cli-orphan', 'skeleton')"
            ),
            {"id": title_id},
        )
        await own.commit()
    return title_id


async def test_unmatched_lists_and_resolves_through_the_real_repository(
    cli_settings: Settings,
    clean_slate: None,
    capsys: pytest.CaptureFixture[str],
    session: AsyncSession,
) -> None:
    """The review queue's two halves, against real SQL.

    `--resolve` writes `title_id` and leaves `episode_id` null, which `attach_title`
    documents as the deliberate act of a human rather than a walk's "I did not look".
    """
    media_item_id = await _an_unmatched_item(cli_settings)
    title_id = await _a_title(cli_settings)

    await _unmatched(cli_settings, limit=50, offset=0, resolve=None, title=None)
    assert "unmatched-1" in capsys.readouterr().out

    await _unmatched(
        cli_settings, limit=50, offset=0, resolve=str(media_item_id), title=str(title_id)
    )
    assert "resolved" in capsys.readouterr().out

    async with _session_for(cli_settings) as own:
        row = (
            await own.execute(
                text("SELECT title_id, episode_id FROM media_items WHERE id = :id"),
                {"id": media_item_id},
            )
        ).one()
    assert row.title_id == title_id
    assert row.episode_id is None

    # And it leaves the review queue: `list_unmatched` is `title_id IS NULL`,
    # so a resolution that wrote nothing would still list here.
    await _unmatched(cli_settings, limit=50, offset=0, resolve=None, title=None)
    assert "nothing unmatched" in capsys.readouterr().out


async def test_resolving_an_item_that_does_not_exist_says_so(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The title is real and the media item is not.

    Which is the only fixture that keeps this a test of `attach_title`'s
    `rowcount == 0`: the title lookup runs first, so a fixture naming a random uuid for
    *both* ids is answered by the other true fact and becomes a test of check order
    wearing this case's name. Each absence gets its own case, and each seeds the id it
    is not testing.
    """
    title_id = await _a_title(cli_settings)
    await _unmatched(
        cli_settings, limit=50, offset=0, resolve=str(uuid.uuid4()), title=str(title_id)
    )
    assert "no such media item" in capsys.readouterr().out


async def test_an_unknown_title_id_is_a_sentence_against_real_postgres(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The foreign key itself, which is the half no fake can exhibit.

    `FakeMediaItemRepository`'s own divergence list says it has no foreign keys, so the
    unit twin proves the pre-check and this proves what the pre-check stands in front
    of.
    """
    media_item_id = await _an_unmatched_item(cli_settings)
    unknown = new_id()

    await _unmatched(
        cli_settings, limit=50, offset=0, resolve=str(media_item_id), title=str(unknown)
    )

    printed = capsys.readouterr().out
    assert str(unknown) in printed, printed
    assert "Traceback" not in printed, printed
    assert "resolved" not in printed, printed

    await _unmatched(cli_settings, limit=50, offset=0, resolve=None, title=None)
    assert str(media_item_id) in capsys.readouterr().out


async def test_resolving_to_a_title_that_does_not_exist_says_so(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A well-formed `--title` naming no row is refused before the write.

    Reaching the write instead returns a `RepositoryConflict` stack whose message names
    the *media item* id -- the one the operator got right.

    The media item is absent here too, and that is deliberate: the point is that the
    title check runs *before* the write, so it does not need a media item to exist in
    order to refuse.
    """
    missing = new_id()
    await _unmatched(
        cli_settings, limit=50, offset=0, resolve=str(uuid.uuid4()), title=str(missing)
    )
    out = capsys.readouterr().out
    assert "no such title" in out
    assert str(missing) in out


async def test_a_disabled_source_is_never_walked(session: AsyncSession) -> None:
    """`enabled` is how an operator parks a server that is being rebuilt.

    Honouring `--source` over the flag would walk it anyway -- and a full walk of a
    half-restored library is exactly the shape the retraction guard exists to catch
    after the fact.
    """
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@localhost:5432/usher", secret_key="0" * 32
    )
    pipeline = build_pipeline(session, settings)
    disabled = Source(
        kind=SourceKind.EMBY,
        name="cli-disabled",
        base_url="https://emby.invalid",
        credentials_ref=f"ref-{new_id()}",
        device_id=str(new_id()),
        enabled=False,
    )
    await PostgresSourceRepository(session).add(disabled)
    assert await selected_sources(pipeline, None) == []
    assert await selected_sources(pipeline, "cli-disabled") == []


async def test_a_source_with_no_credential_row_is_skipped_not_crashed(
    session: AsyncSession, capsys: pytest.CaptureFixture[str]
) -> None:
    """`usher sync` runs the second and third source when the first's credential is gone.

    The same reasoning `ReconcileService.reconcile` applies one layer down to an
    unreachable server. Answered from local state, so no adapter is built and no
    hostname is resolved.
    """
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@localhost:5432/usher", secret_key="0" * 32
    )
    pipeline = build_pipeline(session, settings)
    source = Source(
        kind=SourceKind.EMBY,
        name="cli-uncredentialed",
        base_url="https://emby.invalid",
        credentials_ref=f"ref-{new_id()}",
        device_id=str(new_id()),
    )
    await PostgresSourceRepository(session).add(source)
    assert await _open_adapter(pipeline, source) is None
    assert "no stored credentials" in capsys.readouterr().out


def test_allow_full_retraction_is_the_only_way_past_the_ceiling(session: AsyncSession) -> None:
    """The retraction ceiling reaches the service from `Settings` unless a flag overrides.

    The flag means exactly 1.0 -- "retract whatever you find", which is right only for
    a library that really was removed.
    """
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@localhost:5432/usher",
        secret_key="0" * 32,
        sync_max_retract_fraction=0.1,
    )
    guarded = build_pipeline(session, settings)
    opened = build_pipeline(session, settings, max_retract_fraction=1.0)
    assert guarded.reconcile._max_retract_fraction == 0.1
    assert opened.reconcile._max_retract_fraction == 1.0


async def test_usher_sync_exits_non_zero_when_a_live_walk_refuses_it(
    cli_settings: Settings,
    clean_slate: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Another process's walk, its heartbeat this instant: no walk here, and no watch lane."""
    source = Source(
        kind=SourceKind.EMBY,
        name="cli-walking",
        base_url="https://emby.invalid",
        credentials_ref=f"ref-{new_id()}",
        device_id=str(new_id()),
    )
    live = SyncRun(
        source_id=source.id, kind=SyncRunKind.FULL, heartbeat_at=datetime.now(UTC), planned=True
    )
    async with _session_for(cli_settings) as session:
        await PostgresSourceRepository(session).add(source)
        runs = PostgresSyncRunRepository(session)
        await runs.add(live)
        await runs.add_units(
            [
                SyncRunUnit(
                    run_id=live.id,
                    unit_key=DEFAULT_UNIT_KEY,
                    stage=WalkStage.TITLES,
                    label="the whole library",
                )
            ]
        )
        await session.commit()
    adapter = FakeSourceAdapter(source)

    async def _opened(pipeline: object, chosen: Source) -> FakeSourceAdapter:
        return adapter

    monkeypatch.setattr("usher.cli._open_adapter", _opened)

    with pytest.raises(SystemExit) as exited:
        await _sync(
            cli_settings, source_name="cli-walking", kind="full", allow_full_retraction=False
        )

    out = capsys.readouterr().out
    said = re.search(
        r"^cli-walking: refused: a whole-library walk of cli-walking counts as live: its last"
        r" heartbeat was (.+) ago, and if its process has stopped, it can be resumed in (.+)$",
        out,
        re.MULTILINE,
    )
    assert said is not None, out
    assert _seconds(said[1]) + _seconds(said[2]) == STALE_AFTER.total_seconds(), (
        "the heartbeat's age and the time left do not add up to the stale window"
    )
    assert "watch_state" not in out, "the watch lane ran after the walk was refused"
    assert exited.value.code == (
        "refused for cli-walking: a whole-library walk of each counts as live; "
        "the lines above say how soon a stopped one can be resumed"
    )


def _seconds(duration: str) -> int:
    """A refusal's duration -- "40 s", "9 min 20 s", "10 min" -- back in seconds."""
    found = re.fullmatch(r"(?:(\d+) min)? ?(?:(\d+) s)?", duration)
    assert found is not None and duration, f"not a duration: {duration!r}"
    return int(found[1] or 0) * 60 + int(found[2] or 0)


async def test_usher_sync_runs_the_watch_lane_as_soon_as_the_seed_has_committed(
    cli_settings: Settings,
    clean_slate: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The watch lane after the seed, the walk, then the watch lane read back to its start.

    `m0` is watched, and the seed stores it, so the watch lane after the seed merges its
    state. Its provider ids are what match it, to a stub title `_purge` removes by name.
    """
    source = Source(
        kind=SourceKind.EMBY,
        name="cli-seeded",
        base_url="https://emby.invalid",
        credentials_ref=f"ref-{new_id()}",
        device_id=str(new_id()),
    )
    async with _session_for(cli_settings) as session:
        await PostgresSourceRepository(session).add(source)
        await session.commit()
    adapter = FakeSourceAdapter(source)
    for index, library in enumerate(("Watched", "Films")):
        item = SourceItem(
            external_id=f"m{index}",
            name=f"cli-movie {index}",
            kind=SourceItemKind.MOVIE,
            year=2021,
            provider_ids={"tmdb": str(9_900_000 + index)},
        )
        adapter.seed(item, datetime(2026, 7, 1, tzinfo=UTC))
        adapter.place(item.external_id, library)
    adapter.stage("Watched", WalkStage.SEED)
    adapter.seed_state(SourceWatchState(external_id="m0", position_seconds=0, played=True))

    async def _opened(pipeline: object, chosen: Source) -> FakeSourceAdapter:
        return adapter

    monkeypatch.setattr("usher.cli._open_adapter", _opened)

    await _sync(cli_settings, source_name="cli-seeded", kind="full", allow_full_retraction=False)

    lines = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("cli-seeded: ")
    ]
    assert [line.split(" ")[1] for line in lines] == ["watch_state", "full", "watch_state"]
    assert "merged=1" in lines[0].split(" ")
    async with _session_for(cli_settings) as session:
        runs = await PostgresSyncRunRepository(session).list_for_source(source.id)
    [walk] = [run for run in runs if run.kind is SyncRunKind.FULL]
    watches = sorted(
        (run for run in runs if run.kind is SyncRunKind.WATCH_STATE), key=lambda run: run.started_at
    )
    assert [run.cursor_at for run in watches] == [None, walk.started_at]


async def test_a_presence_sync_retracts_what_is_gone_and_reads_what_is_missing(
    cli_settings: Settings,
    clean_slate: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A full walk, then one item leaves the source and one joins it, then a pass.

    The joining item changed before the walk began, so the gap close's delta does not
    list it and only the pass's read can store it. One of five gone is under the ceiling.
    """
    source = Source(
        kind=SourceKind.EMBY,
        name="cli-presence",
        base_url="https://emby.invalid",
        credentials_ref=f"ref-{new_id()}",
        device_id=str(new_id()),
    )
    async with _session_for(cli_settings) as session:
        await PostgresSourceRepository(session).add(source)
        await session.commit()
    changed_at = datetime(2026, 7, 1, tzinfo=UTC)

    def _serving(*indices: int) -> FakeSourceAdapter:
        adapter = FakeSourceAdapter(source)
        for index in indices:
            item = SourceItem(
                external_id=f"p{index}",
                name=f"cli-presence {index}",
                kind=SourceItemKind.MOVIE,
                year=2021,
                provider_ids={"tmdb": str(9_800_000 + index)},
            )
            adapter.seed(item, changed_at)
        return adapter

    # One adapter per command, as `_open_adapter` opens one and `_sync` closes it.
    adapters = [_serving(0, 1, 2, 3, 4), _serving(1, 2, 3, 4, 5)]

    async def _opened(pipeline: object, chosen: Source) -> FakeSourceAdapter:
        return adapters.pop(0)

    monkeypatch.setattr("usher.cli._open_adapter", _opened)
    await _sync(cli_settings, source_name="cli-presence", kind="full", allow_full_retraction=False)
    async with _session_for(cli_settings) as session:
        items = build_pipeline(session, cli_settings).media_items
        leaving = await items.get_by_external_id(source.id, "p0")
        assert leaving is not None and leaving.available, "the premise: p0 is held available"
        assert await items.get_by_external_id(source.id, "p5") is None, "the premise: p5 has no row"
    capsys.readouterr()

    await _sync(
        cli_settings, source_name="cli-presence", kind="presence", allow_full_retraction=False
    )

    async with _session_for(cli_settings) as session:
        items = build_pipeline(session, cli_settings).media_items
        left = await items.get_by_external_id(source.id, "p0")
        joined = await items.get_by_external_id(source.id, "p5")
    assert left is not None and not left.available
    assert joined is not None and joined.available
    lines = [
        line.split(" ")
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("cli-presence: presence ")
    ]
    assert len(lines) == 1
    assert lines[0][2] == "completed" and "retracted=1" in lines[0]


async def test_push_probe_reports_nothing_to_probe_before_it_opens_anything(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """`usher push --probe` against an empty deployment must answer, not crash.

    The same rule `sync-status` follows: a command an operator can only run *after* a
    working source is no use for diagnosing why the source is not working.
    """
    await _push(cli_settings, source_name=None, probe=True)
    assert "no enabled sources configured" in capsys.readouterr().out
    await _push(cli_settings, source_name="cli-nothing", probe=True)
    assert "no enabled source matched" in capsys.readouterr().out


async def test_push_probe_skips_a_source_whose_credential_row_is_gone(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """Answered from local state, so no adapter is built and no hostname is resolved.

    Which is what keeps this file's "no test here reaches a network" claim true of a
    command whose whole job is opening a socket.
    """
    async with _session_for(cli_settings) as session:
        await PostgresSourceRepository(session).add(
            Source(
                kind=SourceKind.EMBY,
                name="cli-probe-uncredentialed",
                base_url="https://emby.invalid",
                credentials_ref=f"ref-{new_id()}",
                device_id=str(new_id()),
            )
        )
        await session.commit()
    await _push(cli_settings, source_name="cli-probe-uncredentialed", probe=True)
    printed = capsys.readouterr().out
    assert "no stored credentials" in printed
    assert "upgraded=" not in printed


# -- `usher search` / `usher suggest`, against the real indexes ------------ Every title
# here is synthetic (`tests/fixtures/README.md`'s bands), and each carries `sort_name =
# _SEARCH_MARK` so `_purge_search` can find its own rows without a blanket `DELETE FROM
# titles` that could reach another committing file's work.

_SEARCH_MARK = "cli-search"


def _searchable(name: str, *, overview: str | None = None) -> Title:
    return Title(
        kind=TitleKind.MOVIE,
        name=name,
        sort_name=_SEARCH_MARK,
        overview=overview,
        year=2021,
        enrichment_state=EnrichmentState.ENRICHED,
    )


async def _seed_searchable(settings: Settings, titles: Sequence[Title]) -> None:
    async with _session_for(settings) as session:
        pipeline = build_pipeline(session, settings)
        for title in titles:
            await pipeline.titles.add(title)
        await session.commit()


@pytest_asyncio.fixture
async def clean_search(cli_settings: Settings) -> AsyncIterator[None]:
    await _purge_search(cli_settings)
    yield
    await _purge_search(cli_settings)


async def _purge_search(settings: Settings) -> None:
    async with _session_for(settings) as session:
        for statement in (
            "DELETE FROM title_neighbors WHERE title_id IN "
            "(SELECT id FROM titles WHERE sort_name = :mark) "
            "OR neighbor_id IN (SELECT id FROM titles WHERE sort_name = :mark)",
            "DELETE FROM title_embeddings WHERE title_id IN "
            "(SELECT id FROM titles WHERE sort_name = :mark)",
        ):
            await session.execute(text(statement), {"mark": _SEARCH_MARK})
        await session.execute(
            text("DELETE FROM titles WHERE sort_name = :mark"), {"mark": _SEARCH_MARK}
        )
        await session.commit()


@pytest.fixture
def a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """`composition.embedder` replaced with one that answers.

    The `embedding` extra is not installed in this environment (167 MiB and a
    65 MB ONNX download for a suite that asserts on printed text), so a real
    `usher search --mode fused` here always *degrades* -- which is a genuine
    case and is the one below this. It is not the case that exercises FUSED
    with zero coverage, and the two print different sentences on purpose. The
    fake supplies a vector and nothing else; relevance is never asserted
    against it (`tests/fakes/embedding.py`'s own docstring forbids it).
    """

    async def _fake(settings: Settings, *, report: bool = True) -> tuple[FakeEmbedder, object]:
        return FakeEmbedder(model_name=settings.embedding_model), nothing

    monkeypatch.setattr("usher.cli.embedder", _fake)


async def test_search_reports_semantic_coverage_and_moves_when_something_is_embedded(
    cli_settings: Settings, clean_search: None, a_model: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fused search over a catalog with no vectors says so rather than serving quietly.

    The wrong implementation is a `_search` that prints the rows and stops: such a
    search returns a perfectly plausible ranked list -- no error, no empty result, no
    log line -- and an operator cannot tell it from a working hybrid search. The
    coverage figure is the only thing that says so.

    **Asserts the figure *moves*, not merely that it is printed**, because a
    `_search` that hardcoded `semantic_coverage=0.000` passes the first half
    alone. Coverage is the fraction of the *filtered population* that had a
    vector, so seeding one embedding of two titles has to read 0.500 and not
    1.000 -- the two agree exactly when every returned hit had one, which is
    the case a green test is most likely to have used.
    """
    first, second = _searchable("The Quiet Vacuum"), _searchable("The Second Vacuum")
    await _seed_searchable(cli_settings, [first, second])

    await _search(cli_settings, query="vacuum", mode="fused", limit=5, filters=SearchFilters())
    before = capsys.readouterr().out
    assert "semantic_coverage=0.000" in before, before
    assert "usher index --backfill" in before, before
    assert str(first.id) in before and str(second.id) in before, before

    async with _session_for(cli_settings) as session:
        pipeline = build_pipeline(session, settings=cli_settings)
        vector = (await FakeEmbedder().embed(["The Quiet Vacuum"]))[0]
        await pipeline.embeddings.upsert_many(
            [
                TitleEmbeddingUpsert(
                    title_id=first.id,
                    embedding=tuple(vector),
                    model_name=cli_settings.embedding_model,
                    source_fingerprint="fingerprint",
                )
            ]
        )
        await session.commit()

    await _search(cli_settings, query="vacuum", mode="fused", limit=5, filters=SearchFilters())
    after = capsys.readouterr().out
    assert "semantic_coverage=0.500" in after, after
    assert "usher index --backfill" not in after, after


async def test_search_says_the_deployment_has_no_model_rather_than_no_embeddings(
    cli_settings: Settings, clean_search: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two problems that present identically and need different fixes.

    `USHER_EMBEDDING_ENABLED` is false in this environment, so a FUSED request
    is *degraded* -- served as full-text because there is no model at all --
    and the fix is an extra plus a setting, not `usher index`. A single
    warning for both cases sends an operator to the wrong one half the time,
    which is exactly why `SearchAnswer` carries `requested_mode` beside
    `mode`.
    """
    await _seed_searchable(cli_settings, [_searchable("The Quiet Vacuum")])
    await _search(cli_settings, query="vacuum", mode="fused", limit=5, filters=SearchFilters())
    printed = capsys.readouterr().out
    assert "mode=full_text" in printed, printed
    assert "USHER_EMBEDDING_ENABLED" in printed, printed
    assert "usher index --backfill" not in printed, printed


async def test_semantic_search_without_a_model_refuses_rather_than_narrowing(
    cli_settings: Settings, clean_search: None
) -> None:
    """`--mode semantic` asks the one question full-text cannot answer.

    A silent narrowing would hand back a plausible answer to a different question, so
    it is `SystemExit` with a sentence naming the way out -- the treatment `_as_uuid`
    gives a bad id.
    """
    await _seed_searchable(cli_settings, [_searchable("The Quiet Vacuum")])
    with pytest.raises(SystemExit, match="embedding model"):
        await _search(
            cli_settings, query="vacuum", mode="semantic", limit=5, filters=SearchFilters()
        )


async def test_search_says_no_match_rather_than_printing_nothing(
    cli_settings: Settings, clean_search: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty stdout reads as a crash, and this command still has coverage to print."""
    await _search(
        cli_settings,
        query="zzznothingmatchesthis",
        mode="full_text",
        limit=5,
        filters=SearchFilters(),
    )
    printed = capsys.readouterr().out
    assert "no match" in printed
    assert "results=0" in printed


async def test_a_cli_search_leaves_a_search_queries_row_behind_the_process(
    cli_settings: Settings, clean_slate: None, clean_search: None
) -> None:
    """The root that would lose the row, where "durable" means what a session cannot fake.

    `cli._session_for` yields a session and disposes the engine **without ever
    committing**, so a `search_queries` row left for the caller is rolled back on the
    way out and `usher search` records nothing, silently. What makes that invisible in
    every other file is that `api/deps.get_session` *does* commit -- so a service
    leaning on its caller looks correct on the route and is wrong here.

    Read back through a session opened **after** `_search` returned and its engine was
    disposed: nothing of the writer's is still open. The household is the same
    singleton `usher search` resolved, and the row's presence proves the household row
    committed too -- `ensure_default_user` only flushes, and `search_queries.user_id`
    is a real foreign key.
    """
    await _seed_searchable(cli_settings, [_searchable("The Quiet Vacuum")])

    await _search(cli_settings, query="vacuum", mode="full_text", limit=5, filters=SearchFilters())

    async with _session_for(cli_settings) as reader:
        rows = (
            await reader.execute(
                text(
                    "SELECT q.query, q.mode, q.result_count, q.played, q.clicked_title_id, "
                    "u.name FROM search_queries q JOIN users u ON u.id = q.user_id"
                )
            )
        ).all()

    assert [(one.query, one.mode, one.result_count) for one in rows] == [("vacuum", "full_text", 1)]
    assert [(one.played, one.clicked_title_id) for one in rows] == [(False, None)]
    assert [one.name for one in rows] == ["default"]


@pytest.mark.parametrize("tier", [tier.value for tier in SuggestTier])
async def test_suggest_finds_a_title_by_a_prefix_of_its_name(
    cli_settings: Settings, clean_search: None, capsys: pytest.CaptureFixture[str], tier: str
) -> None:
    """The type-ahead path end to end through the real indexes, and with **no model loaded**.

    `SuggestIndex` is its own port precisely because this tier serves the whole catalog
    without one.

    **Both tiers, because `build_pipeline` now constructs two of them and only
    a real request can say that both resolved.** A `build_search_service` that
    handed the trigram index to both slots passes every unit case in the
    project -- the fakes are two objects either way -- and fails here only if
    the statement each tier issues is really run against the real schema.
    `PostgresPrefixSuggestIndex` reads `ix_titles_name_lower_prefix`.
    """
    title = _searchable("The Quiet Vacuum")
    await _seed_searchable(cli_settings, [title])
    await _suggest(cli_settings, prefix="The Quiet Vacu", limit=5, tier=tier)
    printed = capsys.readouterr().out
    assert str(title.id) in printed, printed


async def test_every_search_command_prints_and_never_logs(
    cli_settings: Settings, clean_search: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """`cli._print_home_report`'s rule, asserted rather than followed."""
    await _seed_searchable(cli_settings, [_searchable("The Quiet Vacuum")])
    sink: list[str] = []
    handler = logger.add(sink.append, level="DEBUG")
    try:
        for mode in ("full_text", "fused"):
            await _search(cli_settings, query="vacuum", mode=mode, limit=5, filters=SearchFilters())
        await _suggest(cli_settings, prefix="quiet", limit=5, tier=SuggestTier.FUZZY.value)
        await _similar(cli_settings, title_id=new_id(), limit=5, rebuild=False)
    finally:
        logger.remove(handler)
    assert capsys.readouterr().out, "the commands printed nothing at all"
    assert sink == [], f"a search command logged instead of printing: {sink}"


async def test_similar_says_whether_the_neighbours_were_ever_computed(
    cli_settings: Settings, clean_search: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """`title_neighbors` is a batch artefact, so an empty answer has two causes.

    Only one of them is a fact about the title. The wrong implementation prints one
    message for both, and it sends an operator to look at the wrong thing exactly half
    the time: "no neighbours for this title" means run nothing, and "no neighbours have
    ever been computed" means run `usher similar --rebuild`. Freshness here is a
    whole-artefact age rather than a per-row fingerprint
    (`TitleNeighborRepository.computed_at`), which is why the distinction has to be
    made in the command rather than derived from a row.
    """
    seed, other = _searchable("The Quiet Vacuum"), _searchable("Vane 4417")
    await _seed_searchable(cli_settings, [seed, other])

    await _similar(cli_settings, title_id=seed.id, limit=5, rebuild=False)
    assert "no neighbours have ever been computed" in capsys.readouterr().out

    # A row for *some other* seed, so the table has an age while this title
    # still has nothing -- which is the state the two messages differ on.
    async with _session_for(cli_settings) as session:
        pipeline = build_pipeline(session, settings=cli_settings)
        await pipeline.neighbors.replace(
            [other.id],
            [ScoredNeighbor(title_id=other.id, neighbor_title_id=seed.id, score=0.5, rank=0)],
            blend_fingerprint=_FP,
        )
        await session.commit()

    await _similar(cli_settings, title_id=seed.id, limit=5, rebuild=False)
    printed = capsys.readouterr().out
    assert "no neighbours for this title" in printed, printed
    assert "have ever been computed" not in printed, printed


async def test_similar_with_no_arguments_reports_the_whole_tables_age_and_stale_count(
    cli_settings: Settings, clean_search: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The staleness line is a **whole-table** count, not a per-title one."""
    seed, other = _searchable("The Quiet Vacuum"), _searchable("Vane 4417")
    await _seed_searchable(cli_settings, [seed, other])

    await _similar(cli_settings, title_id=None, limit=5, rebuild=False)
    empty = capsys.readouterr().out
    assert "no neighbours have ever been computed" in empty, empty
    # The premise, and it is the trap this case is built around: an empty table
    # answers zero stale, so the sentence above has to be the one that fires.
    assert "disagrees with the running blend" not in empty, empty

    current = blend_fingerprint(embedding_model=cli_settings.embedding_model)
    stamped = datetime.now(UTC) - timedelta(hours=5)
    async with _session_for(cli_settings) as session:
        pipeline = build_pipeline(session, settings=cli_settings)
        await pipeline.neighbors.replace(
            [seed.id],
            [ScoredNeighbor(title_id=seed.id, neighbor_title_id=other.id, score=0.5, rank=0)],
            blend_fingerprint=current,
        )
        await session.execute(text("UPDATE title_neighbors SET computed_at = :at"), {"at": stamped})
        await session.commit()

    await _similar(cli_settings, title_id=None, limit=5, rebuild=False)
    fresh = capsys.readouterr().out
    assert stamped.isoformat() in fresh, fresh
    assert "5.0h old" in fresh, fresh
    assert "no neighbour row disagrees with the running blend" in fresh, fresh

    # One row under a blend that is not the running one. The age line stays --
    # neither read subsumes the other -- and the count is the one that moves.
    async with _session_for(cli_settings) as session:
        pipeline = build_pipeline(session, settings=cli_settings)
        await pipeline.neighbors.replace(
            [other.id],
            [ScoredNeighbor(title_id=other.id, neighbor_title_id=seed.id, score=0.5, rank=0)],
            blend_fingerprint=_FP,
        )
        await session.commit()

    await _similar(cli_settings, title_id=None, limit=5, rebuild=False)
    stale = capsys.readouterr().out
    assert "1 neighbour rows were computed under a different blend" in stale, stale
    assert "no neighbour row disagrees" not in stale, stale
    assert stamped.isoformat() in stale, stale


def _stored_row(
    seed: Title,
    cards: Sequence[Title],
    *,
    sources: frozenset[CardSource],
    built_at: datetime,
    attempted_at: datetime,
    outcome: SeedRowOutcome = SeedRowOutcome.BUILT,
) -> SeedRow:
    return SeedRow(
        seed_title_id=seed.id,
        cards=tuple(SeedRowCard(title_id=one.id, sources=sources) for one in cards),
        built_at=built_at,
        built_recipe="b" * 32,
        attempted_at=attempted_at,
        attempt_outcome=outcome,
        attempt_recipe="b" * 32,
    )


async def test_similar_prints_a_stored_row_beside_the_neighbours(
    cli_settings: Settings,
    clean_slate: None,
    clean_search: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The read form shows the seed's stored record after its neighbours, from the table.

    The sources are stored sorted and joined (`close+named`) and printed the same way,
    and the latest attempt is a failure over an earlier build, so `outcome`,
    `attempted_at` and `built_at` each have a different value to print.
    """
    seed, neighbour = _searchable("The Quiet Vacuum"), _searchable("Vane 4417")
    mates = [_searchable(f"Cardmate {index}") for index in range(MIN_SEED_ROW_CARDS)]
    built, attempted = (
        datetime(2026, 11, 1, 9, 30, tzinfo=UTC),
        datetime(2026, 11, 8, 4, 0, tzinfo=UTC),
    )
    assert built != attempted, "the premise: the build and the later attempt are two instants"
    await _seed_searchable(cli_settings, [seed, neighbour, *mates])
    async with _session_for(cli_settings) as session:
        pipeline = build_pipeline(session, settings=cli_settings)
        await pipeline.neighbors.replace(
            [seed.id],
            [ScoredNeighbor(title_id=seed.id, neighbor_title_id=neighbour.id, score=0.5, rank=0)],
            blend_fingerprint=_FP,
        )
        await pipeline.seed_rows.save(
            _stored_row(
                seed,
                mates,
                sources=frozenset({CardSource.NAMED, CardSource.CLOSE}),
                built_at=built,
                attempted_at=attempted,
                outcome=SeedRowOutcome.TOO_FEW,
            )
        )
        await session.commit()

    await _similar(cli_settings, title_id=seed.id, limit=5, rebuild=False)

    lines = capsys.readouterr().out.splitlines()
    neighbour_line = f"0.500  Vane 4417 (2021)  {neighbour.id}"
    assert neighbour_line in lines, lines
    assert "outcome: too_few" in lines, lines
    assert f"attempted_at: {attempted.isoformat()}" in lines, lines
    assert f"built_at: {built.isoformat()}" in lines, lines
    assert "cards: 8" in lines, lines
    assert [one for one in lines if one.endswith("[close+named]")] == [
        f"{index:>2}. Cardmate {index - 1} (2021) [close+named]"
        for index in range(1, MIN_SEED_ROW_CARDS + 1)
    ]
    assert lines.index(neighbour_line) < lines.index("outcome: too_few"), "neighbours come first"


async def test_similar_prints_no_record_for_a_title_with_no_stored_row(
    cli_settings: Settings,
    clean_slate: None,
    clean_search: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The neighbours alone, as before, when the seed has no record: no empty `outcome:` block."""
    seed, neighbour = _searchable("The Quiet Vacuum"), _searchable("Vane 4417")
    await _seed_searchable(cli_settings, [seed, neighbour])
    async with _session_for(cli_settings) as session:
        pipeline = build_pipeline(session, settings=cli_settings)
        await pipeline.neighbors.replace(
            [seed.id],
            [ScoredNeighbor(title_id=seed.id, neighbor_title_id=neighbour.id, score=0.5, rank=0)],
            blend_fingerprint=_FP,
        )
        await session.commit()

    await _similar(cli_settings, title_id=seed.id, limit=5, rebuild=False)

    printed = capsys.readouterr().out
    assert f"0.500  Vane 4417 (2021)  {neighbour.id}" in printed, printed
    assert "outcome:" not in printed, printed


async def test_similar_build_row_stores_the_row_and_prints_it(
    cli_settings: Settings,
    clean_slate: None,
    clean_search: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--build-row` through the real service and tables: stored, ledgered, printed, read back.

    The model's answer names nine catalog titles in an order that is not their id order,
    so the printed positions are the model's. No provider and no embeddings, so every
    card is `named`. The stored record is read through a fresh session, which is what a
    bare `usher similar <id>` afterwards would print.
    """
    seed = _searchable("The Quiet Vacuum")
    named = [_searchable(f"Cardmate {index}") for index in range(9)]
    order = [named[index] for index in (5, 2, 8, 0, 7, 3, 6, 1, 4)]
    assert [one.id for one in order] != sorted(one.id for one in order), "model order is not id"
    client = FakeLLMClient.returning(
        {"films": [{"title": one.name, "year": one.year} for one in order]}
    )
    closed: list[str] = []

    async def _client(
        settings: Settings, *, report: bool = True
    ) -> tuple[FakeLLMClient, AsyncCloser]:
        async def aclose() -> None:
            closed.append("client")

        return client, aclose

    async def _no_provider(settings: Settings) -> tuple[None, AsyncCloser]:
        return None, nothing

    monkeypatch.setattr("usher.cli.llm_client", _client)
    monkeypatch.setattr("usher.cli.metadata_provider", _no_provider)
    await _seed_searchable(cli_settings, [seed, *named])

    await _similar(cli_settings, title_id=seed.id, limit=5, rebuild=False, build_row=True)

    assert len(client.calls) == 1
    assert closed == ["client"]
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"seed: The Quiet Vacuum (2021) {seed.id}"
    assert "outcome: built" in lines, lines
    assert "cards: 9" in lines, lines
    assert [one for one in lines if one.endswith("[named]")] == [
        f"{position:>2}. {one.name} (2021) [named]" for position, one in enumerate(order, start=1)
    ]
    async with _session_for(cli_settings) as session:
        stored = (await build_pipeline(session, cli_settings).seed_rows.list_for([seed.id]))[
            seed.id
        ]
        ledger = (
            await session.execute(
                text("SELECT ok FROM llm_calls WHERE purpose = 'because_you_watched'")
            )
        ).all()
    assert [card.title_id for card in stored.cards] == [one.id for one in order]
    assert stored.attempt_outcome is SeedRowOutcome.BUILT
    assert [tuple(one) for one in ledger] == [(True,)]


async def test_the_whole_table_report_prints_and_never_logs(
    cli_settings: Settings, clean_search: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """`cli._print_home_report`'s rule again, for the argumentless form.

    `test_every_search_command_prints_and_never_logs` above drives the per-title form
    and cannot reach this one. With `USHER_LOG_JSON=true` -- the default -- a report
    routed through loguru is a JSON envelope wrapped around a sentence.
    """
    sink: list[str] = []
    handler = logger.add(sink.append, level="DEBUG")
    try:
        await _similar(cli_settings, title_id=None, limit=5, rebuild=False)
    finally:
        logger.remove(handler)
    assert capsys.readouterr().out, "the whole-table report printed nothing at all"
    assert sink == [], f"the whole-table report logged instead of printing: {sink}"


async def test_home_composes_a_screen_against_an_empty_database(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """PRD 08's operator rule, and the arithmetic it is hunting.

    The failure here is not a missing row -- it is that the taste centroid is a
    mean, and the mean of zero embeddings is `0/0`. An empty household is a
    fact rather than an error, so this exits 0 and prints a report in which
    every provider proposed nothing.

    **Driven against real Postgres rather than as a unit case**: every command
    coroutine in `usher.cli` takes a `Settings` and opens its own engine through
    `_session_for`, and "every operator command has to work against an empty database"
    is exactly the claim a fake database cannot make.
    """
    await _home(cli_settings, limit=10, repeat=1)

    out = capsys.readouterr().out
    assert "10 providers, 10 proposed nothing" in out
    assert "screen: 0 rows, 0 cards" in out
    # The other direction of the same line, and the control for the case below:
    # on a virgin `row_provider_settings` every provider composes, so "none" is
    # what an operator reads when the empty screen is *not* a toggle's doing.
    assert "disabled by an operator: none (0 of 10 registered" in out


async def test_home_prints_a_line_for_a_provider_that_proposed_nothing(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """An absent provider and a silent one are two states the report must distinguish.

    A report that drops the silent ones makes them indistinguishable from unregistered
    ones -- which is exactly how a provider left out of `ROW_PROVIDERS` survives
    review. Kills a report built by iterating the *proposals* rather than the registry.
    Asserted by name for every one of the **ten**, because a count is satisfied by a
    report printing one provider ten times.

    **A superset passes this case**, which is why each is named: a report that grew a
    line nothing looked at is the same shape as one dropping a silent provider,
    arriving from the other direction. The count in
    `test_home_composes_a_screen_against_an_empty_database` above is what catches that,
    so the two cases are load-bearing together and neither is on its own.
    """
    await _home(cli_settings, limit=10, repeat=1)

    lines = capsys.readouterr().out.splitlines()
    for slug in (
        "continue-watching",
        "next-up",
        "recently-added",
        "rediscover",
        "because-you-watched",
        "franchise",
        "genre-affinity",
        "seasonal",
        "people",
        "curated",
    ):
        assert any(line.startswith(slug) and " 0 " in line for line in lines), slug


async def test_home_prints_a_cold_and_a_warm_composition(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The only reading of the cache this command gives.

    A `--repeat` served out of the warm cache would report a number near zero and mean
    nothing, so each repeat clears the cache and the warm read is timed once,
    separately, and labelled.

    The threshold line is asserted too: a boundary call that promises a number and
    prints none is a boundary call nobody can act on.
    """
    await _home(cli_settings, limit=10, repeat=3)

    out = capsys.readouterr().out
    assert "compose (cold)" in out
    assert "over 3 run(s)" in out
    assert "compose (warm, from cache)" in out
    assert "p95 > 400 ms" in out
    # **Every repeat is cold**, and this is what says so: without the clear,
    # runs 2 and 3 are screen-cache hits, the last report carries no providers
    # at all, and the table above it is empty -- a measurement that silently
    # became a benchmark of a dict.
    assert "seasonal" in out, "the last run was a cache hit, so --repeat measured the cache"


async def test_home_omits_a_disabled_provider_and_names_the_ones_switched_off(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A setting honoured by one composition root and not the other is two products."""
    async with _session_for(cli_settings) as session:
        await build_pipeline(session, settings=cli_settings).row_provider_settings.set_enabled(
            "seasonal", enabled=False
        )
        await session.commit()

    await _home(cli_settings, limit=10, repeat=1)

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert not any(line.startswith("seasonal") for line in lines), out
    assert any(line.startswith("recently-added") for line in lines), out
    assert "9 providers, 9 proposed nothing" in out
    assert "disabled by an operator: seasonal (1 of 10 registered" in out


async def test_home_prints_and_never_logs_its_answer(
    cli_settings: Settings, clean_slate: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The split every command in this module makes.

    `loguru` output is operational and goes to a sink an operator may not be reading; a
    command's answer is stdout, which is what gets piped.
    """
    await _home(cli_settings, limit=10, repeat=1)

    assert capsys.readouterr().out.strip()


# --------------------------------------------------------------- usher curate **Driven
# against real Postgres for the reason `usher home`'s cases are**: the command coroutine
# takes a `Settings` and builds its own engine, its own pipeline and its own
# `CurationService` through `_session_for`, so the three arms below are the only place
# that wiring is executed at all.

_CURATE_MARK = "cli-curate"

#: `curation_validate.DEFAULT_MIN_CARDS`, which is what a kept row needs. Not
#: imported as a bound to compare against -- the fixtures below are *built*
#: from it, so a change to the floor changes what these cases seed rather than
#: silently making them assert a row the validator would now discard.
_CARDS = 5


def _curatable(name: str) -> Title:
    """One candidate.

    No `media_items` row, deliberately: ownership is a *sort key* in
    `list_unwatched_candidates` and never a filter, so an unowned title is an eligible
    candidate and seeding a library would test the ordering instead of the wiring.
    """
    return Title(kind=TitleKind.MOVIE, name=name, sort_name=_CURATE_MARK, year=2021)


async def _seed_candidates(settings: Settings, count: int) -> list[Title]:
    titles = [_curatable(f"An Invented Film {index}") for index in range(count)]
    async with _session_for(settings) as session:
        pipeline = build_pipeline(session, settings)
        for title in titles:
            await pipeline.titles.add(title)
        await session.commit()
    return titles


def _completion(handles: Sequence[int]) -> dict[str, Any]:
    """One shelf, addressed by handle.

    Written through the validator's own four exported key constants rather than by
    retyping `"rows"`/`"item_ids"`: a fixture saying `ids` and a reader saying
    `item_ids` is a case that asserts a 100% drop and calls it coverage.
    """
    return {
        ROWS_KEY: [
            {
                TITLE_KEY: "Slow-burn sci-fi for a rainy night",
                REASON_KEY: "Because this household finished three of these.",
                ITEM_IDS_KEY: list(handles),
            }
        ]
    }


@pytest.fixture
def scripted_llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLMClient:
    """`composition.llm_client` replaced with one that answers on a script.

    Substituted on `usher.cli` rather than on `usher.composition`, which is
    where `_curate` looks it up -- and returning the fake's own `aclose` so a
    case can see whether the command released the process resource it built.
    """
    client = FakeLLMClient()

    async def _factory(
        settings: Settings, *, report: bool = True
    ) -> tuple[FakeLLMClient, Callable[[], Awaitable[None]]]:
        return client, client.aclose

    monkeypatch.setattr("usher.cli.llm_client", _factory)
    return client


@pytest_asyncio.fixture
async def clean_curation(cli_settings: Settings) -> AsyncIterator[None]:
    await _purge_curation(cli_settings)
    yield
    await _purge_curation(cli_settings)


async def _purge_curation(settings: Settings) -> None:
    async with _session_for(settings) as session:
        for statement in (
            # The ledger carries no `user_id` -- `generation_id` is its only
            # correlation key -- so a committing curate case has to clear the
            # whole table rather than scope a delete by household.
            "DELETE FROM llm_calls",
            # `search_queries` does **not** cascade from `users` -- it is the
            # one `ON DELETE RESTRICT` reference to that table -- so it goes
            # first or the delete below fails on a foreign key.
            "DELETE FROM search_queries",
            # `curated_rows` and the stored taste profile both cascade from
            # `users`, so this one delete reaches everything the run wrote for
            # the household.
            "DELETE FROM users WHERE name = 'default'",
        ):
            await session.execute(text(statement))
        await session.execute(
            text("DELETE FROM titles WHERE sort_name = :mark"), {"mark": _CURATE_MARK}
        )
        await session.commit()


async def test_curate_against_an_empty_database_says_so_and_buys_nothing(
    cli_settings: Settings,
    clean_slate: None,
    clean_curation: None,
    scripted_llm: FakeLLMClient,
) -> None:
    """PRD 08's operator rule, on the one command in this project that spends money.

    An empty catalog produces an empty candidate pool, and
    `CurationService.generate` refuses it *before the client is touched* --
    which is the whole of why this case can exist in a suite that opens no
    socket. Four things are asserted and the last three are the ones with
    teeth:

    - the operator gets a sentence rather than sixty frames;
    - **the sentence names nothing an operator cannot look up**;
    - **nothing was attempted**, so `complete_json` was never called. A
      generation for a household with nothing to recommend is a charge with a
      guaranteed empty answer;
    - **nothing was billed.** This is the one path that writes no `llm_calls`
      row at all, and the rule the service implements is
      `record()` on every path that *attempted* a call -- a row here would be
      spend an operator has to explain away.
    """
    with pytest.raises(SystemExit) as exit_info:
        await _curate(cli_settings)

    message = str(exit_info.value)
    assert "the candidate pool is empty" in message, message
    assert "Traceback" not in message, message
    # The fact none of the raised messages carries and every operator asks
    # first, on the run where the screen looks unchanged.
    assert "previous rows still stand" in message, message
    # The sentence must not reduce to the household's uuid, which the raise
    # carries as its `detail`.
    assert re.search(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", message) is None, message
    assert scripted_llm.calls == [], "an empty catalog bought a completion"
    assert scripted_llm.closed == 1, "the command did not release the client it built"
    async with _session_for(cli_settings) as session:
        billed = (await session.execute(text("SELECT count(*) FROM llm_calls"))).scalar_one()
    assert int(billed) == 0, "an empty catalog was billed for a completion"


async def test_curate_writes_a_generation_and_reports_what_it_bought(
    cli_settings: Settings,
    clean_slate: None,
    clean_curation: None,
    scripted_llm: FakeLLMClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The whole path, end to end and through the real wiring.

    Pool → prompt → one completion → validate → `replace_for_user` → ledger → one
    commit.

    **The pool size is asserted as a number larger than what was kept**, which
    is the property `CurationReport` carries it for: a command that summed the
    rows it was handed would print `5` for a generation chosen from ten
    candidates, and the ratio is what an operator reads to decide whether the
    pool is big enough. Asserted as an inequality rather than as `10` because
    this file commits against a session-scoped container and the catalog is not
    this case's to own.

    The two rows the run has to leave behind are checked in the database rather
    than in the output -- a report is what the command *said*, and PRD 10's
    dashboard 5 is `llm_calls JOIN curated_rows USING (generation_id)`.
    """
    await _seed_candidates(cli_settings, 10)
    scripted_llm.responses.append(_completion(range(1, _CARDS + 1)))
    scripted_llm.usages.append(
        usage(
            model="served/actually-2",
            tokens_in=4_812,
            tokens_out=391,
            cost_usd=Decimal("0.00042100"),
            latency_ms=2_314,
        )
    )

    await _curate(cli_settings)

    out = capsys.readouterr().out
    pool = int(re.search(r"pool: (\d+) candidates", out).group(1))  # type: ignore[union-attr]
    assert pool >= 10, out
    assert pool > _CARDS, "the pool size was the kept-card count, not the pool"
    assert f"kept: 1 row, {_CARDS} cards" in out, out
    assert "Slow-burn sci-fi for a rainy night" in out, out
    for reason in DropReason:
        assert reason.value in out, f"{reason.value} is missing from the report: {out}"
    assert "4812 in, 391 out" in out, out
    assert "$0.00042100" in out, out
    assert "served/actually-2" in out, out
    assert len(scripted_llm.calls) == 1, "PRD 06's one completion per household per run"

    async with _session_for(cli_settings) as session:
        rows = (
            await session.execute(
                text("SELECT slug, generation_id FROM curated_rows ORDER BY position")
            )
        ).all()
        ledger = (
            await session.execute(text("SELECT ok, error, generation_id FROM llm_calls"))
        ).all()
    assert [row.slug for row in rows] == ["curated-1"]
    assert len(ledger) == 1
    assert ledger[0].ok is True and ledger[0].error is None
    # One commit covering both writes, so PRD 10's join never sees a screen
    # with no cost attributed to it.
    assert ledger[0].generation_id == rows[0].generation_id


async def test_curate_says_what_it_dropped_when_nothing_survived(
    cli_settings: Settings,
    clean_slate: None,
    clean_curation: None,
    scripted_llm: FakeLLMClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The call worked, the money is spent, and the generation produced nothing."""
    await _seed_candidates(cli_settings, 10)
    invented = range(9001, 9001 + _CARDS)
    scripted_llm.responses.append(_completion(invented))

    with pytest.raises(SystemExit) as exit_info:
        await _curate(cli_settings)

    message = str(exit_info.value)
    assert f"{DropReason.NOT_IN_POOL.value}={_CARDS}" in message, message
    assert f"{DropReason.ROW_TOO_SHORT.value}=1" in message, message
    assert "previous rows still stand" in message, message
    assert "nothing was written" not in message, message
    assert "Traceback" not in message, message
    # Nothing the model wrote reaches the screen on this path: the heading was
    # the model's prose and the tally is numbers and label names.
    assert "Slow-burn sci-fi" not in message, message
    assert capsys.readouterr().out == "", "a rejected generation printed a report"

    async with _session_for(cli_settings) as session:
        kept = (await session.execute(text("SELECT count(*) FROM curated_rows"))).scalar_one()
        ledger = (await session.execute(text("SELECT ok, error FROM llm_calls"))).all()
    assert int(kept) == 0, "a generation that validated to nothing replaced the household's rows"
    assert len(ledger) == 1, "the call was billed and the ledger has to say so"
    assert ledger[0].ok is False
    assert f"{DropReason.NOT_IN_POOL.value}={_CARDS}" in ledger[0].error


async def test_curate_says_a_pool_below_the_card_floor_cannot_fill_one_row(
    cli_settings: Settings,
    clean_slate: None,
    clean_curation: None,
    scripted_llm: FakeLLMClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The card floor, end to end and with nothing between the guard and the screen.

    `curation_validate._row` discards a row carrying fewer than `DEFAULT_MIN_CARDS`
    *distinct* cards, so a catalog of four cannot produce one surviving row however
    good the completion is -- and without the guard the household pays a completion to
    find that out, every night.

    **The premise is the second arm, and it is why `calls == []` means
    anything.** A fake with nothing scripted, a household that never reached
    the service, and a catalog of zero all produce an empty `calls` list;
    what distinguishes the guard is that the *same* fixture, one title richer,
    buys exactly one completion. So this case seeds four, asserts the refusal
    bought nothing and was billed nothing, then seeds a fifth and asserts the
    call it declined to make a moment ago now happens.

    The scripted response is left in place across both arms deliberately: on
    the first the client is never asked for it, on the second it is, and a
    fixture that only became answerable for the second arm would be asserting
    an empty deque rather than a guard.
    """
    scripted_llm.responses.append(_completion(range(1, _CARDS + 1)))
    seeded = await _seed_candidates(cli_settings, _CARDS - 1)
    async with _session_for(cli_settings) as session:
        household = await ensure_default_user(session)
        await session.commit()
        pool = await build_pipeline(session, cli_settings).titles.list_unwatched_candidates(
            household, limit=cli_settings.curation_pool_size
        )
    assert len(pool) == len(seeded) == _CARDS - 1, (
        "the premise: the pool this command will read holds four candidates, so it is "
        f"the card floor and not the empty-pool guard that refuses ({len(pool)})"
    )

    with pytest.raises(SystemExit) as exit_info:
        await _curate(cli_settings)

    message = str(exit_info.value)
    assert f"{_CARDS - 1} candidates" in message, message
    assert f"at least {_CARDS}" in message, message
    # The empty pool is the other arm of the same guard and has its own
    # sentence; reading this one as that one would hide the count entirely.
    assert "empty" not in message, message
    assert "previous rows still stand" in message, message
    assert "Traceback" not in message, message
    assert re.search(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", message) is None, message
    assert scripted_llm.calls == [], "a pool that cannot fill one row bought a completion"
    assert capsys.readouterr().out == "", "a refused generation printed a report"
    async with _session_for(cli_settings) as session:
        billed = (await session.execute(text("SELECT count(*) FROM llm_calls"))).scalar_one()
    assert int(billed) == 0, "a pool that cannot fill one row was billed for a completion"

    await _seed_candidates(cli_settings, 1)
    await _curate(cli_settings)

    assert len(scripted_llm.calls) == 1, (
        "the premise: this fixture can buy a completion, so the empty list above "
        "is the guard and not the harness"
    )
    assert f"pool: {_CARDS} candidates" in capsys.readouterr().out


async def test_work_parks_a_curate_job_whose_pool_cannot_fill_one_row(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
    clean_slate: None,
    clean_curation: None,
    cli_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The disposition, asserted rather than described.

    Driven with this file's seeding helpers, which is why a `usher work` case lives in
    the `usher curate` section.
    """
    seeded = await _seed_candidates(cli_settings, _CARDS - 1)
    monkeypatch.setenv("USHER_DATABASE_URL", postgres_url)
    monkeypatch.setenv("USHER_SECRET_KEY", "0" * 32)
    monkeypatch.setenv("USHER_LLM_ENABLED", "true")
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.llm_enabled is True, "the premise: the fixture really turned it on"
    household = new_id()
    async with _session_for(settings) as session:
        pipeline = build_pipeline(session, settings)
        pool = await pipeline.titles.list_unwatched_candidates(
            household, limit=settings.curation_pool_size
        )
        assert len(pool) == len(seeded) == _CARDS - 1, (
            "the premise: the pool this handler will read holds four candidates, so it "
            f"is the card floor and not the empty-pool guard that refuses ({len(pool)})"
        )
        await pipeline.queue.enqueue(
            [JobRequest(kind=JobKind.CURATE, key=str(household), priority=JobPriority.BACKFILL)]
        )
        await session.commit()

    await _work(settings, once=True)

    assert "1 jobs" in capsys.readouterr().out
    async with _session_for(settings) as session:
        status = (
            await session.execute(
                text("SELECT status FROM jobs WHERE kind = 'curate' AND key = :k"),
                {"k": str(household)},
            )
        ).scalar_one()
        # The whole table: `llm_calls` carries no `user_id` -- `generation_id`
        # is its only correlation key -- and the purge fixtures empty it either
        # side.
        billed = (await session.execute(text("SELECT count(*) FROM llm_calls"))).scalar_one()
        written = (await session.execute(text("SELECT count(*) FROM curated_rows"))).scalar_one()
    assert status == "parked", "a pool below the card floor did not park"
    assert int(billed) == 0, "a pool that cannot fill one row was billed for a completion"
    assert int(written) == 0

    async with _session_for(settings) as session:
        again = await build_pipeline(session, settings).queue.enqueue(
            [JobRequest(kind=JobKind.CURATE, key=str(household), priority=JobPriority.BACKFILL)]
        )
        await session.commit()
    assert again == 0, "a parked curate job is not the permanent block this case claims"
    get_settings.cache_clear()
