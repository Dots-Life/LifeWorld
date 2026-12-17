"""Data-driven mechanisms: no implicit world, query-created facts or double owners."""

from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path

import pytest

from lifeworld.assembly import register_canonical_systems
from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    KernelCapabilityGrant,
    KernelPort,
)
from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope
from lifeworld.simulation import ProcessDefinitionError
from lifeworld.simulation.processes import ProcessContext, ProcessSpec, traffic_flow

ROOT = Path(__file__).resolve().parents[1]


def world():
    value = register_canonical_systems(
        World(seed=31, epoch=datetime.fromisoformat("2026-09-04T00:00:00+08:00"))
    )
    profiles = json.loads(
        (ROOT / "packages/world-data/xihe-minitown/1.3.0/dynamics.json").read_text()
    )["profiles"]["mechanisms"]
    value.get_system("world_data").install_models(profiles)
    return value


def test_missing_weather_is_unavailable_without_query_creating_reality():
    value = world()
    value.get_system("spatial").define_place("new-place", "New Place")
    environment = value.get_system("environment")
    before = deepcopy(environment.snapshot())
    port = KernelPort(
        value.kernel,
        AppPermissionProfile(
            "weather", (KernelCapabilityGrant("weather.observation.read"),)
        ),
        "resident",
    )
    result = port.query("weather.observation.read", {"area": "new-place"})
    assert not result.ok and result.error_code == "weather_observation_unavailable"
    assert environment.snapshot() == before
    assert not value.kernel.event_store.events()


def test_policy_record_read_is_pure_for_a_new_resident():
    value = world()
    owner = value.get_system("policy")
    before = deepcopy(owner.snapshot())
    assert (
        value.kernel.query_truth("policy.records.read", {}, "resident")["records"][
            "applications"
        ]
        == []
    )
    assert owner.snapshot() == before


def test_duplicate_materials_are_aggregated_before_admission_and_identity_is_unique():
    value = world()
    inventory = value.get_system("inventory")
    inventory.define_item("material", "raw", 5)

    def create(quantities):
        return value.kernel.execute_batch(
            (
                CommandEnvelope(
                    "supply.work_order.create",
                    {
                        "work_order_id": "work",
                        "materials": [
                            {"inventory_ref": "material", "quantity": q}
                            for q in quantities
                        ],
                    },
                    actor_ref="resident",
                    source="system:test",
                ),
            )
        )

    before = value.snapshot()
    failed = create([4, 4])
    assert not failed.ok and failed.error_code == "material_unavailable"
    assert value.snapshot() == before
    assert create([1, 2]).ok
    assert inventory.items["material"]["reserved"]["work"] == 3
    assert not create([1]).ok
    assert inventory.get_available("material") == 2


def test_process_typo_and_duplicate_write_target_fail_during_configuration():
    value = world()
    value.get_system("reservations").add_resource("room", "office", "Room", capacity=10)
    host = value.get_system("simulation")
    with pytest.raises(ProcessDefinitionError, match="unknown.*parameters"):
        host.configure(
            {
                "schema_id": "lifeworld.world-dynamics",
                "background_processes": [
                    {
                        "process_id": "wrong",
                        "kind": "appointment_pressure",
                        "resource_id": "room",
                        "base_ocupancy": 0.9,
                    }
                ],
            }
        )
    assert not host.specs
    with pytest.raises(ProcessDefinitionError, match="exclusive target"):
        host.configure(
            {
                "schema_id": "lifeworld.world-dynamics",
                "background_processes": [
                    {
                        "process_id": name,
                        "kind": "appointment_pressure",
                        "resource_id": "room",
                        "base_occupancy": occupancy,
                    }
                    for name, occupancy in [("a", 0.2), ("z", 0.8)]
                ],
            }
        )
    assert not host.specs


def test_noise_parameter_changes_the_process_and_zero_means_no_noise():
    samples = []
    for noise in [0, 0.2]:
        spec = ProcessSpec.from_dict(
            {
                "process_id": "flow",
                "kind": "traffic_flow",
                "noise_std": noise,
                "base_flow": 100,
                "edge_ids": ["road"],
            }
        )
        samples.append(
            traffic_flow(
                ProcessContext(
                    spec, 3600, 0, 1, 4, 31, {}, {}, {"edges": {"road": {"load": 0}}}
                )
            ).sample
        )
    assert samples[0]["flow"] == 100
    assert samples[1]["flow"] != samples[0]["flow"]


def test_closed_service_has_no_background_processing_capacity():
    value = world()
    owner = value.get_system("institutions")
    owner.add(
        "office",
        "Office",
        "office",
        opening_hours={},
        services={
            "review": {"capacity": 1, "duration_sec": 60, "background_queue": 100}
        },
    )
    host = value.get_system("simulation")
    host.configure(
        {
            "schema_id": "lifeworld.world-dynamics",
            "background_processes": [
                {
                    "process_id": "office-load",
                    "kind": "institution_workload",
                    "institution_id": "office",
                    "service_id": "review",
                    "arrival_rate_per_hour": 0,
                    "intensity_noise_std": 0,
                    "interval_sec": 3600,
                }
            ],
        }
    )
    value.clock.skip_to(3600)
    host.run_due(3600)
    assert owner.institutions["office"]["services"]["review"]["background_queue"] == 100
    assert host.runtime["office-load"]["state"]["last_completions"] == 0


