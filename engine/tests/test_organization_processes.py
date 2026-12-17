from __future__ import annotations

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope
from lifeworld.organization_processes import validate_organization_processes


def _declaration() -> dict:
    return {
        "schema_id": "lifeworld.organization-process",
        "engine_version": "lifeworld-v2.7",
        "organization_ref": "organization:test-grocery",
        "permissions": [
            {
                "capability": "inventory.restock",
                "resource_patterns": ["inventory:test:*"],
            }
        ],
        "processes": [
            {
                "process_id": "apple-restock",
                "instance_key": "apple-restock",
                "event_scope": {"entity_id": "inventory:test:apple"},
                "event_subscriptions": {
                    "InventoryAvailabilityPublished": {"scope": "public"}
                },
                "initial_state": "monitoring",
                "states": ["monitoring", "restock_promised", "restocked"],
                "rules": [
                    {
                        "rule_id": "promise-next-day",
                        "from_state": "monitoring",
                        "trigger": {
                            "kind": "event",
                            "event_type": "InventoryAvailabilityPublished",
                            "payload_equals": {
                                "entity_id": "inventory:test:apple",
                                "available": False,
                            },
                        },
                        "to_state": "restock_promised",
                        "effects": [],
                        "timers": [
                            {
                                "timer_id": "restock-due",
                                "after_seconds": 86400,
                            }
                        ],
                    },
                    {
                        "rule_id": "restock",
                        "from_state": "restock_promised",
                        "trigger": {
                            "kind": "timer",
                            "timer_id": "restock-due",
                        },
                        "to_state": "restocked",
                        "effects": [
                            {
                                "capability": "inventory.restock",
                                "resource_ref": "inventory:test:apple",
                                "payload": {
                                    "entity_id": "inventory:test:apple",
                                    "quantity": 6,
                                    "process_id": {"$ref": "process_id"},
                                },
                            }
                        ],
                        "timers": [],
                    },
                ],
            }
        ],
    }


def test_organization_process_uses_world_time_kernel_and_snapshot():
    world = register_canonical_systems(World())
    inventory = world.get_system("inventory")
    inventory.define_item(
        "inventory:test:apple",
        "product",
        10,
        available=1,
        public_listing=True,
        area="xihe",
        category="水果",
    )
    host = world.get_system("organization_processes")
    host.configure([_declaration()])

    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "inventory.background.consume",
                {"entity_id": "inventory:test:apple", "quantity": 1},
                aggregate_ref="inventory:inventory:test:apple",
            ),
        )
    )
    assert result.ok
    world.sync()
    assert host.state("organization:test-grocery", "apple-restock") == (
        "restock_promised"
    )
    assert inventory.get_available("inventory:test:apple") == 0
    assert world.next_event_sec() == 86400

    world.settle_until(86400)
    assert world.clock.seconds() == 86400
    assert host.state("organization:test-grocery", "apple-restock") == "restocked"
    assert inventory.get_available("inventory:test:apple") == 6
    assert world.snapshot()["systems"]["organization_processes"]["states"]


def test_process_capabilities_and_resource_scopes_are_closed():
    undeclared = _declaration()
    undeclared["processes"][0]["rules"][1]["effects"][0]["capability"] = (
        "payment.refund"
    )
    with pytest.raises(AppPackageError, match="undeclared capability"):
        validate_organization_processes(undeclared, reference="test")

    world = register_canonical_systems(World())
    escaped = _declaration()
    escaped["processes"][0]["rules"][1]["effects"][0]["resource_ref"] = (
        "inventory:other:apple"
    )
    host = world.get_system("organization_processes")
    with pytest.raises(AppPackageError, match="outside its declared scope"):
        host.configure([escaped])
