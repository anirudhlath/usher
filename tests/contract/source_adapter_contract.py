"""Behaviour every `SourceAdapter` implementation must satisfy."""

import asyncio
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from tests.contract.source_harness import SourceHarness
from usher.domain.enums import HdrFormat
from usher.domain.sync import WalkStage
from usher.ports.errors import (
    PortAuthFailed,
    PortDataMalformed,
    PortUnavailable,
    UsherPortError,
)
from usher.ports.source import (
    Confirmation,
    SourceEvent,
    SourceEventKind,
    SourceItem,
    SourceItemKind,
    SourceNotSupported,
    SourceWatchState,
    StreamTargetKind,
    WatchStateUpdate,
)

T0 = datetime(2026, 7, 20, 12, 0, 0, tzinfo=UTC)
T1 = T0 + timedelta(days=1)

MOVIE = SourceItem(
    external_id="movie-1",
    name="Example Movie",
    kind=SourceItemKind.MOVIE,
    year=2021,
    provider_ids={"tmdb": "90000100", "imdb": "tt99000100"},
    container="mkv",
    video_codec="hevc",
    audio_codec="truehd",
    width=3840,
    height=2160,
    hdr_format=HdrFormat.DOLBY_VISION,
    audio_channels=8,
    file_size_bytes=68_719_476_736,
    runtime_seconds=9360,
    added_at=datetime(2024, 3, 1, 18, 22, 11, tzinfo=UTC),
)
MOVIE_1080P = replace(
    MOVIE,
    external_id="movie-1-1080p",
    container="mp4",
    video_codec="h264",
    audio_codec="eac3",
    width=1920,
    height=1080,
    hdr_format=None,
    audio_channels=6,
    file_size_bytes=8_589_934_592,
    runtime_seconds=9300,
)
SERIES = SourceItem(
    external_id="series-1",
    name="Example Series",
    kind=SourceItemKind.SERIES,
    year=2011,
    provider_ids={"tmdb": "90001399", "imdb": "tt99000030", "tvdb": "91000030"},
)
EPISODE = SourceItem(
    external_id="episode-1",
    name="Example Episode",
    kind=SourceItemKind.EPISODE,
    year=2013,
    provider_ids={"imdb": "tt99000110", "tvdb": "91000110"},
    container="mkv",
    video_codec="h264",
    audio_codec="eac3",
    width=1920,
    height=1080,
    audio_channels=6,
    runtime_seconds=3300,
    series_external_id="series-1",
    season_number=2,
    episode_number=5,
    added_at=datetime(2024, 5, 4, 9, 0, 0, tzinfo=UTC),
)


def _filler(index: int) -> SourceItem:
    return SourceItem(
        external_id=f"filler-{index}",
        name=f"Filler {index}",
        kind=SourceItemKind.MOVIE,
        year=2000 + index,
        provider_ids={"imdb": f"tt900000{index}"},
        container="mkv",
        video_codec="h264",
        audio_codec="aac",
        width=1920,
        height=1080,
        audio_channels=2,
        runtime_seconds=5400,
        added_at=T0 + timedelta(minutes=index),
    )