def test_overlapping_opening_windows_do_not_multiply_capacity():
    value = world()
    owner = value.get_system("institutions")
    owner.add(
        "office",
        "Office",
        "office",
        opening_hours={"default": [[9, 11], [10, 12]]},
        services={"review": {"capacity": 1, "duration_sec": 60}},
    )
    window = owner.background_service_window("office", "review", 9 * 3600, 12 * 3600)
    assert window == {"open_seconds": 3 * 3600, "capacity_seconds": 3 * 3600}


def test_unmodeled_distance_price_and_medication_do_not_invent_positive_answers():
    from lifeworld.kernel import CommandRejected

    value = world()
    places = value.get_system("spatial")
    places.define_place("a", "A")
    places.define_place("b", "B")
    with pytest.raises(CommandRejected, match="declared coordinates"):
        places.distance("a", "b")
    with pytest.raises(CommandRejected, match="no price model"):
        value.get_system("market").get_price("a", "unmodeled")
    result = value.kernel.query_truth(
        "health.medication.check", {"medication": "unmodeled"}, "resident"
    )
    assert result["safe"] is None and result["reasons"] == ["safety_not_assessed"]


def test_policy_jurisdiction_is_explicit_and_future_revisions_preserve_current_rules():
    from lifeworld.kernel import CommandRejected

    value = world()
    policy = value.get_system("policy")
    policy.add(
        "a", "A policy", "permit", jurisdiction="a", rules={"threshold": 10}, version=1
    )
    policy.add(
        "b", "B policy", "permit", jurisdiction="b", rules={"threshold": 20}, version=2
    )
    with pytest.raises(CommandRejected, match="multiple jurisdictions"):
        policy.get_policy("permit")
    assert policy.get_policy("permit", jurisdiction="a") == {"threshold": 10}
    policy.add(
        "a",
        "Future A policy",
        "permit",
        jurisdiction="a",
        rules={"threshold": 30},
        version=2,
        effective_from="2027-01-01T00:00:00+08:00",
    )
    assert policy.get_policy("permit", jurisdiction="a") == {"threshold": 10}
    assert set(policy.revisions["a"]) == {"1", "2"}


def test_organization_cannot_patch_another_owners_record_with_a_known_digest():
    from lifeworld.apps.package_schema import AppPackageError
    from lifeworld.world_data.materializer import _apply_layer
    from lifeworld.world_data.schema import normalize_operation, content_digest

    value = world()
    provenance = {"source_id": "test:data", "data_mode": "synthetic", "confidence": 1.0}

    def operation(body):
        return normalize_operation(body, default_provenance=provenance)

    add = operation(
        {
            "operation": "add",
            "collection": "organizations",
            "data": {
                "organization_id": "organization:owner",
                "name": "Owner",
                "kind": "service",
            },
        }
    )
    _apply_layer(
        value,
        layer_id="organization:owner@1.0",
        layer_kind="organization_package",
        operations=[add],
    )
    before = value.get_system("organizations").get("organization:owner")
    patch = operation(
        {
            "operation": "patch",
            "collection": "organizations",
            "data": {"organization_id": "organization:owner", "name": "Impersonated"},
            "expected_digest": content_digest(before),
        }
    )
    with pytest.raises(AppPackageError, match="another package"):
        _apply_layer(
            value,
            layer_id="organization:other@1.0",
            layer_kind="organization_package",
            operations=[patch],
        )
    assert value.get_system("organizations").get("organization:owner") == before


def test_snapshot_rejects_old_format_or_different_assembly_before_mutation():
    value = world()
    before = value.snapshot()
    old = deepcopy(before)
    old["engine_version"] = "lifeworld-v1.5"
    with pytest.raises(ValueError, match="current World format"):
        value.restore(old)
    missing = deepcopy(before)
    missing["systems"].pop("market")
    with pytest.raises(ValueError, match="identical System and App assembly"):
        value.restore(missing)
    assert value.snapshot() == before


@pytest.mark.parametrize(
    "change", ["missing_effect", "misspelled_effect", "zero_scale", "zero_speed"]
)
def test_model_inputs_reject_unusable_coefficients_before_world_runs(change):
    from lifeworld.world_data.models import validate_models

    models = deepcopy(world().get_system("world_data").models)
    if change == "missing_effect":
        del models["mobility"]["effects"]["construction"]
    elif change == "misspelled_effect":
        models["mobility"]["effects"]["constuction"] = 0.2
    elif change == "zero_scale":
        models["mobility"]["effects"]["public_attendee_scale"] = 0
    else:
        models["geography"]["mode_speeds_kph"]["walk"] = 0
    with pytest.raises(ValueError):
        validate_models(models)
