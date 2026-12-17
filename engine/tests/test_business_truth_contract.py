from __future__ import annotations

from copy import deepcopy
import re

import pytest

from lifeworld.apps.kernel_protocol import KernelCapabilityGrant, KernelQuery
from lifeworld.apps.package_schema import list_installed_packages
from lifeworld.core.business_truth import (
    BusinessCorrelationContract,
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    command_trigger,
    event_trigger,
    BusinessTruthError,
    BusinessTruthRegistry,
    reference_field,
    scalar_field,
    typed_extension_field,
)
from lifeworld.core.world import World
from lifeworld.domain.communication import CommunicationSystem
from lifeworld.kernel import CommandEnvelope
from lifeworld.worldgen import Persona


def _record(
    *,
    field_contracts=None,
    lifecycle=None,
) -> BusinessRecordContract:
    fields = field_contracts or (
        scalar_field("record_id", "scalar.identifier"),
        scalar_field("status", "scalar.state"),
    )
    state = lifecycle or BusinessLifecycle(
        "status",
        ("done", "pending"),
        ("pending",),
        ("done",),
        (
            BusinessStateEffect(command_trigger("work.create"), "", "pending", False),
            BusinessStateEffect(
                command_trigger("work.complete"), "pending", "done", False
            ),
        ),
    )
    names = tuple(field.name for field in fields)
    return BusinessRecordContract(
        "work.record",
        "record_id",
        fields,
        state,
        (BusinessProjection("work.read", "records[]", names),),
    )


def _register(registry: BusinessTruthRegistry, record: BusinessRecordContract) -> None:
    registry.register_system(
        "work", (record,), (), query_producers={"work.read": "work"}
    )


def test_lifecycle_mutation_must_be_owned_by_record_system() -> None:
    registry = BusinessTruthRegistry()
    _register(registry, _record())

    with pytest.raises(BusinessTruthError, match="not work"):
        registry.validate_complete(
            event_contracts={},
            event_subscribers={},
            command_producers={
                "work.create": "payments",
                "work.complete": "work",
            },
        )


def test_typed_extension_registration_is_closed_and_final_validation_fails() -> None:
    extension = typed_extension_field("tags", "capability.realization_set")
    record = _record(
        field_contracts=(
            scalar_field("record_id", "scalar.identifier"),
            scalar_field("status", "scalar.state"),
            extension,
        )
    )
    registry = BusinessTruthRegistry()
    _register(registry, record)

    with pytest.raises(BusinessTruthError, match="unregistered typed field"):
        registry.validate_complete(
            event_contracts={},
            event_subscribers={},
            command_producers={"work.create": "work", "work.complete": "work"},
        )

    registry.register_value_contract("capability.realization_set", lambda value: None)
    with pytest.raises(BusinessTruthError, match="duplicate business value contract"):
        registry.register_value_contract(
            "capability.realization_set", lambda value: None
        )


def test_projection_sample_executes_every_field_codec() -> None:
    registry = BusinessTruthRegistry()
    _register(registry, _record())
    valid = {"records": [{"record_id": "record:1", "status": "pending"}]}
    assert registry.validate_projection_sample("work.record", "work.read", valid) == (
        "record:1",
    )

    invalid = deepcopy(valid)
    invalid["records"][0]["status"] = "invented"
    with pytest.raises(BusinessTruthError, match="unknown lifecycle state"):
        registry.validate_projection_sample("work.record", "work.read", invalid)

    invalid = deepcopy(valid)
    invalid["records"][0]["record_id"] = 1
    with pytest.raises(BusinessTruthError, match="scalar.identifier"):
        registry.validate_projection_sample("work.record", "work.read", invalid)


def test_registration_is_atomic_when_correlation_is_invalid() -> None:
    registry = BusinessTruthRegistry()
    record = _record()
    invalid = BusinessCorrelationContract(
        "work.invalid",
        "work.record",
        "missing_ref",
        "work.record",
        "record_id",
        "one_to_one",
        "optional",
        (),
    )
    with pytest.raises(BusinessTruthError, match="invalid source field"):
        registry.register_system(
            "work",
            (record,),
            (invalid,),
            query_producers={"work.read": "work"},
        )
    assert registry.records == {}
    assert registry.correlations == {}


