"""SDK routing and payload authorization must name the same actual resource."""

import pytest
from lifeworld.authoring.contracts import public_resource_ref
from lifeworld.authoring.access import operation_resource_refs, allows_resources
from lifeworld.apps.kernel_protocol import KernelCapabilityGrant


@pytest.mark.parametrize("operation,payload,reference", [
    ("inventory.item.read", {"item_id": "inventory:workshop:washers"}, "inventory:workshop:washers"),
    ("inventory.item.read", {"item_id": "washers"}, "inventory:washers"),
    ("organization.read", {"organization_id": "organization:workshop"}, "organization:workshop"),
    ("asset.condition.update", {"asset_id": "asset:customer:lamp"}, "asset:customer:lamp"),
    ("communication.thread.read", {"thread_id": "thread:customer:repair"}, "thread:customer:repair"),
])
def test_exact_grant_covers_both_inferred_routing_and_payload(operation, payload, reference):
    routing = public_resource_ref(operation, payload, "customer")
    requested = operation_resource_refs(operation, payload, routing)
    assert requested == (reference,)
    assert allows_resources(KernelCapabilityGrant(operation, (reference,)), operation, requested)
    assert not allows_resources(KernelCapabilityGrant(operation, (reference + "-another",)), operation, requested)
