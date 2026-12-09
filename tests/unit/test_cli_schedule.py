"""`usher schedule` and `usher schedule --once`."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes.llm_client import FakeLLMClient
from tests.fakes.metadata_provider import FakeMetadataProvider
from tests.unit.commands import configured, dispatched
from usher.cli import build_parser, main
from usher.composition import DefaultUserId
from usher.config import Settings
from usher.ports.events import NullEventPublisher
from usher.ports.scheduler import JobOutcome, ScheduledJob
from usher.services.presence_job import PRESENCE_JOB_NAME
from usher.services.scheduler import Scheduler


def _unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USHER_DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/usher")
    monkeypatch.setenv("USHER_SECRET_KEY", "0" * 32)


def _no_sync_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sync scheduler holding nothing, so the real job never dials the unreachable database."""

    def _build(
        settings: Settings, *, work: object, events: object, user_id: object
    ) -> tuple[Scheduler, None]:
        return Scheduler(tick_seconds=settings.scheduler_tick_seconds, lane="scheduler.sync"), None

    monkeypatch.setattr("usher.cli.build_sync_scheduler", _build)


def test_schedule_is_advertised_by_the_parser_in_both_forms() -> None:
    """`build_parser` declares `schedule` in both forms; a subcommand it omits never runs."""
    daemon = build_parser().parse_args(["schedule"])
    assert daemon.command == "schedule"
    assert daemon.once is False

    once = build_parser().parse_args(["schedule", "--once"])
    assert once.command == "schedule"
    assert once.once is True


def test_schedule_mirrors_works_argument_surface() -> None:
    """`schedule` carries the same arguments as `work`, so a flag added to one fails here."""
    schedule = vars(build_parser().parse_args(["schedule"]))
    work = vars(build_parser().parse_args(["work"]))
    assert set(schedule) == set(work) == {"command", "traceback", "once"}


def test_schedule_dispatches_to_the_scheduler_and_not_to_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both forms reach `_schedule`, each carrying its own `args.once`."""
    configured(monkeypatch)

    once = dispatched(monkeypatch, arm="_schedule", argv=["schedule", "--once"])
    daemon = dispatched(monkeypatch, arm="_schedule", argv=["schedule"])

    assert once + daemon == [{"once": True}, {"once": False}]


def test_one_tick_over_an_empty_registry_says_so_and_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One tick over an empty registry prints both numbers and returns.

    `ran` alone cannot distinguish *"nothing was due"* from *"nothing is
    registered"*, and `_schedule` builds an engine without opening a
    connection, so an unreachable database still reaches the line.
    """
    _unreachable(monkeypatch)

    def _served(*_: object, **__: object) -> None:
        raise AssertionError("usher schedule --once started the HTTP server")

    monkeypatch.setattr("uvicorn.run", _served)
    # The registry is substituted rather than shipped: this case is about the
    # *line* -- both numbers, and `0 of 0` being sayable at all -- which is a
    # property of `_schedule`, not of what happens to be registered today.
    monkeypatch.setattr(
        "usher.cli.build_scheduler",
        lambda settings, *, sessions, client, metadata, user_id: Scheduler(
            tick_seconds=settings.scheduler_tick_seconds
        ),
    )
    _no_sync_jobs(monkeypatch)

    main(["schedule", "--once"])

    # A whole line, not a substring: `main` also calls `configure_telemetry`,
    # whose serialised loguru sink shares stdout, so an equality against the
    # entire capture would be an assertion about logging.
    assert "0 of 0 scheduled jobs ran" in capsys.readouterr().out.splitlines()


class _Recent(ScheduledJob):
    """A job whose artefact was rebuilt an hour ago, against a daily period."""

    name = "recent"
    period = timedelta(days=1)

    def __init__(self) -> None:
        self.runs = 0

    async def last_done(self) -> datetime | None:
        return datetime.now(UTC) - timedelta(hours=1)

    async def run(self) -> JobOutcome:
        self.runs += 1
        return JobOutcome.DONE