class SourceAdapterContract:
    async def _seed_library(self, harness: SourceHarness) -> None:
        """Seven items, so any implementation that pages will page.

        The fake's units page in twos and the Emby harness in fours.
        """
        for index in range(7):
            await harness.given_item(_filler(index), changed_at=T0)

    # --- identity ------------------------------------------------------

    async def test_source_id_is_the_configured_source(self, harness: SourceHarness) -> None:
        assert harness.adapter.source_id == harness.source.id

    # --- listing -------------------------------------------------------

    async def test_list_items_yields_every_seeded_item(self, harness: SourceHarness) -> None:
        """Seven items across pages of four is two pages, three with Emby's reach-back.

        An adapter that stops after the first returns four.
        """
        await self._seed_library(harness)
        seen = {item.external_id async for item in harness.adapter.list_items()}
        assert seen == {f"filler-{index}" for index in range(7)}

    async def test_list_items_raises_rather_than_truncating(self, harness: SourceHarness) -> None:
        """The guarantee the reconciler's correctness rests on.

        A generator that swallowed the error and stopped is indistinguishable from one
        that finished, and PRD 03's full walk would mark every item it never reached
        `available = false`.

        Asserts both halves: the error surfaces, *and* the items served
        before it did were actually yielded. An adapter that raised on the
        first `__anext__` would satisfy `pytest.raises` alone.
        """
        await self._seed_library(harness)
        await harness.fail_after_items(3)
        seen: list[SourceItem] = []
        with pytest.raises(PortUnavailable):
            async for item in harness.adapter.list_items():
                seen.append(item)
        assert len(seen) >= 3

    async def test_list_items_streams_rather_than_materialising(
        self, harness: SourceHarness
    ) -> None:
        """A real library is too large to materialise, so the walk has to stream.

        An adapter that collected the walk into a list before yielding would raise here
        before producing anything, because the failure is arranged to land partway
        through.
        """
        await self._seed_library(harness)
        await harness.fail_after_items(3)
        iterator = harness.adapter.list_items()
        first = await anext(iterator)
        assert first.external_id.startswith("filler-")
        # Drain to the failure so no half-consumed async generator is left
        # for the garbage collector to close at an arbitrary later point.
        with pytest.raises(PortUnavailable):
            async for _ in iterator:
                pass

    async def test_list_items_since_is_inclusive(self, harness: SourceHarness) -> None:
        """An item changed exactly at `since` is included, never dropped.

        An exclusive `>` upstream filter fails this, and the item it drops is
        exactly the one the previous walk's cursor was set from.
        """
        await harness.given_item(MOVIE, changed_at=T1)
        seen = {item.external_id async for item in harness.adapter.list_items(since=T1)}
        assert "movie-1" in seen

    async def test_list_items_since_does_not_invert_the_window(
        self, harness: SourceHarness
    ) -> None:
        """Extra items are permitted by the port (callers deduplicate); missing ones are not.

        An adapter that sent its comparison the wrong way round returns only the item
        that did *not* change.
        """
        await harness.given_item(SERIES, changed_at=T0)
        await harness.given_item(MOVIE, changed_at=T1)
        seen = {item.external_id async for item in harness.adapter.list_items(since=T1)}
        assert "movie-1" in seen

    # --- the id listing ------------------------------------------------

    async def test_list_ids_names_every_listed_item_across_pages(
        self, harness: SourceHarness
    ) -> None:
        """Seven items over pages of two or four: an id listing that stops after one misses some."""
        await self._seed_library(harness)
        async with aclosing(harness.adapter.list_ids()) as listing:
            pages = [page async for page in listing]
        assert len(pages) >= 2, "the premise: the listing takes more than one page"
        for page in pages:
            assert isinstance(page, list)
            assert all(isinstance(external_id, str) for external_id in page)
        assert set().union(*pages) == {f"filler-{index}" for index in range(7)}

    async def test_list_ids_lists_what_list_items_lists(self, harness: SourceHarness) -> None:
        """The same population as a whole walk, over a library holding all three kinds."""
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.given_item(SERIES, changed_at=T0)
        await harness.given_item(EPISODE, changed_at=T0)
        await self._seed_library(harness)
        walked = {item.external_id async for item in harness.adapter.list_items()}
        async with aclosing(harness.adapter.list_ids()) as listing:
            listed: set[str] = set().union(*[page async for page in listing])
        assert listed == walked

    async def test_list_ids_leaves_out_a_removed_item(self, harness: SourceHarness) -> None:
        for index in range(3):
            await harness.given_item(_filler(index), changed_at=T0)
        await harness.remove_item("filler-1")
        async with aclosing(harness.adapter.list_ids()) as listing:
            listed: set[str] = set().union(*[page async for page in listing])
        assert listed == {"filler-0", "filler-2"}

    async def test_list_ids_raises_when_the_listing_fails_midway(
        self, harness: SourceHarness
    ) -> None:
        """A listing that failed is never one that ended: a pass would read the rest as gone."""
        await self._seed_library(harness)
        await harness.fail_after_items(3)
        pages: list[list[str]] = []
        with pytest.raises(UsherPortError):
            async with aclosing(harness.adapter.list_ids()) as listing:
                async for page in listing:
                    pages.append(page)
        assert len(pages) >= 1, "the premise: a page arrived before the failure"

    # --- the walk plan -------------------------------------------------

    async def test_the_plan_s_units_together_yield_what_a_whole_walk_yields(
        self, harness: SourceHarness
    ) -> None:
        """The units outside `SEED`, taken together, cover `list_items()` exactly.

        An item in two libraries is yielded by both units and is still one item, and a
        series shares its library with its episode. A plan that dropped a library, or a
        unit that stopped after its first page, leaves an item out.
        """
        await harness.given_item_in_libraries(MOVIE, ["Films", "Favourites"], changed_at=T0)
        await harness.given_item_in_libraries(SERIES, ["Shows"], changed_at=T0)
        await harness.given_item_in_libraries(EPISODE, ["Shows"], changed_at=T0)
        for index in range(5):
            await harness.given_item_in_libraries(_filler(index), ["Films"], changed_at=T0)
        whole = {item.external_id async for item in harness.adapter.list_items()}
        assert len(whole) == 8, "the premise: the source holds eight items"

        plan = await harness.adapter.plan_walk()
        walked: set[str] = set()
        for unit in plan.units:
            if unit.stage is WalkStage.SEED:
                continue
            async with aclosing(harness.adapter.list_unit(unit.key)) as pages:
                async for page in pages:
                    walked.update(item.external_id for item in page.items)
        assert walked == whole

    async def test_a_key_no_plan_could_name_is_refused(self, harness: SourceHarness) -> None:
        """A key no plan of this adapter's could name raises rather than walking nothing.

        An empty unit reads to the writer as a unit that completed, and a full walk
        would then sweep everything that unit should have held.
        """
        await self._seed_library(harness)
        with pytest.raises(PortDataMalformed):
            async with aclosing(harness.adapter.list_unit("no-such-unit")) as pages:
                async for _ in pages:
                    pass

    async def test_a_unit_resumes_after_a_page_from_its_resume_at(
        self, harness: SourceHarness
    ) -> None:
        """`start_index=page.resume_at` continues after that page and loses nothing.

        The resume is handed that page's checkpoint. Seven items over pages of two or
        four, so the first page cannot be the whole unit.
        """
        await self._seed_library(harness)
        plan = await harness.adapter.plan_walk()
        [unit] = [one for one in plan.units if one.stage is not WalkStage.SEED]
        async with aclosing(harness.adapter.list_unit(unit.key)) as pages:
            first = await anext(pages)
        assert len(first.items) < 7, "the premise: the unit takes more than one page"
        rest: set[str] = set()
        async with aclosing(
            harness.adapter.list_unit(
                unit.key, start_index=first.resume_at, checkpoint=first.checkpoint
            )
        ) as pages:
            async for page in pages:
                rest.update(item.external_id for item in page.items)
        assert first.items[0].external_id not in rest, "the resume started over"
        seen = {item.external_id for item in first.items} | rest
        assert seen == {f"filler-{index}" for index in range(7)}

    # --- mapping -------------------------------------------------------

    async def test_a_movie_round_trips_its_quality_facts(self, harness: SourceHarness) -> None:
        await harness.given_item(MOVIE, changed_at=T0)
        item = await harness.adapter.get_item("movie-1")
        assert item is not None
        assert item.kind is SourceItemKind.MOVIE
        assert item.name == "Example Movie"
        assert item.year == 2021
        assert item.container == "mkv"
        assert item.video_codec == "hevc"
        assert item.audio_codec == "truehd"
        assert (item.width, item.height) == (3840, 2160)
        assert item.audio_channels == 8
        assert item.file_size_bytes == 68_719_476_736
        assert item.runtime_seconds == 9360

    async def test_hdr_format_is_the_canonical_enum(self, harness: SourceHarness) -> None:
        """PRD 02 names this failure explicitly.

        Emby emits strings like `"DolbyVision"`, and the adapter -- not `MediaItem`, not
        the API -- is where that becomes `HdrFormat`.

        A raw string would satisfy `== "DV"` under `StrEnum` comparison, so this asserts
        identity.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        item = await harness.adapter.get_item("movie-1")
        assert item is not None
        assert item.hdr_format is HdrFormat.DOLBY_VISION

    async def test_provider_ids_use_canonical_lowercase_keys(self, harness: SourceHarness) -> None:
        """The matcher reads `provider_ids["tmdb"]`.

        It must not have to know that Emby spells it `Tmdb`.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        item = await harness.adapter.get_item("movie-1")
        assert item is not None
        assert item.provider_ids.get("tmdb") == "90000100"
        assert item.provider_ids.get("imdb") == "tt99000100"
        assert all(key == key.lower() for key in item.provider_ids)

    async def test_added_at_is_timezone_aware(self, harness: SourceHarness) -> None:
        """`SourceItem` is a plain dataclass, so a naive datetime is built silently.

        It fails only much later, at a `TIMESTAMPTZ` column. `fromisoformat` returns a
        naive datetime for any timestamp with no offset, which several sources emit.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        item = await harness.adapter.get_item("movie-1")
        assert item is not None
        assert item.added_at is not None
        assert item.added_at.tzinfo is not None
        assert item.added_at.utcoffset() is not None

    async def test_an_episode_carries_its_place_in_the_series(self, harness: SourceHarness) -> None:
        """TV is in scope throughout, and `SourceItem` already has the three fields.

        Persisting them is not this port's job, but an adapter that flattened episodes
        into movies would make it impossible downstream.
        """
        await harness.given_item(SERIES, changed_at=T0)
        await harness.given_item(EPISODE, changed_at=T0)
        item = await harness.adapter.get_item("episode-1")
        assert item is not None
        assert item.kind is SourceItemKind.EPISODE
        assert item.series_external_id == "series-1"
        assert item.season_number == 2
        assert item.episode_number == 5

    async def test_a_series_is_not_mistaken_for_an_episode(self, harness: SourceHarness) -> None:
        await harness.given_item(SERIES, changed_at=T0)
        item = await harness.adapter.get_item("series-1")
        assert item is not None
        assert item.kind is SourceItemKind.SERIES
        assert item.season_number is None
        assert item.episode_number is None

    # --- get_item ------------------------------------------------------

    async def test_get_item_returns_none_after_a_deletion(self, harness: SourceHarness) -> None:
        await harness.given_item(MOVIE, changed_at=T0)
        assert await harness.adapter.get_item("movie-1") is not None
        await harness.remove_item("movie-1")
        assert await harness.adapter.get_item("movie-1") is None

    async def test_get_item_returns_none_for_an_id_the_source_never_had(
        self, harness: SourceHarness
    ) -> None:
        assert await harness.adapter.get_item("never-existed") is None

    async def test_get_item_raises_when_the_source_is_unreachable(
        self, harness: SourceHarness
    ) -> None:
        """The most dangerous wrong implementation on this port.

        The item is seeded first on purpose: against an empty source, an adapter that
        returned `None` for a transport failure would look correct, and PRD 03's
        reconcile would mark a healthy library unavailable because of a flaky network.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.go_offline()
        with pytest.raises(PortUnavailable):
            await harness.adapter.get_item("movie-1")

    async def test_get_item_reads_each_version_as_its_own_file(
        self, harness: SourceHarness
    ) -> None:
        await harness.given_versions([MOVIE, MOVIE_1080P], changed_at=T0)
        for version in (MOVIE, MOVIE_1080P):
            item = await harness.adapter.get_item(version.external_id)
            assert item is not None
            # `raw` is the adapter's own copy of what it read, opaque to the port.
            assert replace(item, raw={}) == version

    # --- confirming removals -------------------------------------------

    async def test_confirm_gone_returns_what_the_source_no_longer_serves(
        self, harness: SourceHarness
    ) -> None:
        """A removed id and one the source never had are gone; a served one is not."""
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.given_item(_filler(0), changed_at=T0)
        await harness.remove_item("movie-1")
        answer = await harness.adapter.confirm_gone(["movie-1", "filler-0", "never-existed"])
        assert answer.gone == {"movie-1", "never-existed"}

    async def test_confirm_gone_returns_none_of_a_served_items_versions(
        self, harness: SourceHarness
    ) -> None:
        """Three versions asked together: a listing that names one must not condemn two."""
        versions = [replace(MOVIE, external_id=f"movie-1-v{index}") for index in range(3)]
        await harness.given_versions(versions, changed_at=T0)
        answer = await harness.adapter.confirm_gone([version.external_id for version in versions])
        assert answer.gone == frozenset()

    async def test_confirm_gone_describes_each_served_version_as_its_own_file(
        self, harness: SourceHarness
    ) -> None:
        await harness.given_versions([MOVIE, MOVIE_1080P], changed_at=T0)
        answer = await harness.adapter.confirm_gone(["movie-1", "movie-1-1080p", "never-existed"])
        assert answer.gone == {"never-existed"}
        served = sorted(answer.served, key=lambda item: item.external_id)
        # `raw` is the adapter's own copy of what it read, opaque to the port.
        assert [replace(item, raw={}) for item in served] == [MOVIE, MOVIE_1080P]

    async def test_confirm_gone_returns_a_removed_version_beside_a_served_one(
        self, harness: SourceHarness
    ) -> None:
        versions = [replace(MOVIE, external_id=f"movie-1-v{index}") for index in range(2)]
        await harness.given_versions(versions, changed_at=T0)
        await harness.remove_item("movie-1-v0")
        answer = await harness.adapter.confirm_gone(["movie-1-v0", "movie-1-v1"])
        assert answer.gone == {"movie-1-v0"}

    async def test_confirm_gone_of_nothing_asks_nothing(self, harness: SourceHarness) -> None:
        """Offline first: an implementation that asked anyway would raise, not answer."""
        await harness.go_offline()
        assert await harness.adapter.confirm_gone([]) == Confirmation()

    async def test_confirm_gone_raises_when_the_source_is_unreachable(
        self, harness: SourceHarness
    ) -> None:
        """Never "nothing came back, so all gone": a transport failure must raise."""
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.go_offline()
        with pytest.raises(PortUnavailable):
            await harness.adapter.confirm_gone(["movie-1"])

    # --- authentication ------------------------------------------------

    async def test_rejected_credentials_raise_port_auth_failed(
        self, harness: SourceHarness
    ) -> None:
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.reject_credentials()
        with pytest.raises(PortAuthFailed):
            await harness.adapter.get_item("movie-1")

    async def test_operations_recover_from_an_expired_credential(
        self, harness: SourceHarness
    ) -> None:
        """A session that silently dies is re-minted from stored credentials.

        With no human pasting a token, which is the failure that motivated this project.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        assert await harness.adapter.get_item("movie-1") is not None
        before = harness.authentications()
        await harness.expire_credentials()
        results = await asyncio.gather(*(harness.adapter.get_item("movie-1") for _ in range(4)))
        assert all(result is not None for result in results)
        assert harness.authentications() - before <= 1
        overlap = harness.observed_overlap()
        if overlap is not None:
            assert overlap >= 2, (
                f"this harness claims it can observe overlap and saw {overlap}; the four "
                "gathered calls never actually raced, so the authentication count above is "
                "not evidence of single flight"
            )

    async def test_rejected_credentials_do_not_produce_a_request_storm(
        self, harness: SourceHarness
    ) -> None:
        """A genuinely wrong password must not turn every call into a doomed authentication.

        Without negative caching this counts five.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.reject_credentials()
        for _ in range(5):
            with pytest.raises(PortAuthFailed):
                await harness.adapter.get_item("movie-1")
        assert harness.authentications() <= 1

    # --- playback ------------------------------------------------------

    async def test_stream_targets_rank_a_direct_target_first(self, harness: SourceHarness) -> None:
        await harness.given_item(MOVIE, changed_at=T0)
        targets = await harness.adapter.stream_targets("movie-1")
        assert targets
        assert targets[0].kind is StreamTargetKind.DIRECT
        assert targets[0].url

    async def test_stream_targets_carry_the_quality_facts(self, harness: SourceHarness) -> None:
        """PRD 07: Usher "supplies complete information" so the client can choose.

        A target with no container and no codec is a URL, not a choice.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        direct = (await harness.adapter.stream_targets("movie-1"))[0]
        assert direct.container == "mkv"
        assert direct.video_codec == "hevc"
        assert direct.hdr_format is HdrFormat.DOLBY_VISION
        assert direct.resolution == "3840x2160"
        assert direct.runtime_seconds == 9360
        assert direct.audio is not None
        assert direct.audio.startswith("truehd")
        assert direct.scheme is None

    async def test_stream_targets_play_each_version_from_its_own_file(
        self, harness: SourceHarness
    ) -> None:
        await harness.given_versions([MOVIE, MOVIE_1080P], changed_at=T0)
        for version in (MOVIE, MOVIE_1080P):
            direct = (await harness.adapter.stream_targets(version.external_id))[0]
            assert (direct.container, direct.resolution) == (
                version.container,
                f"{version.width}x{version.height}",
            )

    async def test_stream_targets_include_a_deep_link_with_its_scheme(
        self, harness: SourceHarness
    ) -> None:
        """Deep-link construction moves here, where it is testable.

        If an adapter produces no deep link, it has not moved. Any source with a direct
        HTTP URL can produce one, because the Infuse scheme wraps an arbitrary URL.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        targets = await harness.adapter.stream_targets("movie-1")
        links = [target for target in targets if target.kind is StreamTargetKind.DEEP_LINK]
        assert links
        for link in links:
            assert link.scheme
            assert link.url.startswith(f"{link.scheme}:")

    async def test_stream_targets_carry_the_resume_position(self, harness: SourceHarness) -> None:
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.given_watch_state(
            SourceWatchState(external_id="movie-1", position_seconds=1840, played=False)
        )
        direct = (await harness.adapter.stream_targets("movie-1"))[0]
        assert direct.resume_position_seconds == 1840

    async def test_stream_targets_are_empty_for_something_unplayable(
        self, harness: SourceHarness
    ) -> None:
        """A series is a folder.

        An adapter that fabricated a stream URL for one would hand a client a link that
        404s at play time.
        """
        await harness.given_item(SERIES, changed_at=T0)
        assert await harness.adapter.stream_targets("series-1") == []

    async def test_stream_targets_are_empty_for_an_unknown_item(
        self, harness: SourceHarness
    ) -> None:
        assert await harness.adapter.stream_targets("never-existed") == []

    # --- watch state ---------------------------------------------------

    @pytest.mark.parametrize("since", [None, T0], ids=["first-walk", "delta"])
    async def test_watch_state_reports_position_and_played(
        self, harness: SourceHarness, since: datetime | None
    ) -> None:
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.given_watch_state(
            SourceWatchState(
                external_id="movie-1", position_seconds=1840, played=False, play_count=1
            )
        )
        walk = harness.adapter.watch_state(since=since)
        states = {state.external_id: state async for state in walk}
        assert states["movie-1"].position_seconds == 1840
        assert states["movie-1"].played is False

    @pytest.mark.parametrize("since", [None, T0], ids=["first-walk", "delta"])
    async def test_a_walk_never_reports_play_history_it_cannot_know(
        self, harness: SourceHarness, since: datetime | None
    ) -> None:
        """The failure, expressed so it cannot be passed by lying.

        Emby's listing route reports `PlayCount: 0` and omits `LastPlayedDate` for an
        item whose single-item route reports a real count and a real date. An adapter
        passing the listing's zeros through would report `0` here and the merge
        downstream would write it over real history. So the assertion is not "the walk
        reports 7", which would force an honest-but-lossy source to fabricate, and not
        "the walk reports None", which would forbid a source whose listing is complete:
        it is either the truth or an explicit absence, never a third number, which is
        the only guarantee a caller can build a `COALESCE` on. `FakeSourceAdapter`
        passes on the `== 7` branch and `EmbyAdapter` on the `is None` branch, which is
        what makes this a contract rather than a restatement of one implementation.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        last_played = datetime(2026, 7, 20, 21, 4, 0, tzinfo=UTC)
        await harness.given_watch_state(
            SourceWatchState(
                external_id="movie-1",
                position_seconds=1840,
                played=True,
                play_count=7,
                last_played_at=last_played,
            )
        )
        walk = harness.adapter.watch_state(since=since)
        states = {state.external_id: state async for state in walk}
        walked = states["movie-1"]
        assert walked.position_seconds == 1840
        assert walked.played is True
        assert walked.play_count in (None, 7), (
            f"a walk reported play_count={walked.play_count!r} for an item played 7 times; "
            "the port permits None (this read cannot say) or the true value, and nothing else"
        )
        assert walked.last_played_at in (None, last_played)

    @pytest.mark.parametrize("since", [None, T0], ids=["first-walk", "delta"])
    async def test_watch_state_reports_a_played_item(
        self, harness: SourceHarness, since: datetime | None
    ) -> None:
        await harness.given_item(EPISODE, changed_at=T0)
        await harness.given_watch_state(
            SourceWatchState(external_id="episode-1", position_seconds=0, played=True)
        )
        walk = harness.adapter.watch_state(since=since)
        states = {state.external_id: state async for state in walk}
        assert states["episode-1"].played is True

    async def test_a_delta_walk_emits_a_zero_state_rather_than_skipping_it(
        self, harness: SourceHarness
    ) -> None:
        """Filtering empty states out of a delta looks like a saving and is a correctness bug.

        Un-marking something played *is* an all-zero state, so an adapter that skipped
        them could never propagate a reset -- the delta walk would find the changed item
        and then discard exactly the record describing the change.
        """
        await harness.given_item(MOVIE, changed_at=T1)
        states = {state.external_id async for state in harness.adapter.watch_state(since=T1)}
        assert "movie-1" in states

    async def test_a_first_walk_yields_every_watched_state_once_and_nothing_else(
        self, harness: SourceHarness
    ) -> None:
        """With no `since`, only played or in-progress states, each exactly once.

        A first walk over a million items is a few hundred states. An item it does not
        yield is not asserted unplayed, so a default state has no place in it, and an
        item both played and in progress is still one record.
        """
        await self._seed_library(harness)
        for external_id, position, played in (
            ("filler-1", 0, True),
            ("filler-3", 640, False),
            ("filler-5", 90, True),
        ):
            await harness.given_watch_state(
                SourceWatchState(external_id=external_id, position_seconds=position, played=played)
            )
        everything = {state.external_id async for state in harness.adapter.watch_state(since=T0)}
        assert len(everything) == 7, "the premise: four of the seven hold a default state"
        walked = [state.external_id async for state in harness.adapter.watch_state()]
        assert sorted(walked) == ["filler-1", "filler-3", "filler-5"]

    async def test_watch_state_since_is_inclusive(self, harness: SourceHarness) -> None:
        await harness.given_item(MOVIE, changed_at=T1)
        await harness.given_watch_state(
            SourceWatchState(external_id="movie-1", position_seconds=90, played=False)
        )
        states = {state.external_id async for state in harness.adapter.watch_state(since=T1)}
        assert "movie-1" in states

    async def test_watch_state_start_index_offsets_the_filtered_stream(
        self, harness: SourceHarness
    ) -> None:
        """`start_index` counts what this walk yields, never rows of the unfiltered set.

        The port's own words, and nothing else in the suite says so.
        """
        await harness.given_item(_filler(0), changed_at=T0)
        await harness.given_item(_filler(1), changed_at=T0)
        await harness.given_item(_filler(2), changed_at=T1)
        await harness.given_item(_filler(3), changed_at=T1)

        walked = {state.external_id async for state in harness.adapter.watch_state(since=T1)}
        assert walked == {"filler-2", "filler-3"}, (
            "the premise: `since` really did exclude the two items outside the window"
        )

        resumed = {
            state.external_id
            async for state in harness.adapter.watch_state(since=T1, start_index=len(walked))
        }
        assert resumed == set(), (
            "resuming past the whole filtered stream re-served records it had already "
            "yielded, so the offset was applied to the unfiltered set"
        )

    async def test_watch_state_raises_rather_than_truncating(self, harness: SourceHarness) -> None:
        await self._seed_library(harness)
        for index in range(7):
            await harness.given_watch_state(
                SourceWatchState(external_id=f"filler-{index}", position_seconds=0, played=True)
            )
        await harness.fail_after_items(3)
        seen: list[SourceWatchState] = []
        with pytest.raises(PortUnavailable):
            async for state in harness.adapter.watch_state():
                seen.append(state)
        assert len(seen) >= 3

    async def test_get_watch_state_is_authoritative_about_play_history(
        self, harness: SourceHarness
    ) -> None:
        """The other half of the same contract.

        `watch_state` may decline; this may not. An adapter that implements this by
        delegating to its own walk -- the obvious lazy implementation, and the one that
        is exactly wrong on Emby -- reports `None` here and the household's play history
        is unrecoverable at any price.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        last_played = datetime(2026, 7, 20, 21, 4, 0, tzinfo=UTC)
        await harness.given_watch_state(
            SourceWatchState(
                external_id="movie-1",
                position_seconds=1840,
                played=True,
                play_count=7,
                last_played_at=last_played,
            )
        )
        state = await harness.adapter.get_watch_state("movie-1")
        assert state is not None
        assert state.play_count == 7
        assert state.last_played_at == last_played
        assert state.position_seconds == 1840
        assert state.played is True

    async def test_get_watch_state_returns_none_for_an_item_the_source_does_not_have(
        self, harness: SourceHarness
    ) -> None:
        """An all-zero state for an unknown id is a positive claim about nothing.

        It hands the merge "never played" about something the adapter knows nothing
        about. `None` is the only honest answer, and it is the same answer `get_item`
        gives, so a caller never learns to tell the two apart.
        """
        assert await harness.adapter.get_watch_state("never-existed") is None

    async def test_get_watch_state_raises_when_the_source_is_unreachable(
        self, harness: SourceHarness
    ) -> None:
        """`get_item`'s most dangerous wrong implementation, one method over.

        Seeded first on purpose: against an empty source an adapter that answered `None`
        for a transport failure would look correct.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.given_watch_state(
            SourceWatchState(external_id="movie-1", position_seconds=1840, played=True)
        )
        await harness.go_offline()
        with pytest.raises(PortUnavailable):
            await harness.adapter.get_watch_state("movie-1")

    async def test_push_watch_state_is_visible_to_the_source(self, harness: SourceHarness) -> None:
        """Read back from the source's own state, not from a record of the call.

        A `pass` body, or a call to an endpoint that answers 200 and ignores the
        payload, both fail this and neither would fail an "it didn't raise" assertion.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.adapter.push_watch_state(
            "movie-1", WatchStateUpdate(position_seconds=600, played=False)
        )
        assert await harness.recorded_watch_state("movie-1") == (600, False)

    async def test_push_watch_state_marks_played(self, harness: SourceHarness) -> None:
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.adapter.push_watch_state(
            "movie-1", WatchStateUpdate(position_seconds=0, played=True)
        )
        recorded = await harness.recorded_watch_state("movie-1")
        assert recorded is not None
        assert recorded[1] is True

    async def test_push_watch_state_raises_on_failure(self, harness: SourceHarness) -> None:
        """The port's docstring: "best-effort" describes the caller, not this method.

        An adapter that swallowed the error would mean the caller's retry never gets
        enqueued and the write is simply lost.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.go_offline()
        with pytest.raises(PortUnavailable):
            await harness.adapter.push_watch_state(
                "movie-1", WatchStateUpdate(position_seconds=600, played=False)
            )

    # --- push ----------------------------------------------------------
    # The asymmetry these six are written around: `supports_push` is a *health* signal
    # and `SourceNotSupported` is a *capability* one, and the implication runs one way
    # only -- an adapter with a perfectly good channel reports `False` from the moment
    # it opens until the first message arrives on it.

    async def test_events_yields_what_the_source_pushed(self, harness: SourceHarness) -> None:
        """PRD 03's fast path, at its narrowest.

        Something changed on the source and the channel said so, naming the item. The
        play-history assertion is deliberately the same three-valued shape the walk case
        uses, and for the same reason: a push message is a *third* payload shape, so an
        adapter may carry the numbers or decline them -- and may not invent a `0`, which
        `merge_from_source` would write over real history permanently. `EmbyAdapter`
        passes on the absence branch and `FakeSourceAdapter` on the true-value branch,
        which is what makes it a contract rather than a restatement of one of them.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        last_played = datetime(2026, 7, 20, 21, 4, 0, tzinfo=UTC)
        await harness.given_watch_state(
            SourceWatchState(
                external_id="movie-1",
                position_seconds=91,
                played=False,
                play_count=7,
                last_played_at=last_played,
            )
        )
        async with harness.adapter.events() as events:
            await harness.push_event(
                SourceEvent(kind=SourceEventKind.WATCH_STATE_CHANGED, external_ids=("movie-1",))
            )
            event = await asyncio.wait_for(anext(aiter(events)), timeout=2.0)
        assert event.kind is SourceEventKind.WATCH_STATE_CHANGED
        assert event.external_ids == ("movie-1",)
        carried = {state.external_id: state for state in event.watch_states}
        if carried:
            # An adapter is permitted to carry the payload its upstream sent
            # and permitted not to; what it may not do is report a *wrong*
            # position. Same shape as the walk's play-history assertion.
            assert carried["movie-1"].position_seconds == 91
            assert carried["movie-1"].play_count in (None, 7), (
                f"a push event carried play_count="
                f"{carried['movie-1'].play_count!r} for an item played 7 times; the port "
                "permits None (this message cannot say) or the true value, and nothing else"
            )
            assert carried["movie-1"].last_played_at in (None, last_played)

    async def test_supports_push_is_false_until_a_message_arrives(
        self, harness: SourceHarness
    ) -> None:
        """The rule this port exists for, where every future adapter must satisfy it.

        A WebSocket handshake against a *nonexistent path* also upgrades and also
        receives `Sessions`, so an open connection is not evidence of anything -- and
        a `True` here is what the push gauge reports as delivering.
        """
        assert harness.adapter.supports_push is False
        async with harness.adapter.events() as events:
            assert harness.adapter.supports_push is False, (
                "the channel is open and nothing has arrived; an adapter that "
                "reports push available here is reporting a socket, not a channel"
            )
            await harness.push_event(
                SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("movie-1",))
            )
            await asyncio.wait_for(anext(aiter(events)), timeout=2.0)
            assert harness.adapter.supports_push is True

    async def test_push_messages_received_counts_what_arrived(self, harness: SourceHarness) -> None:
        """What `PushSupervisor` reads to tell a connection that delivered from one that did not.

        A count of messages rather than events, and the lane's rather than one
        connection's -- `EmbyAdapter`'s own cases pin both. Here, only that a delivered
        message moves it on every arm, through the port.
        """
        before = harness.adapter.push_messages_received
        async with harness.adapter.events() as events:
            await harness.push_event(
                SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("movie-1",))
            )
            await asyncio.wait_for(anext(aiter(events)), timeout=2.0)
        assert (before, harness.adapter.push_messages_received) == (0, 1)

    async def test_supports_push_goes_false_when_the_channel_stops_delivering(
        self, harness: SourceHarness
    ) -> None:
        """A channel that worked and then stopped is not a working channel.

        The failure `websockets`' own `ping_timeout` cannot see: a peer answering pongs
        while delivering nothing passes the keepalive.
        """
        if not harness.can_advance_push_clock():
            pytest.skip("this harness cannot advance its adapter's push clock")
        async with harness.adapter.events() as events:
            await harness.push_event(
                SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("movie-1",))
            )
            await asyncio.wait_for(anext(aiter(events)), timeout=2.0)
            assert harness.adapter.supports_push is True
            await harness.push_silence()
            await harness.advance_push_clock(harness.push_stale_after() + 1.0)
            assert harness.adapter.supports_push is False

    async def test_a_stalled_channel_raises_rather_than_hanging(
        self, harness: SourceHarness
    ) -> None:
        """The enforcement half.

        Reporting unhealthy is not enough: a lane holding a socket that will never
        deliver again has to be told to let go of it, or the reconnect that closes the
        gap never happens.
        """
        if not harness.can_advance_push_clock():
            pytest.skip("this harness cannot advance its adapter's push clock")
        async with harness.adapter.events() as events:
            await harness.push_event(
                SourceEvent(kind=SourceEventKind.ITEM_UPDATED, external_ids=("movie-1",))
            )
            await harness.push_silence()
            await harness.advance_push_clock(harness.push_stale_after() + 1.0)
            loop = asyncio.get_running_loop()
            started = loop.time()
            with pytest.raises(PortUnavailable):
                await asyncio.wait_for(anext(aiter(events)), timeout=5.0)
            elapsed = loop.time() - started
        assert elapsed < 1.0, (
            f"the channel took {elapsed:.1f}s to give up on a staleness window of "
            f"{harness.push_stale_after():.0f}s; the window is a duration on an injected "
            "clock, so a watchdog measuring real time would be untestable and this suite "
            "would be sleeping through one per case"
        )

    async def test_a_dropped_channel_raises_rather_than_ending_quietly(
        self, harness: SourceHarness
    ) -> None:
        """`list_items`' guarantee, one channel over.

        An iterator that *stopped* is indistinguishable from a source with nothing more
        to say, and a supervisor would record a clean shutdown and never reconnect -- so
        the source silently stops pushing until somebody notices by hand.
        """
        async with harness.adapter.events() as events:
            await harness.push_drop()
            with pytest.raises(PortUnavailable):
                await asyncio.wait_for(anext(aiter(events)), timeout=5.0)

    async def test_events_raises_source_not_supported_when_push_is_unavailable(
        self, harness: SourceHarness
    ) -> None:
        """The port's own "must agree with `supports_push`", in the one direction that holds.

        An adapter that advertises push it does not have makes the reconciler skip a
        source it is the only cover for.
        """
        if not harness.can_disable_push():
            pytest.skip("this harness cannot arrange an adapter with no push channel")
        await harness.disable_push()
        assert harness.adapter.supports_push is False
        with pytest.raises(SourceNotSupported):
            async with harness.adapter.events():
                pass

    # --- status --------------------------------------------------------

    async def test_verify_reports_a_healthy_source(self, harness: SourceHarness) -> None:
        status = await harness.adapter.verify()
        assert status.reachable is True
        assert status.authenticated is True

    async def test_verify_reports_bad_credentials_without_raising(
        self, harness: SourceHarness
    ) -> None:
        """Three states rather than a bool, because a route renders them.

        `GET /admin/sources/{id}/status` renders these states; it does not handle them,
        so `verify` returns rather than raising -- and reachable-but-unauthenticated is
        a *different* answer from unreachable, which is exactly what a bool could not
        say.
        """
        await harness.reject_credentials()
        status = await harness.adapter.verify()
        assert status.reachable is True
        assert status.authenticated is False

    async def test_verify_reports_an_unreachable_source(self, harness: SourceHarness) -> None:
        await harness.go_offline()
        status = await harness.adapter.verify()
        assert status.reachable is False
        assert status.authenticated is False

    async def test_verify_does_not_claim_push_without_evidence(
        self, harness: SourceHarness
    ) -> None:
        """An upgrade is not evidence; only received messages are.

        A WebSocket handshake against a *nonexistent* path also upgrades and also
        receives `Sessions`. Until a probe asserts on messages, `push_available` must be
        `None`, not `True`.
        """
        status = await harness.adapter.verify()
        assert status.push_available is not True

    async def test_supports_push_never_claims_a_channel_events_would_refuse(
        self, harness: SourceHarness
    ) -> None:
        """An adapter advertising push it does not have makes the reconciler skip it.

        The implication is one-way. An adapter that grounds its answer in messages
        reports `supports_push = False` from the moment its channel opens until the
        first message arrives, because a socket that upgraded and delivers nothing is
        the failure this port is built around -- so asserting the equivalence both ways
        would forbid exactly the honest implementation. What holds: `supports_push` may
        not be `True` for a channel `events()` refuses, and an adapter with no channel
        may not report `True`. Whether a *silent* channel reads `False` is a stronger
        claim and belongs to the health cases.
        """
        offered: bool
        try:
            async with harness.adapter.events():
                offered = True
        except SourceNotSupported:
            offered = False
        if not offered:
            assert harness.adapter.supports_push is False
        # And the converse is deliberately not asserted: `offered` with
        # `supports_push is False` is the normal state of a channel that has
        # not yet delivered.

    # --- lifecycle -----------------------------------------------------

    async def test_aclose_is_idempotent(self, harness: SourceHarness) -> None:
        """Both a `DELETE /admin/sources/{id}` and process shutdown can reach this."""
        await harness.adapter.aclose()
        await harness.adapter.aclose()

    async def test_operations_after_aclose_raise_port_unavailable(
        self, harness: SourceHarness
    ) -> None:
        """A closed `httpx.AsyncClient` raises a bare `RuntimeError`.

        That is *not* an `httpx.HTTPError`, so an adapter translating only
        `httpx.HTTPError` lets a raw stdlib exception cross the port boundary, where no
        caller written against `usher.ports.errors` can catch it.
        """
        await harness.given_item(MOVIE, changed_at=T0)
        await harness.adapter.aclose()
        with pytest.raises(PortUnavailable):
            await harness.adapter.get_item("movie-1")
        with pytest.raises(PortUnavailable):
            async for _ in harness.adapter.list_items():
                pass
