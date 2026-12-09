"""The scheduler gauge's reader slot."""

from collections.abc import Iterable, Iterator

import pytest
from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint

from usher import telemetry


def _observations(callback_result: Iterable[Observation]) -> list[tuple[float, str]]:
    return [(one.value, str((one.attributes or {})["scheduled_job"])) for one in callback_result]


@pytest.fixture(autouse=True)
def _unregistered() -> Iterator[None]:
    """A registration outlives the test that made it; the slot is module state."""
    yield
    telemetry._scheduler.clear()
    telemetry._sync_age.clear()


def test_an_unregistered_scheduler_reader_observes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No reader means no observation.

    Zero would read as "exactly due".
    """
    monkeypatch.setattr("usher.telemetry._scheduler._read", None)

    assert list(telemetry._observe_job_due(CallbackOptions())) == []


def test_a_registered_reader_observes_one_series_per_job() -> None:
    telemetry.register_scheduler_gauges(lambda: {"retention": -42.0, "rebuild": 7.5})

    observed = _observations(telemetry._observe_job_due(CallbackOptions()))

    assert sorted(observed) == [(-42.0, "retention"), (7.5, "rebuild")]


def test_a_second_registration_replaces_the_first_reader() -> None:
    """The SDK keeps only the first instrument, so the reader must be replaceable."""
    telemetry.register_scheduler_gauges(lambda: {"first": 1.0})
    telemetry.register_scheduler_gauges(lambda: {"second": 2.0})

    observed = _observations(telemetry._observe_job_due(CallbackOptions()))

    assert observed == [(2.0, "second")]


def test_the_sync_age_gauge_reports_each_source_and_kind() -> None:
    telemetry.register_sync_age_gauges(
        lambda: {("A", "presence"): 3_600.5, ("B", "presence"): 42.0}
    )

    observed = [
        (one.value, dict(one.attributes or {}))
        for one in telemetry._observe_sync_age(CallbackOptions())
    ]

    assert sorted(observed, key=lambda one: one[0]) == [
        (42.0, {"source": "B", "kind": "presence"}),
        (3_600.5, {"source": "A", "kind": "presence"}),
    ]


def test_an_unregistered_sync_age_reader_observes_nothing() -> None:
    assert list(telemetry._observe_sync_age(CallbackOptions())) == []


def test_the_sync_age_gauge_is_registered_as_usher_sync_age_in_seconds() -> None:
    """The instrument itself: its name, its unit, its meter, and one point per reading."""
    reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    telemetry.register_sync_age_gauges(lambda: {("A", "presence"): 1_234.5})

    data = reader.get_metrics_data()
    assert data is not None
    found = [
        (scope.scope.name, metric)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "usher.sync.age"
    ]

    assert len(found) == 1
    meter, metric = found[0]
    assert meter == "usher.sync"
    assert metric.unit == "s"
    points = list(metric.data.data_points)
    assert len(points) == 1
    assert isinstance(points[0], NumberDataPoint)
    assert points[0].value == 1_234.5
    assert dict(points[0].attributes or {}) == {"source": "A", "kind": "presence"}
