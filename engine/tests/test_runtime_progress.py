"""Bounded settlement work preserves facts while letting App reads proceed."""

from copy import deepcopy
from threading import Event, Thread

import pytest

from lifeworld.core.identifiers import identifier_scope
from lifeworld.core.native_time import NS, NativeWorldTime
from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from scripts.benchmark_city_horizon import build, YEAR


def test_settlement_slices_preserve_year_end_facts_and_rng():
    full, sliced = build(2), build(2)
    full.settle_until(YEAR)
    progress = []
    while sliced._settled_to < YEAR:
        before = sliced._settled_to
        sliced.settle_until(YEAR, max_moments=2)
        assert sliced._settled_to > before
        progress.append(sliced._settled_to)
    assert len(progress) > 2
    assert sliced.snapshot()["systems"] == full.snapshot()["systems"]
    assert sliced.rng.state() == full.rng.state()
    assert sliced.kernel.scheduler.next_due_sec() is None


@pytest.mark.parametrize(
    "horizon,ends_on_event", [(25 * 3600, True), (7 * 86400, False), (YEAR, False)]
)
def test_native_boundary_cuts_preserve_long_horizon_state_and_event_order(
    horizon, ends_on_event
):
    """Skipping empty clock saves must not flatten recurring business events."""
    with identifier_scope("native-horizon"):
        ordinary = build(2)
        ordinary.settle_until(horizon)
    with identifier_scope("native-horizon"):
        native = build(2)
        port = NativeWorldTime(WorldRuntimeCoordinator(native))
        cut = port.bind("horizon")
        cuts = []
        while cut["relative_ns"] < horizon * NS:
            before = cut
            cut = port.settle(
                "horizon",
                request_sequence=before["request_sequence"] + 1,
                minimum_ns=before["relative_ns"],
                relative_ns=horizon * NS,
            )
            assert cut["relative_ns"] > before["relative_ns"]
            if before["next_event_ns"] is not None:
                assert cut["relative_ns"] <= before["next_event_ns"]
            cuts.append((cut["relative_ns"], port.last_settlement_requires_save))

    assert len(cuts) >= 2
    assert any(requires_save for _, requires_save in cuts)
    # The 25-hour cut reaches the first bill's grace deadline exactly.
    assert cuts[-1] == (horizon * NS, ends_on_event)
    expected, actual = ordinary.snapshot(), native.snapshot()
    actual["native_clock"] = None
    assert actual == expected
    assert native.rng.state() == ordinary.rng.state()
    assert native.next_event_sec() == ordinary.next_event_sec()
    assert not native.kernel.faulted


def test_app_read_can_complete_between_sleep_slices(monkeypatch):
    world = build(1)
    coordinator = WorldRuntimeCoordinator(world)
    between, read_done = Event(), Event()
    results, failures = [], []
    original_settle = world.settle_until

    def short_slice(target, *, max_moments=None):
        return original_settle(target, max_moments=2 if max_moments else None)

    monkeypatch.setattr(world, "settle_until", short_slice)

    def yield_to_reader(_duration):
        if not between.is_set():
            between.set()
            assert read_done.wait(5), "App request blocked behind the whole sleep"

    monkeypatch.setattr("lifeworld.core.runtime_coordinator.sleep", yield_to_reader)

    def advance():
        try:
            results.append(coordinator.advance_by(YEAR))
        except BaseException as error:
            failures.append(error)

    worker = Thread(target=advance, daemon=True)
    worker.start()
    try:
        assert between.wait(5)
        at = coordinator.read("app:status", lambda: world.clock.seconds())
        assert 0 < at < YEAR
    finally:
        read_done.set()
        worker.join(10)
    assert not worker.is_alive() and not failures
    assert results == [YEAR]
    assert not world.kernel.faulted


@pytest.mark.parametrize("budget", [0, -1, True, 1.5])
def test_invalid_slice_budget_changes_no_state(budget):
    world = build(1)
    before = deepcopy(world.snapshot())
    with pytest.raises(ValueError):
        world.settle_until(YEAR, max_moments=budget)
    assert world.snapshot() == before