def test_one_tick_does_not_run_a_job_whose_period_has_not_elapsed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--once` still gates on the job's period rather than running unconditionally.

    A `--once` that ignored the period would turn an operator's 3am crontab line
    into *"start the rebuild now"*. The reported `0 of 1` is the control: one job
    registered, none run.
    """
    _unreachable(monkeypatch)
    job = _Recent()

    def _build(
        settings: Settings, *, sessions: object, client: object, metadata: object, user_id: object
    ) -> Scheduler:
        scheduler = Scheduler(tick_seconds=settings.scheduler_tick_seconds)
        scheduler.register(job)
        return scheduler

    monkeypatch.setattr("usher.cli.build_scheduler", _build)
    _no_sync_jobs(monkeypatch)

    main(["schedule", "--once"])

    assert job.runs == 0, "`--once` ran a job whose period had not elapsed"
    assert "0 of 1 scheduled jobs ran" in capsys.readouterr().out.splitlines()


def test_schedule_hands_the_registry_its_own_client_and_closes_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The completion client and the provider are built once, here, and closed on the way out.

    Both factories are substituted, so the case reads what reached the registry rather
    than what a default `Settings` happens to build.
    """
    _unreachable(monkeypatch)
    client, provider = FakeLLMClient(), FakeMetadataProvider()
    closed: list[str] = []
    reported: list[bool] = []

    async def _client(settings: Settings, *, report: bool = True) -> tuple[object, object]:
        reported.append(report)

        async def aclose() -> None:
            closed.append("client")

        return client, aclose

    async def _provider(settings: Settings) -> tuple[object, object]:
        async def aclose() -> None:
            closed.append("provider")

        return provider, aclose

    handed: list[dict[str, object]] = []

    def _build(settings: Settings, *, sessions: object, **held: object) -> Scheduler:
        handed.append(held)
        return Scheduler(tick_seconds=settings.scheduler_tick_seconds)

    monkeypatch.setattr("usher.cli.llm_client", _client)
    monkeypatch.setattr("usher.cli.metadata_provider", _provider)
    monkeypatch.setattr("usher.cli.build_scheduler", _build)
    _no_sync_jobs(monkeypatch)

    main(["schedule", "--once"])

    assert len(handed) == 1
    assert handed[0]["client"] is client
    assert handed[0]["metadata"] is provider
    assert isinstance(handed[0]["user_id"], DefaultUserId)
    assert reported == [False], "the CLI prints its own line and logs no degradation"
    assert sorted(closed) == ["client", "provider"]
    assert "0 of 0 scheduled jobs ran" in capsys.readouterr().out.splitlines()


class _Due(ScheduledJob):
    """A job never done, so due at once, counting its runs."""

    period = timedelta(days=1)

    def __init__(self, name: str, *, fails: bool = False) -> None:
        self._name = name
        self.runs = 0
        self._fails = fails

    @property
    def name(self) -> str:
        return self._name

    async def last_done(self) -> datetime | None:
        return None

    async def run(self) -> JobOutcome:
        self.runs += 1
        if self._fails:
            raise RuntimeError(f"{self.name} failed on purpose")
        return JobOutcome.DONE


class _AgedPresence(_Recent):
    """The sync scheduler's job: done an hour ago, and answering one age reading."""

    name = PRESENCE_JOB_NAME

    def ages(self) -> Mapping[tuple[str, str], float]:
        return {("A", "presence"): 3_600.0}


class _StandIn(Scheduler):
    """A scheduler whose `tick` answers a fixed count and whose `run` returns at once."""

    def __init__(self, *, ran: int, lane: str = "scheduler") -> None:
        super().__init__(tick_seconds=300.0, lane=lane)
        self.ran = ran
        self.ticks = 0
        self.runs = 0

    async def tick(self) -> int:
        self.ticks += 1
        return self.ran

    async def run(self) -> None:
        self.runs += 1


def _stand_ins(
    monkeypatch: pytest.MonkeyPatch,
    general: Scheduler,
    sync: Scheduler,
    job: object = None,
    handed: list[dict[str, object]] | None = None,
) -> None:
    def _general(settings: Settings, **_: object) -> Scheduler:
        return general

    def _sync(
        settings: Settings, *, work: object, events: object, user_id: object
    ) -> tuple[Scheduler, object]:
        if handed is not None:
            handed.append({"work": work, "events": events, "user_id": user_id})
        return sync, job

    monkeypatch.setattr("usher.cli.build_scheduler", _general)
    monkeypatch.setattr("usher.cli.build_sync_scheduler", _sync)


def test_schedule_once_ticks_both_and_counts_both(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _unreachable(monkeypatch)
    general, sync = _StandIn(ran=1), _StandIn(ran=1, lane="scheduler.sync")
    general.register(_Due("general.one"))
    general.register(_Due("general.two"))
    sync.register(_Due("sync.one"))
    handed: list[dict[str, object]] = []
    _stand_ins(monkeypatch, general, sync, handed=handed)

    main(["schedule", "--once"])

    assert (general.ticks, sync.ticks) == (1, 1)
    assert "2 of 3 scheduled jobs ran" in capsys.readouterr().out.splitlines()
    assert len(handed) == 1
    assert isinstance(handed[0]["user_id"], DefaultUserId)
    assert isinstance(handed[0]["events"], NullEventPublisher)


@pytest.mark.parametrize("raises_on", ["sync", "general"], ids=["sync-raises", "general-raises"])
def test_a_job_raising_on_one_scheduler_does_not_stop_the_other(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raises_on: str
) -> None:
    """Real schedulers ticked in turn: a job's failure is contained by its own scheduler's tick.

    The other scheduler is still ticked, whichever of the two is ticked first.
    """
    _unreachable(monkeypatch)
    raising, passing = _Due("raising", fails=True), _Due("passing")
    general = Scheduler(tick_seconds=300.0)
    sync = Scheduler(tick_seconds=300.0, lane="scheduler.sync")
    (sync if raises_on == "sync" else general).register(raising)
    (general if raises_on == "sync" else sync).register(passing)
    _stand_ins(monkeypatch, general, sync)

    main(["schedule", "--once"])

    assert raising.runs == 1, "the premise: the raising job ran"
    assert passing.runs == 1
    assert "1 of 2 scheduled jobs ran" in capsys.readouterr().out.splitlines()


def test_schedule_runs_both_loops(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _unreachable(monkeypatch)
    general, sync = _StandIn(ran=0), _StandIn(ran=0, lane="scheduler.sync")
    general.register(_Due("general.one"))
    general.register(_Due("general.two"))
    sync.register(_Due("sync.one"))
    _stand_ins(monkeypatch, general, sync)

    main(["schedule"])

    assert (general.runs, sync.runs) == (1, 1)
    assert "scheduling 3 jobs every 300s" in capsys.readouterr().out.splitlines()


def test_schedule_registers_both_gauges(monkeypatch: pytest.MonkeyPatch) -> None:
    """What `usher schedule` registers is what the server's supervisor registers.

    The due gauge reads both schedulers, and the age gauge reads the presence job.
    """
    _unreachable(monkeypatch)
    general_job, presence = _Recent(), _AgedPresence()
    general = Scheduler(tick_seconds=300.0)
    general.register(general_job)
    sync = Scheduler(tick_seconds=300.0, lane="scheduler.sync")
    sync.register(presence)
    _stand_ins(monkeypatch, general, sync, job=presence)
    due_readers: list[Callable[[], Mapping[str, float]]] = []
    age_readers: list[object] = []
    monkeypatch.setattr("usher.composition.register_scheduler_gauges", due_readers.append)
    monkeypatch.setattr("usher.composition.register_sync_age_gauges", age_readers.append)

    main(["schedule", "--once"])

    assert len(due_readers) == 1
    assert set(due_readers[0]()) == {general_job.name, PRESENCE_JOB_NAME}
    assert age_readers == [presence.ages]


def test_schedule_once_ticks_the_sync_scheduler_first(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pass lasts minutes and the rebuild hours, so `--once` ticks the sync scheduler first."""
    _unreachable(monkeypatch)
    ticked: list[str] = []

    class _Noting(_StandIn):
        def __init__(self, label: str, **kwargs: str) -> None:
            super().__init__(ran=0, **kwargs)
            self.label = label

        async def tick(self) -> int:
            ticked.append(self.label)
            return await super().tick()

    general, sync = _Noting("general"), _Noting("sync", lane="scheduler.sync")
    _stand_ins(monkeypatch, general, sync)

    main(["schedule", "--once"])

    assert ticked == ["sync", "general"]
