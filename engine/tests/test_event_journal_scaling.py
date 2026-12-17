from __future__ import annotations

import copy

import pytest
import sqlite3

from lifeworld.core.clock import WorldClock
from lifeworld.core.event_bus import EventBus
from lifeworld.core.event_contracts import (
    AudienceContract,
    CAUSAL_ROLE_INTERNAL,
    build_builtin_event_registry,
)
from lifeworld.core.events import Event
from lifeworld.core.storage import save_sqlite
from lifeworld.core.world import World
from lifeworld.kernel.event_store import EventStore


def _register_tick(world: World) -> None:
    world.bus.contracts.register_internal(
        "JournalTick",
        required=("value",),
        properties={"value": ("number",)},
        categories=("system",),
        producer_systems=("journal_test",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )


def test_event_store_snapshot_keeps_events_only_in_commit_envelopes() -> None:
    world = World(seed=31)
    _register_tick(world)
    first = world.publish_external_event(
        Event("JournalTick", {"value": 1}, source="system:journal_test")
    )
    world.publish_external_event(
        Event("JournalTick", {"value": 2}, source="system:journal_test")
    )

    stored = world.kernel.event_store.snapshot()
    assert "events" not in stored
    assert sum(len(commit["events"]) for commit in stored["commits"]) == 2
    assert [row["event_id"] for row in world.kernel.event_store.events()] == [
        first.event_id,
        "evt_1",
    ]

    legacy = copy.deepcopy(stored)
    legacy["schema_version"] = "2.0"
    legacy["events"] = list(world.kernel.event_store.events())

    with pytest.raises(ValueError, match="invalid event store snapshot"):
        EventStore().restore(legacy)


def test_event_bus_log_is_bounded_but_authoritative_history_and_return_survive() -> (
    None
):
    world = World(seed=32)
    _register_tick(world)
    world.bus.max_log_events = 2

    for value in range(5):
        returned = world.publish_external_event(
            Event("JournalTick", {"value": value}, source="system:journal_test")
        )

    assert len(world.bus.log) == 2
    assert [event.payload["value"] for event in world.bus.log] == [3, 4]
    assert len(world.kernel.event_store.events()) == 5
    assert returned.event_id == "evt_4"
    assert (
        world.kernel.event_store.causal_chain(returned.causal_chain_id)[-1]["event_id"]
        == "evt_4"
    )


def test_event_bus_transaction_trace_is_bounded_and_retained_for_diagnostics() -> None:
    clock = WorldClock()
    contracts = build_builtin_event_registry()
    contracts.register_internal(
        "TraceTick",
        required=(),
        properties={"metadata": ("object",)},
        categories=("system",),
        producer_systems=("trace_test",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )
    bus = EventBus(clock, contracts, max_log_events=1, max_events_per_commit=2)
    store = EventStore()
    bus.subscribe_all(store.record, priority=100, subscriber_name="store")

    store.begin("failed-attempt")
    bus.begin_commit("failed-attempt", 0)
    for _ in range(2):
        bus.publish(Event("TraceTick", source="system:trace_test"))
    with pytest.raises(RuntimeError, match="per-commit limit"):
        bus.publish(Event("TraceTick", source="system:trace_test"))

    assert len(bus.log) == 1
    assert bus.attempt_event_count == 3
    assert len(bus.attempt_events()) == 3
    bus.abandon_commit()
    store.abandon()
    assert bus.attempt_event_count == 3
    assert len(bus.attempt_events()) == 3
    assert store.events() == ()


def test_sqlite_export_uses_full_commit_journal_when_bus_view_is_evicted(
    tmp_path,
) -> None:
    world = World(seed=33)
    _register_tick(world)
    world.bus.max_log_events = 2
    for value in range(5):
        world.publish_external_event(
            Event("JournalTick", {"value": value}, source="system:journal_test")
        )

    path = tmp_path / "world.db"
    save_sqlite(world.snapshot(), path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM event_log").fetchone()[0] == 5
