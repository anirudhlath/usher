"""Binds a real `EmbyAdapter` to `FakeEmbyServer` for the contract suite.

Also `climb`, `ticking` and `page_sizes` for the page sizer, and `gauge_readings` for any gauge.
"""

import itertools
from collections.abc import Callable, Sequence

import httpx
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from pydantic import AwareDatetime, SecretStr

from tests.contract.source_harness import SourceHarness
from tests.fakes.emby_server import FakeEmbyServer
from tests.fakes.push_connection import FakePushConnection, FakePushConnector
from tests.fakes.slow_transport import SlowTransport
from usher.adapters.emby.adapter import EmbyAdapter
from usher.adapters.emby.sizer import REPROBE_AFTER, TRIAL_HANDOFFS, PageSizer
from usher.domain.enums import SourceKind
from usher.domain.ids import new_id
from usher.domain.source import Source
from usher.ports.credentials import SourceCredentials
from usher.ports.source import (
    SourceAdapter,
    SourceEvent,
    SourceEventKind,
    SourceItem,
    SourceWatchState,
)

# Four, the smallest page whose reach-back starts a resumed unit before the item its
# checkpoint names. At two or three it reaches back to that item alone, a tie, which
# counts as moved and reads the unit again from its start.
PAGE_SIZE = 4


async def instant_sleep(seconds: float) -> None:
    """The adapter's retry waits, taken at once.

    A case that fails a walk on purpose -- `fail_after`, `offline` -- would otherwise
    sit through eight minutes of them before the failure it is about arrives.
    """


# Rounds `climb` allows: a settled size's wait to re-probe, rounded down, plus 32. The 32
# cover up to 29 doublings, enough for any ceiling below 2**29, and the rounds that a
# settle-back trial or a concurrency switch's uncounted hand-off, and the rounding down of
# the wait, can add.
_CLIMB_ROUNDS = REPROBE_AFTER // TRIAL_HANDOFFS + 32


def climb(sizer: PageSizer, size: int) -> None:
    """Climb `sizer` to `size` through its public methods.

    Each round hands off `TRIAL_HANDOFFS` pages of the current size a second apart, so
    a size's rate is the size itself and every doubling doubles it. A `size` above the
    ceiling, off the doubling path, or still out of reach after `_CLIMB_ROUNDS` rounds
    fails here instead of looping.
    """
    assert size <= sizer.ceiling, f"{size} is above the sizer's ceiling, {sizer.ceiling}"
    rounds = 0
    while sizer.size < size:
        assert rounds < _CLIMB_ROUNDS, f"the climb to {size} stalled at {sizer.size}"
        for _ in range(TRIAL_HANDOFFS):
            sizer.handed_off(sizer.size, 1.0, trial=sizer.trial, concurrency=1)
        rounds += 1
    assert sizer.size == size, f"the climb passed {size} and stopped at {sizer.size}"


def ticking(start: float = 1_000.0) -> Callable[[], float]:
    """A clock that reads one second later each time it is read, starting at `start`."""
    ticks = itertools.count(start, 1.0)
    return lambda: next(ticks)


def gauge_readings(reader: InMemoryMetricReader, name: str) -> list[tuple[float, dict[str, str]]]:
    """Every point of the gauge `name` the reader collects, as (value, labels)."""
    data = reader.get_metrics_data()
    points = [
        point
        for resource in (data.resource_metrics if data else ())
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == name
        for point in metric.data.data_points
    ]
    readings: list[tuple[float, dict[str, str]]] = []
    for point in points:
        assert isinstance(point, NumberDataPoint), f"each {name} point is a gauge reading"
        attributes = {str(key): str(value) for key, value in dict(point.attributes or {}).items()}
        readings.append((point.value, attributes))
    return readings


def page_sizes(reader: InMemoryMetricReader) -> list[tuple[float, dict[str, str]]]:
    """Every `usher.source.listing.page_size` point the reader collects, as (value, labels)."""
    return gauge_readings(reader, "usher.source.listing.page_size")


