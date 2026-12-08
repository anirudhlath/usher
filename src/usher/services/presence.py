"""PRD 03's presence pass: retract what a source stopped serving, read what Usher lacks."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import aclosing
from datetime import UTC, datetime
from itertools import batched
from typing import Any, Final

from loguru import logger
from opentelemetry import metrics
from pydantic import AwareDatetime

from usher.domain.source import Source
from usher.domain.sync import ABANDONED_ERROR, SyncRun, SyncRunKind, SyncRunStatus
from usher.ports.errors import PortAuthFailed, UsherPortError
from usher.ports.events import ClientEvent, ClientEventKind, EventPublisher
from usher.ports.ingest import AvailabilitySweepRefused
from usher.ports.repository import MediaItemRepository, SyncRunRepository
from usher.ports.source import SourceAdapter
from usher.services.heartbeat import beating
from usher.services.ingest import IngestService
from usher.services.reconcile import RETRACTION_ERROR_CODE
from usher.services.retraction import confirmed_gone, retract_confirmed
from usher.services.run_closing import close_cancelled, close_failed

_meter = metrics.get_meter("usher.sync")
_repairs = _meter.create_counter(
    "usher.sync.repairs",
    unit="1",
    description="Rows a presence pass retracted, created or restored, by source and kind",
)

#: Rows of the source's own read per `availability_page`, with a commit after each.
ROWS_PER_READ: Final = 10_000
#: Ids per removal retraction, and per `confirm_gone` read of what Usher lacks.
IDS_PER_READ: Final = 1_000
#: `error_code` of a pass that found more to read than `max_items` allows.
READ_CEILING_ERROR_CODE: Final = "presence_read_ceiling"
#: `error_code` of a pass whose login the source rejected.
REJECTED_LOGIN_ERROR_CODE: Final = "rejected_login"

#: The lanes' gap close, run before the listing so the pass compares against fresh rows.
GapCloser = Callable[[Source, SourceAdapter], Awaitable[None]]


def _now() -> datetime:
    return datetime.now(UTC)


class _ReadCeiling(Exception):
    """More listed ids lack an available row than one pass may read."""


class _Tally:
    """One pass's run as last saved, and the committed counts its log line and counter report."""

    __slots__ = ("asked", "created", "gone", "listed", "read", "restored", "retracted", "run")

    def __init__(self, run: SyncRun) -> None:
        self.run = run
        self.listed = self.asked = self.gone = self.read = 0
        self.retracted = self.created = self.restored = 0