def test_correlation_requires_matching_typed_reference() -> None:
    registry = BusinessTruthRegistry()
    target = BusinessRecordContract(
        "target.record",
        "target_id",
        (scalar_field("target_id", "scalar.identifier"),),
        BusinessLifecycle("", (), (), (), ()),
        (BusinessProjection("target.read", "records[]", ("target_id",)),),
    )
    registry.register_system(
        "target", (target,), (), query_producers={"target.read": "target"}
    )
    source = _record(
        field_contracts=(
            scalar_field("record_id", "scalar.identifier"),
            scalar_field("status", "scalar.state"),
            reference_field("target_id", "target.record", optional=True),
        )
    )
    correlation = BusinessCorrelationContract(
        "work.target",
        "work.record",
        "target_id",
        "target.record",
        "target_id",
        "many_to_one",
        "required_when_states",
        ("done",),
    )
    registry.register_system(
        "work", (source,), (correlation,), query_producers={"work.read": "work"}
    )
    registry.validate_complete(
        command_producers={"work.create": "work", "work.complete": "work"},
        event_contracts={},
        event_subscribers={},
    )
    with pytest.raises(BusinessTruthError, match="required reference is empty"):
        registry.validate_projection_sample(
            "work.record",
            "work.read",
            {"records": [{"record_id": "record:1", "status": "done", "target_id": ""}]},
        )


def test_event_trigger_requires_registered_contract_and_real_owner_subscription() -> (
    None
):
    registry = BusinessTruthRegistry()
    lifecycle = BusinessLifecycle(
        "status",
        ("done", "pending"),
        ("pending",),
        ("done",),
        (
            BusinessStateEffect(event_trigger("WorkCreated"), "", "pending", False),
            BusinessStateEffect(
                event_trigger("WorkCompleted"), "pending", "done", False
            ),
        ),
    )
    _register(registry, _record(lifecycle=lifecycle))

    with pytest.raises(BusinessTruthError, match="no registered contract"):
        registry.validate_complete(
            command_producers={},
            event_contracts={},
            event_subscribers={
                "WorkCreated": ("work",),
                "WorkCompleted": ("work",),
            },
        )
    contracts = {"WorkCreated": object(), "WorkCompleted": object()}
    with pytest.raises(BusinessTruthError, match="not subscribed"):
        registry.validate_complete(
            command_producers={},
            event_contracts=contracts,
            event_subscribers={"WorkCreated": ("work",)},
        )
    registry.validate_complete(
        command_producers={},
        event_contracts=contracts,
        event_subscribers={
            "WorkCreated": ("work",),
            "WorkCompleted": ("work",),
        },
    )


def test_function_subscriber_cannot_claim_a_system_owner() -> None:
    world = World()
    world.bus.subscribe(
        "OrderCreated",
        lambda _event: None,
        subscriber_name="orders",
    )

    assert world.bus.subscription_owners()["OrderCreated"] == ()


def _send_message(
    world: World,
    *,
    actor: str,
    recipient: str,
    message_id: str,
    thread_id: object = None,
):
    payload = {
        "message_id": message_id,
        "recipient_ref": recipient,
        "body": "请确认",
    }
    if thread_id is not None:
        payload["thread_id"] = thread_id
    return world.kernel.execute_batch(
        (
            CommandEnvelope(
                "communication.message.send",
                payload,
                actor_ref=actor,
                source="test",
                aggregate_ref=f"message:{message_id}",
            ),
        )
    )


def test_default_thread_identity_is_stable_symmetric_and_non_pii() -> None:
    world = World()
    world.register_system(CommunicationSystem(world.ctx))

    first = _send_message(
        world,
        actor="user:alice",
        recipient="support:bob",
        message_id="message-one",
    )
    reverse = _send_message(
        world,
        actor="support:bob",
        recipient="user:alice",
        message_id="message-two",
    )

    assert first.ok and reverse.ok
    assert first.result["thread_id"] == reverse.result["thread_id"]
    assert re.fullmatch(r"thread-[0-9a-f]{24}", first.result["thread_id"])
    assert "alice" not in first.result["thread_id"]
    assert "bob" not in first.result["thread_id"]


def test_explicit_thread_identity_must_be_canonical() -> None:
    world = World()
    world.register_system(CommunicationSystem(world.ctx))

    valid = _send_message(
        world,
        actor="user:alice",
        recipient="support:bob",
        message_id="message-valid",
        thread_id="thread-support",
    )
    assert valid.ok
    assert valid.result["thread_id"] == "thread-support"

    for index, invalid in enumerate(("alice|bob", " thread-support", 7)):
        rejected = _send_message(
            world,
            actor="user:alice",
            recipient="support:bob",
            message_id=f"message-invalid-{index}",
            thread_id=invalid,
        )
        assert not rejected.ok
        assert rejected.error_code == "invalid_thread_id"
