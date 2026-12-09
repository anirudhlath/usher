"""PRD 03's presence job, `sync.presence`: a presence pass over each enabled source that is due."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from typing import Final

from loguru import logger
from pydantic import AwareDatetime

from usher.domain.source import Source
from usher.domain.sync import SyncRun, SyncRunKind, SyncRunStatus
from usher.ports.repository import SyncRunRepository
from usher.ports.scheduler import JobOutcome, ScheduledJob
from usher.ports.source import SourceAdapter
from usher.services.presence import REJECTED_LOGIN_ERROR_CODE

#: The job's name: a metric label and a span name, so it never changes.
PRESENCE_JOB_NAME: Final = "sync.presence"
#: The period while a connection's ask is stored.
ASKED_PERIOD: Final = timedelta(hours=1)
#: How long a source whose login was rejected waits before the job tries it again.
REJECTED_LOGIN_HOLD: Final = timedelta(days=1)

#: The kind `ages()` reports under.
_KIND: Final = "presence"
#: Sorts a source with no pass or walk before any time.
_NEVER: Final = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class PresenceUnit:
    """What one scope reaches: the sources, their runs, an adapter, and the pass."""

    sources: Callable[[], Awaitable[Sequence[Source]]]
    runs: SyncRunRepository
    open_adapter: Callable[[Source], Awaitable[SourceAdapter | None]]
    pass_over: Callable[[Source, SourceAdapter], Awaitable[SyncRun | None]]


PresenceScope = Callable[[], AbstractAsyncContextManager[PresenceUnit]]


class PresencePassFailed(Exception):
    """One or more sources' turns failed; the others still had theirs."""

    def __init__(self, names: Sequence[str]) -> None:
        self.names = tuple(names)
        super().__init__(f"the presence pass failed for: {', '.join(self.names)}")


class _Turn(Enum):
    PASSED = auto()
    FAILED = auto()
    HELD = auto()
    SKIPPED = auto()


