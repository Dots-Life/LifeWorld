"""Tests for the time model: what must hold now that the clock tracks reality.

The refactor from hourly ticks to wall-clock seconds traded one determinism
guarantee for a weaker but sufficient one, and these tests pin down exactly
which one survived:

    GONE:  same seed + same actions → same timestamps
    KEPT:  same seed → same exogenous events, at the same world moments

Everything here exists to stop that second property regressing, plus the two
rules that motivated the change: tool calls do not move the clock, and time
cannot skip past work the agent owes.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from threading import Event, Thread

import pytest

from tests.background_fixture import build_background_world
from lifeworld.core.clock import MODE_FROZEN, MODE_WALL, WorldClock
from lifeworld.core.world import World
from lifeworld.worldgen import Persona, scheduling

PERSONA = "tests/fixtures/principal.json"


@pytest.fixture
def persona():
    return Persona.load(PERSONA)


def _process_trace(world, until_sec=2 * scheduling.DAY):
    world.settle_until(until_sec)
    simulation = world.get_system("simulation")
    return [
        (
            row["at_sec"],
            row["process_id"],
            json.dumps(row["sample"], sort_keys=True, ensure_ascii=False),
        )
        for row in simulation.samples
    ]


# =============================================================================
# The clock itself
# =============================================================================


class FakeMonotonic:
    """A hand-cranked time source, so wall mode is testable without sleeping."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def test_frozen_clock_only_moves_when_skipped():
    clock = WorldClock(
        epoch=datetime.fromisoformat("2026-09-01T00:00:00+08:00"), mode=MODE_FROZEN
    )
    assert clock.seconds() == 0
    assert clock.seconds() == 0  # reading it does not age it
    clock.skip(90)
    assert clock.seconds() == 90
    assert clock.now() == datetime.fromisoformat("2026-09-01T00:01:30+08:00")


def test_wall_clock_tracks_real_time():
    fake = FakeMonotonic()
    clock = WorldClock(
        epoch=datetime.fromisoformat("2026-09-01T00:00:00+08:00"),
        mode=MODE_WALL,
        monotonic=fake,
    )
    # A wall clock now begins on first contact, so say when that is;
    # the property under test is what happens once it is running.
    clock.start()
    assert clock.seconds() == 0
    fake.advance(42.7)
    assert clock.seconds() == 42  # whole seconds, no float drift


def test_wall_clock_rate_scales_elapsed_time():
    fake = FakeMonotonic()
    clock = WorldClock(mode=MODE_WALL, rate=60.0, monotonic=fake)
    # A wall clock now begins on first contact, so say when that is;
    # the property under test is what happens once it is running.
    clock.start()
    fake.advance(10)
    assert clock.seconds() == 600  # 10 real seconds → 10 world minutes


def test_frequent_world_sync_preserves_subsecond_wall_time():
    fake = FakeMonotonic()
    world = World(mode=MODE_WALL)
    world.clock._monotonic = fake
    world.clock._base = 0
    # A wall clock begins on first contact rather than at construction, so a
    # test that reaches past start() has to say so itself.
    world.clock.start()
    world.clock._anchor = fake()

    for _ in range(4):
        fake.advance(0.25)
        world.sync()

    assert world.clock.seconds() == 1
    assert world._settled_to == 1