class EmbyHarness(SourceHarness):
    def __init__(self) -> None:
        self._server = FakeEmbyServer(page_size=PAGE_SIZE)
        # Library name -> the view id minted for it the first time it was named.
        self._view_ids: dict[str, str] = {}
        self._source = Source(
            id=new_id(),
            kind=SourceKind.EMBY,
            name="Living Room Emby",
            base_url="https://emby.invalid",
            credentials_ref="ref-emby",
            device_id=str(new_id()),
        )
        self._transport = SlowTransport(self._server.handle)
        self._client = httpx.AsyncClient(transport=self._transport, base_url=self._source.base_url)
        # A fake connector, because `events()` really opens something.
        self._push = FakePushConnection()
        self._push_connector = FakePushConnector([self._push])
        # Frozen at zero and moved only by `advance_push_clock`. This is the
        # adapter's *push* clock, and its one other reader is a walk's give-up
        # message, which under `instant_sleep` says "over 0s". Freezing it costs
        # the rest of the contract nothing and makes a staleness window instant
        # to open.
        self._push_now = 0.0
        self._adapter = EmbyAdapter(
            self._source,
            SourceCredentials(
                username=self._server.username, password=SecretStr(self._server.password)
            ),
            client=self._client,
            page_size=PAGE_SIZE,
            id_page_size=PAGE_SIZE,
            id_page_size_max=PAGE_SIZE,
            push_connect=self._push_connector,
            push_poll_seconds=0.001,
            # A closure over the attribute, not a captured value, so
            # `advance_push_clock` really moves the adapter's own clock --
            # the trick `EmbySession`'s injected clock already allows, one
            # object over.
            clock=lambda: self._push_now,
            sleep=instant_sleep,
        )

    @property
    def source(self) -> Source:
        return self._source

    @property
    def adapter(self) -> SourceAdapter:
        return self._adapter

    async def given_item(self, item: SourceItem, *, changed_at: AwareDatetime) -> None:
        """Render `item` into Emby's JSON, held as changed at `changed_at`.

        Takes **both** widenings `SourceHarness.given_item` permits, and
        says so here rather than leaving them to be discovered:

        - `changed_at` is compared at whole-second resolution, because
          Emby's `MinDateLastSaved` filter is a whole-second stamp. A
          `since` window may therefore return a superset; the port already
          permits that and callers deduplicate by `external_id`.
        - an item with no `container` is a folder to Emby, and a folder has
          no `MediaSources` entry to hang a codec, a file size, a channel
          count, or an HDR format off -- those read back `None`. Width and
          height survive, because Emby carries them at item level too. See
          `tests/fakes/emby_server.py`'s own docstring for the full
          reasoning; nothing seeds such an item.
        """
        self._server.add_item(item, changed_at)

    async def given_item_in_libraries(
        self, item: SourceItem, libraries: Sequence[str], *, changed_at: AwareDatetime
    ) -> None:
        self._server.add_item(item, changed_at)
        for name in libraries:
            if name not in self._view_ids:
                self._view_ids[name] = f"{0xD001 + len(self._view_ids):032x}"
                self._server.add_view(self._view_ids[name], name)
        self._server.place(item.external_id, *(self._view_ids[name] for name in libraries))

    async def given_versions(
        self, items: Sequence[SourceItem], *, changed_at: AwareDatetime
    ) -> None:
        for item in items:
            self._server.add_item(item, changed_at)
        self._server.group_versions(*(item.external_id for item in items))

    async def given_watch_state(self, state: SourceWatchState) -> None:
        self._server.set_watch_state(state)

    async def remove_item(self, external_id: str) -> None:
        self._server.remove_item(external_id)

    async def recorded_watch_state(self, external_id: str) -> tuple[int, bool] | None:
        return self._server.recorded_watch_state(external_id)

    async def go_offline(self) -> None:
        self._server.offline = True

    async def fail_after_items(self, count: int) -> None:
        self._server.fail_after = count

    async def reject_credentials(self) -> None:
        self._server.reject_credentials()

    async def expire_credentials(self) -> None:
        self._server.expire_session()

    def authentications(self) -> int:
        return self._server.authentications

    def observed_overlap(self) -> int | None:
        """The most requests this harness ever saw in flight at once.

        A real number rather than the ABC's `None`, which is what upgrades
        the contract's expired-credential case from "recovery happened" to
        "recovery happened under genuine concurrency, once". Every request
        in this harness goes through `SlowTransport`, so the four gathered
        calls in that case really are simultaneous -- and if they ever stop
        being, the contract's own `>= 2` assertion says so instead of
        quietly certifying a sequential run as single flight.
        """
        return self._transport.max_in_flight

    # -- push --------------------------------------------------------------

    @property
    def _live_push(self) -> FakePushConnection:
        """The connection the adapter is actually holding.

        `handed_out[-1]` rather than the queued one, because `events()`
        connects afresh on every call and a harness that kept arranging
        against the first object would silently stop affecting the channel
        the moment anything reconnected -- a `push_drop` that dropped
        nothing, which reads as a passing case.
        """
        return (
            self._push_connector.handed_out[-1] if self._push_connector.handed_out else self._push
        )

    async def push_event(self, event: SourceEvent) -> None:
        """Render a `SourceEvent` into the message Emby would have sent.

        The translation the harness seam exists for: the contract speaks
        `SourceEvent` and this turns it into a wire frame, so the same
        assertions run against a second source by writing a second harness
        rather than a second suite.

        A `WATCH_STATE_CHANGED` renders `UserDataChanged` **from the
        server's current state for those ids**, not from the event's own
        `watch_states`, so a case that seeded a state through
        `given_watch_state` and then pushed sees the seeded values -- and an
        adapter that fabricated them instead of parsing the frame would
        fail rather than agree with the harness by construction.
        """
        if event.kind is SourceEventKind.WATCH_STATE_CHANGED:
            frame = self._server.user_data_changed_frame(event.external_ids)
        elif event.kind is SourceEventKind.ITEM_ADDED:
            frame = self._server.library_changed_frame(added=event.external_ids)
        elif event.kind is SourceEventKind.ITEM_UPDATED:
            frame = self._server.library_changed_frame(updated=event.external_ids)
        else:
            frame = self._server.library_changed_frame(removed=event.external_ids)
        self._live_push.deliver(frame)

    async def push_silence(self) -> None:
        self._live_push.stall()

    async def push_drop(self) -> None:
        self._live_push.drop("connection closed by peer")

    async def advance_push_clock(self, seconds: float) -> None:
        self._push_now += seconds

    def can_advance_push_clock(self) -> bool:
        return True

    def push_stale_after(self) -> float:
        return self._adapter.push_health.stale_after

    # `can_disable_push` is deliberately left at the base's `False`.
    # `EmbyAdapter` has no state in which `events()` raises
    # `SourceNotSupported` -- it always has a channel to offer and finds out
    # afterwards whether it delivers -- so implementing it would mean
    # inventing one, and the contract case skips instead.

    async def aclose(self) -> None:
        await self._adapter.aclose()
        await self._client.aclose()
