"""Public ingress must authorize the actual resources before any owner runs."""

from copy import deepcopy

import pytest

from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    CapabilityDenied,
    KernelCapabilityGrant,
    KernelPort,
)
from lifeworld.core.world import World
from lifeworld.domain.inventory import InventorySystem


def inventory_world(grants):
    world = World(seed=31)
    owner = world.register_system(InventorySystem(world.ctx))
    owner.define_item("allowed", "goods", 10)
    owner.define_item("other", "goods", 10)
    return (
        world,
        owner,
        KernelPort(
            world.kernel, AppPermissionProfile("store", tuple(grants)), "resident"
        ),
    )


def test_query_cannot_hide_the_actual_resource_behind_an_allowed_label():
    world, owner, port = inventory_world(
        [KernelCapabilityGrant("inventory.item.read", ("allowed",))]
    )
    before = deepcopy(owner.snapshot())
    with pytest.raises(CapabilityDenied):
        port.query("inventory.item.read", {"item_id": "other"}, resource_ref="allowed")
    assert owner.snapshot() == before
    assert not world.kernel.event_store.events()
    assert port.query("inventory.item.read", {"item_id": "allowed"}).ok


def test_nested_resources_must_fit_one_grant_and_not_a_union_of_grants():
    grants = [
        KernelCapabilityGrant("supply.work_order.create", (ref,))
        for ref in ("allowed", "other")
    ]
    world, owner, port = inventory_world(grants)
    with pytest.raises(CapabilityDenied):
        port.intent(
            "supply.work_order.create",
            {
                "materials": [
                    {"inventory_ref": "allowed", "quantity": 1},
                    {"inventory_ref": "other", "quantity": 1},
                ]
            },
        )
    assert owner.get_available("allowed") == owner.get_available("other") == 10
    assert not world.kernel.event_store.events()


def test_unpublished_internal_operation_is_not_accessible_even_with_a_wildcard_grant():
    world, _, port = inventory_world([KernelCapabilityGrant("*")])
    result = port.intent("kernel.publish_event", {})
    assert not result.ok and result.error_code == "unpublished_capability"
    assert world.kernel.status == "RUNNING"
    assert not world.kernel.event_store.events()


def test_query_cannot_invoke_a_write_and_invalid_command_input_does_not_fault_world():
    world, owner, port = inventory_world([KernelCapabilityGrant("*")])
    query = port.query("inventory.restock", {"entity_id": "allowed", "quantity": 1})
    assert not query.ok and query.error_code == "unpublished_capability"
    bad = port.intent("inventory.restock", {"entity_id": "allowed", "quantity": "one"})
    assert not bad.ok
    assert owner.get_available("allowed") == 10
    assert world.kernel.status == "RUNNING"


def test_capacity_resource_envelopes_preserve_identity_and_reject_other_keys():
    from lifeworld.authoring.access import select_grant
    from lifeworld.apps.kernel_protocol import (
        AppPermissionProfile,
        KernelCapabilityGrant,
        CapabilityDenied,
    )
    import pytest

    grant = KernelCapabilityGrant("capacity.read", ("resource:capacity:office",))
    profile = AppPermissionProfile("office-app", (grant,))
    assert (
        select_grant(
            profile,
            "capacity.read",
            {"resource_id": "capacity:office"},
            "resource:capacity:office",
        )
        is grant
    )
    with pytest.raises(CapabilityDenied):
        select_grant(
            profile,
            "capacity.read",
            {"resource_id": "capacity:other"},
            "resource:capacity:office",
        )