def test_a_slow_settlement_moment_does_not_fault_the_world():
    """A moment is a discrete instant, even when its handlers are slow.

    In wall mode the clock keeps running, so a handler that took longer than one
    world second left the clock past the instant being settled -- and the next
    moment's positioning check fail-stopped the entire world with "clock is not
    positioned at settlement moment", which reached the agent as every app being
    permanently unavailable.
    """

    fake = FakeMonotonic()
    world = World(mode=MODE_WALL)
    world.clock._monotonic = fake
    world.clock.start()
    world.clock._anchor = fake()

    slow_moments = []
    original = world._settle_moment_pinned

    def slow(now_sec):
        # Burn several world seconds inside the moment, as a real handler that
        # waits on an actor or a projection does.
        fake.advance(4.0)
        slow_moments.append((now_sec, world.clock.seconds()))
        return original(now_sec)

    world._settle_moment_pinned = slow
    world.settle_until(3)

    # The reading stayed exactly at the moment being settled, and the elapsed
    # real time is not simply discarded: the clock ends at or past the target.
    assert [reading for _, reading in slow_moments] == [
        moment for moment, _ in slow_moments
    ]
    assert world.clock.seconds() >= 3
    assert not world.kernel.faulted


@pytest.mark.parametrize("mode", [MODE_FROZEN, MODE_WALL])
@pytest.mark.parametrize("actor_pending", [False, True])
def test_sync_pins_final_observations_and_refresh_to_the_settled_prefix(
    monkeypatch, mode, actor_pending
):
    fake = FakeMonotonic()
    world = World(mode=mode)
    world.clock._monotonic = fake
    world.clock.rebase(10)
    fake.advance(0.25)

    class PendingActor:
        def next_wakeup_sec(self, now_sec):
            return None

        def has_pending_inference(self):
            return actor_pending

        def poll(self, now_sec):
            return 0

    world.attach_actor_runtime(PendingActor())
    original_moment = world._settle_moment_pinned
    original_drain = world._drain_observers
    observed = []
    refreshed = []

    def slow_moment(now_sec):
        fake.advance(4)
        return original_moment(now_sec)

    def slow_drain(now_sec):
        fake.advance(2)
        observed.append((now_sec, world.clock.seconds()))
        return original_drain(now_sec)

    class SlowApp:
        def refresh_state(self):
            fake.advance(3)
            refreshed.append(world.clock.seconds())

    monkeypatch.setattr(world, "_settle_moment_pinned", slow_moment)
    monkeypatch.setattr(world, "_drain_observers", slow_drain)
    world.ctx._apps["slow"] = SlowApp()
    world.sync()

    stable_sec = 0 if actor_pending else 10
    assert observed == [(0, 0), (stable_sec, stable_sec)]
    assert refreshed == [stable_sec]
    assert world._settled_to == stable_sec
    assert world.clock.mode == mode
    assert not world.kernel.faulted
    # Four seconds in a handler, two per observation pass, three in refresh.
    # Account for all eleven once, preserving the original fractional second.
    assert world.clock.seconds() == (21 if mode == MODE_WALL else 10)
    fake.advance(0.75)
    assert world.clock.seconds() == (22 if mode == MODE_WALL else 10)


def test_skip_does_not_double_count_elapsed_real_time():
    """A skip re-anchors, so the real seconds before it are not counted twice."""
    fake = FakeMonotonic()
    clock = WorldClock(mode=MODE_WALL, monotonic=fake)
    # A wall clock now begins on first contact, so say when that is;
    # the property under test is what happens once it is running.
    clock.start()
    fake.advance(100)
    clock.skip(1000)
    assert clock.seconds() == 1100
    fake.advance(50)
    assert clock.seconds() == 1150


def test_clock_never_runs_backwards():
    clock = WorldClock(mode=MODE_FROZEN)
    clock.skip(500)
    with pytest.raises(ValueError):
        clock.skip(-1)
    clock.skip_to(100)  # already past → no-op, not a rewind
    assert clock.seconds() == 500


