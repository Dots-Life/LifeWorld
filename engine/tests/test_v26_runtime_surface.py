"""Current assembly rejects retired public business owners and old wire formats."""

from copy import deepcopy

import pytest

from lifeworld.assembly import register_canonical_systems
from lifeworld.apps.package_schema import AppPackageError
from lifeworld.authoring.contracts import capabilities, capability
from lifeworld.authoring.schema import AuthoringError
from lifeworld.core.events import ENGINE_VERSION
from lifeworld.core.world import World
from lifeworld.simulation import known_process_kinds
from lifeworld.verifier.truth_catalog import current_verifier_truth_catalog
from lifeworld.verifier.truth_projection import validate_business_bindings
from lifeworld.world_data.schema import normalize_operation


RETIRED = {
    "calendar",
    "cases",
    "contracts",
    "documents",
    "health",
    "orders",
    "payments",
    "reservations",
}


def test_current_assembly_has_no_retired_business_authority():
    world = register_canonical_systems(World())
    assert ENGINE_VERSION == "lifeworld-v2.7"
    assert not RETIRED & set(world.snapshot()["systems"])
    producers = {
        **world.kernel.registry.command_producers(),
        **world.kernel.registry.query_producers(),
    }
    assert not RETIRED & set(producers.values())
    assert "traffic_assignment" in known_process_kinds()
    assert "appointment_pressure" not in known_process_kinds()
    assert all(
        producers[name] == contract.owner for name, contract in capabilities().items()
    )
    validate_business_bindings(current_verifier_truth_catalog(), world.business_truth)


@pytest.mark.parametrize(
    "operation",
    [
        "payment.transfer",
        "payment.account.read",
        "reservation.create",
        "calendar.event.create",
        "document.register",
        "order.create",
    ],
)
def test_retired_operations_cannot_be_authorized(operation):
    with pytest.raises(AuthoringError, match="no published contract"):
        capability(operation)


@pytest.mark.parametrize(
    "collection",
    [
        "payment_accounts",
        "payment_funding_accounts",
        "reservation_resources",
        "documents",
        "cases",
        "case_workflows",
        "contracts",
    ],
)
def test_retired_initial_state_is_rejected(collection):
    with pytest.raises(AppPackageError, match="unknown world data collection"):
        normalize_operation({"operation": "add", "collection": collection, "data": {}})


@pytest.mark.parametrize(
    "version", ["lifeworld-v1.7", "lifeworld-v2.4", "lifeworld-v2.5"]
)
def test_snapshot_rejects_obsolete_format_without_mutating_the_world(version):
    world = World(seed=81)
    original = world.snapshot()
    old = deepcopy(original)
    old["engine_version"] = version
    with pytest.raises(ValueError, match="current World format"):
        world.restore(old)
    assert world.snapshot() == original
