"""Asking a source which ids it no longer serves, counted by path, and retracting them."""

import uuid
from collections.abc import Awaitable, Callable, Collection
from typing import Literal

from opentelemetry import metrics
from pydantic import AwareDatetime

from usher.ports.events import ClientEvent, ClientEventKind, EventPublisher
from usher.ports.repository import MediaItemRepository
from usher.ports.source import Confirmation, SourceAdapter

_meter = metrics.get_meter("usher.retraction")
_retraction_checks = _meter.create_counter(
    "usher.sync.retraction.checks",
    unit="1",
    description="Ids asked of a source before retracting them, by path and outcome",
)


async def confirmed_gone(
    adapter: SourceAdapter,
    external_ids: Collection[str],
    *,
    source: str,
    path: Literal["sweep", "push", "presence"],
) -> Confirmation:
    """The source's answer about `external_ids`, kept to those ids, each counted by outcome.

    Only an asked id is returned or counted, whatever the adapter answers, and `served`
    keeps the adapter's order. An asked id that is not gone counts as served, described
    or not. An empty question asks nothing and counts nothing, and an outcome with no id
    adds nothing. `source` is the source's name, the label `usher.sync.run.duration`
    carries too.
    """
    asked = frozenset(external_ids)
    if not asked:
        return Confirmation()
    answer = await adapter.confirm_gone(asked)
    gone = asked & answer.gone
    served = tuple(item for item in answer.served if item.external_id in asked)
    for outcome, count in (("gone", len(gone)), ("served", len(asked) - len(gone))):
        if count:
            _retraction_checks.add(count, {"source": source, "path": path, "outcome": outcome})
    return Confirmation(gone=gone, served=served)


async def retract_confirmed(
    media_items: MediaItemRepository,
    events: EventPublisher,
    commit: Callable[[], Awaitable[None]],
    source_id: uuid.UUID,
    gone: Collection[str],
    *,
    unseen_since: AwareDatetime,
) -> int:
    """Retract the `gone` rows not seen since `unseen_since`, and say so; how many changed.

    The commit comes only when something was retracted, and before any client hears of
    it. Then each title or episode a retracted row belongs to gets one `title.updated`
    naming `availability`, sorted, so the order a client hears them in does not depend
    on set iteration. An unmatched row is counted and names nothing.
    """
    retraction = await media_items.retract(source_id, gone, unseen_since=unseen_since)
    if not retraction.retracted:
        return 0
    await commit()
    for target in sorted(
        retraction.targets, key=lambda one: (str(one.title_id), str(one.episode_id))
    ):
        if target.title_id is not None:
            await events.publish(
                ClientEvent(
                    kind=ClientEventKind.TITLE_UPDATED,
                    title_id=target.title_id,
                    episode_id=target.episode_id,
                    data={"fields": ["availability"]},
                )
            )
    return retraction.retracted