def test_wall_clock_skip_is_atomic_for_concurrent_readers():
    class BlockingMonotonic:
        def __init__(self):
            self.calls = 0
            self.anchor_started = Event()
            self.release_anchor = Event()

        def __call__(self):
            self.calls += 1
            if self.calls == 1:
                return 0.0
            if self.calls == 3:
                self.anchor_started.set()
                assert self.release_anchor.wait(timeout=2)
            return 10.0

    monotonic = BlockingMonotonic()
    clock = WorldClock(mode=MODE_WALL, monotonic=monotonic)
    # A wall clock begins on first contact rather than at construction. Mark it
    # started without taking a reading, so the call sequence this fixture counts
    # is exactly the one inside skip() -- the subject of the test.
    clock._started = True
    skip = Thread(target=clock.skip, args=(0,))
    skip.start()
    assert monotonic.anchor_started.wait(timeout=2)

    observed: list[int] = []
    reader = Thread(target=lambda: observed.append(clock.seconds()))
    reader.start()
    reader.join(timeout=0.05)
    assert reader.is_alive(), "reader observed a half-updated clock anchor"

    monotonic.release_anchor.set()
    skip.join(timeout=2)
    reader.join(timeout=2)
    assert observed == [10]


def test_sec_of_and_at_round_trip():
    clock = WorldClock(epoch=datetime.fromisoformat("2026-09-01T00:00:00+08:00"))
    moment = datetime.fromisoformat("2026-09-17T14:23:07+08:00")
    assert clock.at(clock.sec_of(moment)) == moment


# =============================================================================
# The determinism that had to survive
# =============================================================================


# =============================================================================
# Tool calls do not move the clock
# =============================================================================


# =============================================================================
# Skipping respects work the agent owes
# =============================================================================


# =============================================================================
# Snapshot / restore
# =============================================================================


# ---------------------------------------------------------------------------
# When the clock starts
# ---------------------------------------------------------------------------


def test_wall_clock_waits_for_first_contact():
    """Building a world, and waiting for an operator, must not age it.

    Anchoring at construction charged both to world time. A premise declared to
    begin at the epoch was then already in the past by the time it was
    scheduled, so whether a task compiled at all depended on how fast the host
    was -- it broke on a small machine and passed on a large one.
    """
    from datetime import timedelta, timezone

    from lifeworld.core.clock import MODE_WALL, WorldClock

    reading = [0.0]
    tz = timezone(timedelta(hours=8))
    clock = WorldClock(
        epoch=datetime(2026, 9, 1, 8, 30, tzinfo=tz),
        mode=MODE_WALL,
        rate=1.0,
        monotonic=lambda: reading[0],
        timezone_name=tz,
    )

    assert clock.started is False
    reading[0] += 600.0
    assert clock.seconds() == 0, "an untouched world must not age"

    clock.start()
    reading[0] += 5.0
    assert clock.seconds() == 5, "time runs once someone is there"


def test_starting_the_clock_is_idempotent():
    """Every entry point calls it, so the first must win and the rest be free."""
    from datetime import timedelta, timezone

    from lifeworld.core.clock import MODE_WALL, WorldClock

    reading = [0.0]
    tz = timezone(timedelta(hours=8))
    clock = WorldClock(
        epoch=datetime(2026, 9, 1, 8, 30, tzinfo=tz),
        mode=MODE_WALL,
        rate=1.0,
        monotonic=lambda: reading[0],
        timezone_name=tz,
    )
    clock.start()
    reading[0] += 10.0
    clock.start()  # must not re-anchor and discard those ten seconds
    assert clock.seconds() == 10


def test_settling_before_first_contact_does_not_start_the_clock():
    """The build settles initial state; that is not the scenario beginning."""
    from datetime import timedelta, timezone

    from lifeworld.core.clock import MODE_WALL, WorldClock

    reading = [0.0]
    tz = timezone(timedelta(hours=8))
    clock = WorldClock(
        epoch=datetime(2026, 9, 1, 8, 30, tzinfo=tz),
        mode=MODE_WALL,
        rate=1.0,
        monotonic=lambda: reading[0],
        timezone_name=tz,
    )
    with clock.settlement_target() as target:
        assert target == 0
        reading[0] += 30.0
    assert clock.seconds() == 0
    assert clock.started is False