class PresencePass:
    def __init__(
        self,
        *,
        runs: SyncRunRepository,
        media_items: MediaItemRepository,
        ingest: IngestService,
        events: EventPublisher,
        commit: Callable[[], Awaitable[None]],
        rollback: Callable[[], Awaitable[None]],
        close_gap: GapCloser,
        max_retract_fraction: float,
        max_items: int,
        heartbeat_seconds: float = 60.0,
        rows_per_read: int = ROWS_PER_READ,
        ids_per_read: int = IDS_PER_READ,
        now: Callable[[], AwareDatetime] = _now,
    ) -> None:
        if rows_per_read < 1:
            raise ValueError(
                f"a presence pass reads at least one row at a time, not {rows_per_read}"
            )
        if ids_per_read < 1:
            raise ValueError(f"a presence pass reads at least one id at a time, not {ids_per_read}")
        self._runs = runs
        self._media_items = media_items
        self._ingest = ingest
        self._events = events
        self._commit = commit
        self._rollback = rollback
        self._close_gap = close_gap
        self._max_retract_fraction = max_retract_fraction
        self._max_items = max_items
        self._heartbeat_seconds = heartbeat_seconds
        self._rows_per_read = rows_per_read
        self._ids_per_read = ids_per_read
        self._now = now

    async def run(self, source: Source, adapter: SourceAdapter) -> SyncRun | None:
        """Pass over `source` once, and return its run.

        `None`, having asked and written nothing, when no full walk of the source has
        completed. Otherwise the run is `COMPLETED`, or `FAILED` with the counts it
        reached. Cancelled, it closes its run with `close_cancelled`, reports the repairs it
        had committed, and re-raises. Any other `Exception` it does not record as a
        failure closes the run `FAILED` as last committed, with the exception's text as
        its `error` and no `error_code`, reports the committed repairs, and is re-raised
        unlogged, for the caller to log.

        Never raises a `UsherPortError`.
        """
        if await self._runs.latest_completed_cursor(source.id, SyncRunKind.FULL) is None:
            logger.info(
                "not passing over {source}: no full walk of it has completed; "
                "run `usher sync` first",
                source=source.name,
            )
            return None
        now = self._now()
        await self._runs.close_abandoned(
            source.id, (SyncRunKind.PRESENCE,), now=now, error=ABANDONED_ERROR
        )
        tally = _Tally(
            SyncRun(
                source_id=source.id, kind=SyncRunKind.PRESENCE, started_at=now, heartbeat_at=now
            )
        )
        await self._runs.add(tally.run)
        await self._commit()
        try:
            try:
                await self._pass(source, adapter, tally)
                done = tally.run.evolve(status=SyncRunStatus.COMPLETED, finished_at=self._now())
            except (UsherPortError, _ReadCeiling) as exc:
                done = tally.run.evolve(
                    status=SyncRunStatus.FAILED,
                    error=str(exc),
                    error_code=_error_code(exc),
                    finished_at=self._now(),
                )
                logger.warning(
                    "{source}'s presence pass failed: {error}", source=source.name, error=str(exc)
                )
            await self._runs.save(done)
            await self._commit()
        except asyncio.CancelledError:
            await close_cancelled(
                self._runs,
                tally.run.id,
                rollback=self._rollback,
                commit=self._commit,
                source=source.name,
            )
            self._report(source, tally)
            raise
        except Exception as exc:
            await close_failed(
                self._runs,
                tally.run.id,
                error=str(exc) or type(exc).__name__,
                rollback=self._rollback,
                commit=self._commit,
                source=source.name,
            )
            self._report(source, tally)
            raise
        self._report(source, tally)
        return done

    async def _pass(self, source: Source, adapter: SourceAdapter, tally: _Tally) -> None:
        """Close the gap, list, compare, retract what is gone, then read what is missing."""
        await self._beat(tally)
        await self._close_gap(source, adapter)
        await self._beat(tally)
        listed = await self._beating(tally, _listed(adapter))
        tally.listed = len(listed)
        tally.run = tally.run.evolve(items_seen=len(listed))
        candidates, pending, retracted_listed, total = await self._compare(source, listed)
        # `pending` is the listing itself, every available row struck out by the compare.
        del listed
        if candidates and len(candidates) > total * self._max_retract_fraction:
            raise AvailabilitySweepRefused(
                would_retract=len(candidates), total=total, ceiling=self._max_retract_fraction
            )
        # Before the question, so a row a push stamps while the source answers is spared.
        asked_at = self._now()
        confirmation = await self._beating(
            tally, confirmed_gone(adapter, candidates, source=source.name, path="presence")
        )
        tally.asked, tally.gone = len(candidates), len(confirmation.gone)
        for chunk in batched(sorted(confirmation.gone), self._ids_per_read, strict=False):
            tally.retracted += await retract_confirmed(
                self._media_items,
                self._events,
                self._commit,
                source.id,
                chunk,
                unseen_since=asked_at,
            )
        tally.run = tally.run.evolve(items_retracted=tally.retracted)
        if self._max_items and len(pending) > self._max_items:
            raise _ReadCeiling(
                f"{len(pending)} listed ids have no available row, more than the "
                f"{self._max_items} USHER_PUSH_GAP_MAX_ITEMS lets one pass read; nothing was "
                f"read. Run `usher sync --kind full` for this source to read them"
            )
        for chunk in batched(sorted(pending), self._ids_per_read, strict=False):
            await self._read(source, adapter, tally, list(chunk), retracted_listed)

    async def _compare(
        self, source: Source, listed: set[str]
    ) -> tuple[set[str], set[str], set[str], int]:
        """The candidates, the pending ids, the retracted listed rows, and the rows read.

        Strikes every available listed row out of `listed` itself, so the pending ids it
        returns are that same set, and no copy of the listing is ever made.
        """
        candidates: set[str] = set()
        retracted_listed: set[str] = set()
        total = 0
        after: str | None = None
        while True:
            rows = await self._media_items.availability_page(
                source.id, after=after, limit=self._rows_per_read
            )
            # No transaction stays open between two reads.
            await self._commit()
            total += len(rows)
            for external_id, available in rows:
                if external_id not in listed:
                    if available:
                        candidates.add(external_id)
                elif available:
                    listed.discard(external_id)
                else:
                    retracted_listed.add(external_id)
            if len(rows) < self._rows_per_read:
                return candidates, listed, retracted_listed, total
            after = rows[-1][0]

    async def _read(
        self,
        source: Source,
        adapter: SourceAdapter,
        tally: _Tally,
        chunk: list[str],
        retracted_listed: set[str],
    ) -> None:
        """Read one chunk of what Usher lacks, store what is served, and say so."""
        # Before the read, the earliest stamp: a push removal during it still retracts.
        observed_at = self._now()
        answer = await self._beating(tally, adapter.confirm_gone(chunk))
        result = await self._ingest.ingest_batch(source.id, answer.served, observed_at=observed_at)
        # Told apart by what Usher held at the compare, so a row a push stores between
        # the compare and this read still counts.
        restored = sum(1 for one in answer.served if one.external_id in retracted_listed)
        tally.run = tally.run.evolve(
            items_matched=tally.run.items_matched + result.matched,
            items_unmatched=tally.run.items_unmatched + result.unmatched,
        )
        await self._runs.save(tally.run)
        await self._commit()
        tally.read += len(chunk)
        tally.restored += restored
        tally.created += len(answer.served) - restored
        for outcome in result.outcomes:
            if outcome.title_id is not None:
                await self._events.publish(
                    ClientEvent(
                        kind=ClientEventKind.TITLE_UPDATED,
                        title_id=outcome.title_id,
                        episode_id=outcome.episode_id,
                        data={"fields": ["availability"]},
                    )
                )

    async def _beat(self, tally: _Tally) -> None:
        """Move the run's heartbeat and commit it."""
        tally.run = tally.run.evolve(heartbeat_at=self._now())
        await self._runs.save(tally.run)
        await self._commit()

    async def _beating[T](self, tally: _Tally, work: Coroutine[Any, Any, T]) -> T:
        return await beating(work, lambda: self._beat(tally), every=self._heartbeat_seconds)

    @staticmethod
    def _report(source: Source, tally: _Tally) -> None:
        """The pass's counts, as one INFO line and on `usher.sync.repairs`, zeros included."""
        for kind, count in (
            ("retracted", tally.retracted),
            ("created", tally.created),
            ("restored", tally.restored),
        ):
            _repairs.add(count, {"source": source.name, "kind": kind})
        logger.info(
            "{source}'s presence pass: {listed} listed, {asked} asked, {gone} gone, "
            "{served} served, {read} read, {created} created, {restored} restored",
            source=source.name,
            listed=tally.listed,
            asked=tally.asked,
            gone=tally.gone,
            served=tally.asked - tally.gone,
            read=tally.read,
            created=tally.created,
            restored=tally.restored,
        )


async def _listed(adapter: SourceAdapter) -> set[str]:
    """Every id the source lists, each once however many pages name it."""
    listed: set[str] = set()
    async with aclosing(adapter.list_ids()) as pages:
        async for page in pages:
            listed.update(page)
    return listed


def _error_code(exc: Exception) -> str | None:
    if isinstance(exc, AvailabilitySweepRefused):
        return RETRACTION_ERROR_CODE
    if isinstance(exc, PortAuthFailed):
        return REJECTED_LOGIN_ERROR_CODE
    if isinstance(exc, _ReadCeiling):
        return READ_CEILING_ERROR_CODE
    return None
