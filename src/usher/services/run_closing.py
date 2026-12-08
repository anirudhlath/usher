"""Closing a walk's or a pass's run when its task is cancelled or its work breaks."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from loguru import logger

from usher.domain.sync import CANCELLED_ERROR, SyncRunStatus
from usher.ports.repository import SyncRunRepository

#: How long a close may take before it is given up; module-level so a case can shorten it.
CLOSE_SECONDS = 10.0


async def close_cancelled(
    runs: SyncRunRepository,
    run_id: uuid.UUID,
    *,
    rollback: Callable[[], Awaitable[None]],
    commit: Callable[[], Awaitable[None]],
    source: str,
) -> None:
    """Close a cancelled walk's run `failed` with `CANCELLED_ERROR`, as last committed.

    Rolls back first, so nothing the walk had not committed rides along. A run no
    longer `running` is left as it is. A close that fails or takes longer than
    `CLOSE_SECONDS` logs a WARNING and returns: the run then counts as live until
    its heartbeat is stale. Never raises an `Exception`; a second cancellation
    still ends it.
    """
    await close_failed(
        runs,
        run_id,
        error=CANCELLED_ERROR,
        rollback=rollback,
        commit=commit,
        source=source,
        what="a cancelled sync",
    )


async def close_failed(
    runs: SyncRunRepository,
    run_id: uuid.UUID,
    *,
    error: str,
    rollback: Callable[[], Awaitable[None]],
    commit: Callable[[], Awaitable[None]],
    source: str,
    what: str = "a failed sync",
) -> None:
    """Close a run `failed` with `error` and no `error_code`, as last committed.

    `close_cancelled`'s rules, which it shares: rolled back first, a run no longer
    `running` left alone, and a close that fails or outlasts `CLOSE_SECONDS` given up
    with a WARNING that opens with `what`. Never raises an `Exception`.
    """
    try:
        async with asyncio.timeout(CLOSE_SECONDS):
            await rollback()
            stored = await runs.get(run_id)
            if stored is None or stored.status is not SyncRunStatus.RUNNING:
                return
            await runs.save(
                stored.evolve(
                    status=SyncRunStatus.FAILED,
                    error=error,
                    error_code=None,
                    finished_at=datetime.now(UTC),
                )
            )
            await commit()
    except Exception as exc:
        logger.warning(
            "{what} of {source} could not close its run {run_id} ({error}); "
            "it counts as live until its heartbeat is 10 minutes old",
            what=what,
            source=source,
            run_id=run_id,
            error=str(exc) or type(exc).__name__,
        )