def test_an_explicit_jump_starts_the_clock():
    """A sleep before any observation must not advance and then freeze."""
    from datetime import timedelta, timezone

    from lifeworld.core.clock import MODE_WALL, WorldClock

    reading = [0.0]
    tz = timezone(timedelta(hours=8))
    clock = WorldClock(
        epoch=datetime(2026, 9, 1, 8, 30, tzinfo=tz),
        mode=MODE_WALL,
        rate=1.0,
        monotonic=lambda: reading[0],
        timezone_name=tz,
    )
    clock.skip(3600)
    assert clock.started is True
    reading[0] += 4.0
    assert clock.seconds() == 3604, "wall flow continues after the jump"


def test_a_restored_world_is_already_running():
    """It resumes where it left off; it must not freeze until touched."""
    from datetime import timedelta, timezone

    from lifeworld.core.clock import MODE_WALL, WorldClock

    reading = [0.0]
    tz = timezone(timedelta(hours=8))
    clock = WorldClock(
        epoch=datetime(2026, 9, 1, 8, 30, tzinfo=tz),
        mode=MODE_WALL,
        rate=1.0,
        monotonic=lambda: reading[0],
        timezone_name=tz,
    )
    clock.rebase(7200)
    assert clock.started is True
    reading[0] += 3.0
    assert clock.seconds() == 7203


def test_same_seed_gives_an_identical_process_trace(persona):
    a = build_background_world(persona, seed=43)
    b = build_background_world(persona, seed=43)
    trace = _process_trace(a)
    assert trace == _process_trace(b)
    assert len(trace) > 10


def test_different_seeds_give_different_process_traces(persona):
    a = build_background_world(persona, seed=43)
    b = build_background_world(persona, seed=44)
    assert _process_trace(a) != _process_trace(b)


def test_timeline_is_independent_of_how_the_clock_got_there(persona):
    """The property the whole refactor exists to protect.

    A slow agent and a fast one must meet the same events at the same world
    moments. Under the old per-tick sampling the number of RNG draws depended
    on how the clock advanced, so this failed by construction.
    """
    w_jump = build_background_world(persona, seed=43)
    w_step = build_background_world(persona, seed=43)

    w_jump.clock.skip(10 * scheduling.DAY)
    w_jump.sync()

    for _ in range(240):  # same span, one hour at a time
        w_step.clock.skip(scheduling.HOUR)
        w_step.sync()

    assert w_jump.clock.seconds() == w_step.clock.seconds()
    jump_samples = w_jump.get_system("simulation").samples
    step_samples = w_step.get_system("simulation").samples
    assert jump_samples == step_samples
    assert jump_samples, "ten days should execute background processes"


def test_process_ticks_do_not_all_land_on_the_hour(persona):
    world = build_background_world(persona, seed=43)
    trace = _process_trace(world, 6 * scheduling.HOUR)
    offsets = {at_sec % 3600 for at_sec, _process_id, _sample in trace}
    assert len(offsets) > 1, f"processes look hour-aligned: {sorted(offsets)}"


def test_restore_recovers_the_moment_and_does_not_replay_the_past(persona):
    world = build_background_world(persona, seed=43)
    world.clock.skip(20 * scheduling.DAY)
    world.sync()
    simulation = world.get_system("simulation")
    ticks_before = {
        process_id: row["tick"] for process_id, row in simulation.runtime.items()
    }
    samples_before = deepcopy(simulation.samples)
    assert samples_before
    snap = json.loads(json.dumps(world.snapshot()))  # survives a JSON round trip

    restored = build_background_world(persona, seed=43)
    restored.restore(snap)
    restored_simulation = restored.get_system("simulation")

    assert restored.clock.seconds() == world.clock.seconds()
    assert {
        process_id: row["tick"]
        for process_id, row in restored_simulation.runtime.items()
    } == ticks_before
    restored.sync()
    assert restored_simulation.samples == samples_before, "past ticks must not re-fire"