class PresenceJob(ScheduledJob):
    """Due by the newer of a source's completed pass and its completed full walk.

    A connection's ask shortens the period to `ASKED_PERIOD` and buys its source one
    turn: the turn spends every ask stored at or before it began, whatever its outcome,
    unless it found the source held for a rejected login. A cancelled turn spends
    nothing, and an ask whose source is no longer enabled is dropped.
    """

    name = PRESENCE_JOB_NAME

    def __init__(
        self,
        scope: PresenceScope,
        *,
        period: timedelta,
        now: Callable[[], AwareDatetime],
    ) -> None:
        self._scope = scope
        self._period = period
        self._now = now
        # Source id -> its latest ask, spent by the source's next turn that is not held.
        self._asks: dict[uuid.UUID, datetime] = {}
        # Source name -> the instant its age counts from. Read from the metric reader's
        # thread, so it is only ever replaced whole, in `_remember`.
        self._since: Mapping[str, datetime] = {}

    @property
    def period(self) -> timedelta:
        return min(self._period, ASKED_PERIOD) if self._asks else self._period

    def ask(self, source_id: uuid.UUID) -> None:
        """A connection opened: pass over this source within `ASKED_PERIOD` of its last.

        The ask lasts until the source's next turn that is not held, completed or not.
        """
        self._asks[source_id] = self._now()

    async def last_done(self) -> datetime | None:
        """The oldest enabled source's newer completed pass or full walk.

        `None` when an enabled source has neither, and `now()` when none is enabled.
        """
        async with self._scope() as unit:
            lasts = await _lasts(unit)
        self._remember(lasts)
        if not lasts:
            return self._now()
        if any(last is None for _, last in lasts):
            return None
        return min(last for _, last in lasts if last is not None)

    async def run(self) -> JobOutcome:
        """Pass over every due source, oldest first, each in its own scope.

        A failed turn is collected: a `FAILED` run, a source with no stored credentials,
        or an `Exception` anywhere in the turn, which is also logged. `PresencePassFailed`
        is raised after every due source has had its turn and the age snapshot is
        refreshed. A cancel propagates at once, even when unwinding it raised something
        else. Asks of sources no longer enabled are dropped before the due ones are
        chosen, and each turn but a held or cancelled one spends its source's ask.
        """
        async with self._scope() as unit:
            lasts = await _lasts(unit)
        enabled = {source.id for source, _ in lasts}
        for asked in [one for one in self._asks if one not in enabled]:
            del self._asks[asked]
        now = self._now()
        period = self.period
        due = [(source, last) for source, last in lasts if last is None or now - last >= period]
        due.sort(key=lambda pair: pair[1] or _NEVER)
        failed: list[str] = []
        passed = False
        for source, _ in due:
            began = self._now()
            try:
                turn = await self._turn(source)
            except Exception as exc:
                # An error raised while a cancel unwinds the turn must not consume the cancel.
                if (task := asyncio.current_task()) is not None and task.cancelling():
                    raise asyncio.CancelledError from exc
                self._spend(source.id, began)
                logger.exception(
                    "{source}'s turn in the presence job raised, and the job carried on: {error}",
                    source=source.name,
                    error=str(exc) or type(exc).__name__,
                )
                failed.append(source.name)
                continue
            if turn is not _Turn.HELD:
                self._spend(source.id, began)
            if turn is _Turn.FAILED:
                failed.append(source.name)
            elif turn is _Turn.PASSED:
                passed = True
        async with self._scope() as unit:
            self._remember(await _lasts(unit))
        if failed:
            raise PresencePassFailed(failed)
        return JobOutcome.DONE if passed else JobOutcome.DECLINED

    def ages(self) -> Mapping[tuple[str, str], float]:
        """`usher.sync.age`: seconds since each source's reference, with no database call."""
        since = self._since
        now = self._now()
        return {(name, _KIND): (now - at).total_seconds() for name, at in since.items()}

    async def _turn(self, chosen: Source) -> _Turn:
        """One source's turn, in its own scope, over the source's row as it reads now.

        A source gone or disabled since the job chose it is skipped. A run answered in a
        status neither `COMPLETED` nor `FAILED` raises, so `run()` logs it as a failure.
        """
        async with self._scope() as unit:
            source = next((one for one in await unit.sources() if one.id == chosen.id), None)
            if source is None or not source.enabled:
                return _Turn.SKIPPED
            if await self._held(unit.runs, source):
                return _Turn.HELD
            adapter = await unit.open_adapter(source)
            if adapter is None:
                return _Turn.FAILED
            try:
                run = await unit.pass_over(source, adapter)
            finally:
                await adapter.aclose()
        if run is None:
            return _Turn.SKIPPED
        if run.status is SyncRunStatus.FAILED:
            return _Turn.FAILED
        if run.status is not SyncRunStatus.COMPLETED:
            raise RuntimeError(
                f"the presence pass answered a run still {run.status.value}, "
                "neither completed nor failed"
            )
        return _Turn.PASSED

    def _spend(self, source_id: uuid.UUID, began: datetime) -> None:
        """Delete the source's ask if it was stored at or before its turn `began`."""
        asked = self._asks.get(source_id)
        if asked is not None and asked <= began:
            del self._asks[source_id]

    async def _held(self, runs: SyncRunRepository, source: Source) -> bool:
        """Whether a rejected login inside the day holds this source, logging the Hold line."""
        latest = await runs.latest_run(source.id, SyncRunKind.PRESENCE)
        if (
            latest is None
            or latest.status is not SyncRunStatus.FAILED
            or latest.error_code != REJECTED_LOGIN_ERROR_CODE
        ):
            return False
        at = latest.started_at
        until = at + REJECTED_LOGIN_HOLD
        if self._now() >= until:
            return False
        for kind in SyncRunKind:
            completed = await runs.latest_completed_cursor(source.id, kind)
            if completed is not None and completed > at:
                return False
        logger.info(
            "not passing over {source}: its login was rejected at {at}, so it waits until "
            "{until} or until a run on it completes. Store the new password with "
            "`usher set-credentials` and restart Usher",
            source=source.name,
            at=at.isoformat(),
            until=until.isoformat(),
        )
        return True

    def _remember(self, lasts: Sequence[tuple[Source, datetime | None]]) -> None:
        self._since = {
            source.name: source.created_at if last is None else last for source, last in lasts
        }


async def _lasts(unit: PresenceUnit) -> list[tuple[Source, datetime | None]]:
    """Each enabled source with the newer of its completed pass and completed full walk."""
    found: list[tuple[Source, datetime | None]] = []
    for source in await unit.sources():
        if not source.enabled:
            continue
        done = [
            at
            for kind in (SyncRunKind.PRESENCE, SyncRunKind.FULL)
            if (at := await unit.runs.latest_completed_cursor(source.id, kind)) is not None
        ]
        found.append((source, max(done, default=None)))
    return found


__all__ = [
    "ASKED_PERIOD",
    "PRESENCE_JOB_NAME",
    "REJECTED_LOGIN_HOLD",
    "PresenceJob",
    "PresencePassFailed",
    "PresenceScope",
    "PresenceUnit",
]
