from __future__ import annotations

import json

from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    KernelCapabilityGrant,
    KernelPort,
)
from lifeworld.core.event_contracts import AudienceContract, CAUSAL_ROLE_INTERNAL
from lifeworld.core.events import Event
from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope, CommandPlan, ScheduleRequest


def test_kernel_port_enforces_capability_and_idempotency():
    world = World(seed=7)
    observed = []
    world.bus.contracts.register_internal(
        "CounterIncremented",
        required=("amount",),
        properties={"amount": ("number",)},
        categories=("system",),
        producer_systems=("test_counter",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )
    world.bus.subscribe(
        "CounterIncremented",
        lambda event: observed.append(event.payload["amount"]),
        subscriber_name="test_counter",
    )

    world.kernel.registry.register_command(
        "counter.increment",
        lambda command: CommandPlan(
            result={"value": command.payload["amount"]},
            events=(
                Event(
                    "CounterIncremented",
                    {"amount": command.payload["amount"]},
                    source=command.source,
                ),
            ),
            changed_refs=("counter:main",),
        ),
        producer_system="test_counter",
    )
    permissions = AppPermissionProfile(
        app_id="counter-app",
        kernel=(KernelCapabilityGrant("counter.increment"),),
    )
    port = KernelPort(world.kernel, permissions, actor_id="user-1")

    first = port.intent(
        "counter.increment",
        {"amount": 3},
        idempotency_key="increment-once",
    )
    second = port.intent(
        "counter.increment",
        {"amount": 3},
        idempotency_key="increment-once",
    )

    assert first.ok and second.ok
    assert observed == [3]
    assert first.changed_refs == ("counter:main",)
    assert first.kernel_revision == 1
    assert second.as_dict() == first.as_dict()


def test_scheduler_orders_commands_and_survives_snapshot_restore():
    world = World(seed=11)
    for event_type in ("First", "Second"):
        world.bus.contracts.register_internal(
            event_type,
            required=("position",),
            properties={"position": ("number",)},
            categories=("system",),
            producer_systems=("test",),
            consumer_systems=(),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )
    world.kernel.scheduler.schedule(
        ScheduleRequest(
            due_sec=120,
            command=CommandEnvelope(
                "kernel.publish_event",
                {
                    "event_type": "Second",
                    "payload": {"position": 2},
                    "source": "system:test",
                },
            ),
            owner_system="test",
            priority=20,
        )
    )
    world.kernel.scheduler.schedule(
        ScheduleRequest(
            due_sec=60,
            command=CommandEnvelope(
                "kernel.publish_event",
                {
                    "event_type": "First",
                    "payload": {"position": 1},
                    "source": "system:test",
                },
            ),
            owner_system="test",
            priority=10,
        )
    )

    snapshot = json.loads(json.dumps(world.snapshot()))
    restored = World(seed=11)
    for event_type in ("First", "Second"):
        restored.bus.contracts.register_internal(
            event_type,
            required=("position",),
            properties={"position": ("number",)},
            categories=("system",),
            producer_systems=("test",),
            consumer_systems=(),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )
    restored.restore(snapshot)

    assert restored.next_event_sec() == 60
    restored.settle_until(60)
    assert [event.type for event in restored.bus.log] == ["First"]
    assert restored.next_event_sec() == 120
    restored.settle_until(120)
    assert [event.type for event in restored.bus.log] == ["First", "Second"]
    assert [event.event_id for event in restored.bus.log] == ["evt_0", "evt_1"]


def test_unit_of_work_rejects_stale_revision_before_publishing():
    world = World(seed=3)
    world.bus.contracts.register_internal(
        "RecordUpdated",
        required=("value",),
        properties={"value": ("string",)},
        categories=("system",),
        producer_systems=("test_records",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )
    world.kernel.registry.register_command(
        "record.update",
        lambda command: CommandPlan(
            result={"ok": True},
            events=(Event("RecordUpdated", {"value": command.payload["value"]}),),
            changed_refs=("record:1",),
        ),
        producer_system="test_records",
    )

    first = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "record.update",
                {"value": "a"},
                aggregate_ref="record:1",
                expected_revision=0,
            ),
        )
    )
    stale = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "record.update",
                {"value": "b"},
                aggregate_ref="record:1",
                expected_revision=0,
            ),
        )
    )

    assert first.ok
    assert not stale.ok
    assert stale.error_code == "revision_conflict"
    assert [event.payload["value"] for event in world.bus.log] == ["a"]


def test_event_store_keeps_causal_history_in_world_snapshot():
    world = World(seed=5)
    world.bus.contracts.register_internal(
        "RootEvent",
        required=("value",),
        properties={"value": ("number",)},
        categories=("system",),
        producer_systems=("test_root",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )
    stamped = world.bus.publish(
        Event("RootEvent", {"value": 1}, source="system:test_root"), new_chain=True
    )
    snapshot = json.loads(json.dumps(world.snapshot()))

    assert (
        world.kernel.event_store.causal_chain(stamped.causal_chain_id)[0]["type"]
        == "RootEvent"
    )

    restored = World(seed=5)
    restored.bus.contracts.register_internal(
        "RootEvent",
        required=("value",),
        properties={"value": ("number",)},
        categories=("system",),
        producer_systems=("test_root",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )
    restored.restore(snapshot)
    history = restored.kernel.event_store.causal_chain(stamped.causal_chain_id)
    assert len(history) == 1
    assert history[0]["payload"] == {"value": 1}
