from tests.kernel_replay import replay_domain_tail
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.assembly import register_canonical_systems
from lifeworld.authoring.contracts import capability
from lifeworld.core.causality import CausalContractError, ExternalDriverPlanRegistry
from lifeworld.core.event_contracts import build_builtin_event_registry
from lifeworld.core.world import World
from lifeworld.simulation.causal_schedule import (
    build_external_driver_compiler_registry,
    compile_external_driver_plans,
)
from lifeworld.simulation.scenario_premise import ScenarioPremiseError
from lifeworld.world_data.dynamics import merge_world_dynamics

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "tests/causal_fixtures/city-observations"
EPOCH = datetime.fromisoformat("2026-09-01T08:00:00+08:00")


def load(name):
    return json.loads((EXAMPLE / name).read_text())


class NoBusinessRefs:
    def require_capability_ref(self, value):
        raise AssertionError(value)

    def require_business_record_ref(self, value):
        raise AssertionError(value)

    def require_organization_ref(self, value):
        raise AssertionError(value)


def compile_plan(profiles=None, premise=None, *, world=None, seed=17):
    return compile_external_driver_plans(
        load("premise.json") if premise is None else premise,
        seed=seed,
        world_epoch=EPOCH,
        current_sec=0,
        reference_resolver=NoBusinessRefs(),
        compilers=build_external_driver_compiler_registry(
            load("profiles.json") if profiles is None else profiles
        ),
        plan_registry=world.get_system("simulation").external_driver_plans
        if world
        else ExternalDriverPlanRegistry(),
        event_contracts=world.event_contracts
        if world
        else build_builtin_event_registry(),
    )


def make_world():
    world = register_canonical_systems(World(seed=17, epoch=EPOCH))
    world.get_system("spatial").define_place("district", "城区")
    world.get_system("spatial").define_place("intersection", "城区路口")
    world.get_system("simulation").configure(
        {
            "schema_id": "lifeworld.world-dynamics",
            "profiles": {},
            "macro_drivers": [],
            "background_processes": [],
        }
    )
    return world


def public_notices(world, **payload):
    contract = capability("information.public.search")
    contract.validate_input(payload)
    result = world.kernel.registry.query(
        contract.capability, payload, "resident", "", {}
    )
    contract.validate_output(result)
    return result["observations"]


def test_profile_compilation_is_deterministic_and_time_order_is_not_causation():
    first = compile_plan()
    assert first.digest() == compile_plan().digest()
    assert sorted(spec.start_sec for spec in first.process_specs()) == [
        60,
        90,
        120,
        150,
    ]
    for schedule in first.schedules:
        assert not schedule.schedule_bound_violations()
        for item in schedule.events:
            envelope = item.node.envelope
            assert envelope.parent_causal_node_refs == (envelope.causal_node_ref,)
            assert envelope.root_causal_node_refs == (envelope.causal_node_ref,)
            payload = item.node.payload
            timestamp = payload.get("reported_at", payload.get("published_at"))
            assert (
                int((datetime.fromisoformat(timestamp) - EPOCH).total_seconds())
                == item.at_sec
            )


def test_non_weather_inputs_have_real_effects_without_invented_policy_or_private_leakage():
    world = make_world()
    simulation = world.get_system("simulation")
    simulation.install_external_driver_plan(compile_plan(world=world))
    information = world.get_system("information")
    information.add_source("private-source", "内部材料", "private")
    information.add_observation(
        "private-record", "private-source", "不得公开的账户材料", {"secret": "private"}
    )
    mobility = world.get_system("mobility")
    mobility.effects["district"] = {"infrastructure:unrelated": 0.2}
    policies_before = deepcopy(world.get_system("policy").snapshot())
    markets_before = deepcopy(world.get_system("market").snapshot())
    assert public_notices(world) == []

    world.settle_until(60)
    assert len(public_notices(world)) == 1
    assert any(key.startswith("accident:") for key in mobility.effects["district"])
    world.settle_until(90)
    assert len(public_notices(world)) == 2
    assert any(
        key.startswith("accident:") for key in mobility.effects["district"]
    )  # progress=1 is not reopening
    world.settle_until(120)
    assert mobility.effects["district"] == {"infrastructure:unrelated": 0.2}
    world.settle_until(150)
    notices = public_notices(world, area="district")
    assert len(notices) == 4
    assert any("周六延时服务" in row["topic"] for row in notices)
    serialized = json.dumps(notices, ensure_ascii=False)
    for hidden in (
        "private-record",
        "causal_node_ref",
        "scenario-premise:",
        "scenario-profile:",
    ):
        assert hidden not in serialized
    assert world.get_system("policy").snapshot() == policies_before
    assert world.get_system("market").snapshot() == markets_before
    assert public_notices(world, area="elsewhere") == []
    assert len(public_notices(world, limit=1)) == 1


def test_snapshot_resume_and_commit_tail_preserve_publication_and_matching_recovery():
    world = make_world()
    world.get_system("simulation").install_external_driver_plan(
        compile_plan(world=world)
    )
    world.settle_until(60)
    checkpoint = deepcopy(world.snapshot())
    offset = world.kernel.event_store.position
    restored = make_world()
    restored.restore(checkpoint)
    world.settle_until(150)
    restored.settle_until(150)
    replayed = make_world()
    replay_domain_tail(replayed, checkpoint, world.kernel.event_store.tail(offset))
    for name in ("information", "mobility", "policy", "market", "simulation"):
        assert world.get_system(name).snapshot() == restored.get_system(name).snapshot()
        assert world.get_system(name).snapshot() == replayed.get_system(name).snapshot()
    assert world.kernel.scheduler.snapshot() == replayed.kernel.scheduler.snapshot()


@pytest.mark.parametrize(
    "mutation,match",
    [
        (
            lambda row: row["stages"][0].update(event_type="WeatherChanged"),
            "external-driver-only",
        ),
        (
            lambda row: row["stages"][0]["payload"].update(source_ref="source:forged"),
            "provenance",
        ),
        (lambda row: row["stages"][0]["bindings"].update(area="unknown"), "binding"),
        (lambda row: row["stages"][0]["bindings"].pop("reported_at"), "timestamps"),
        (
            lambda row: row["stages"][1]["delay_after_previous_sec"].update(minimum=0),
            "positive",
        ),
        (lambda row: row["stages"][1].update(stage_id="report"), "unique"),
        (
            lambda row: row["stages"][0]["payload"].update(lane_blockage_ratio=2.0),
            "lane_blockage_ratio",
        ),
        (lambda row: row["stages"][0]["payload"].update(discount=0.3), "discount"),
    ],
)
def test_invalid_or_derived_inputs_fail_during_compilation(mutation, match):
    profiles = load("profiles.json")
    mutation(profiles["external_driver_profiles"][0])
    with pytest.raises(
        (ScenarioPremiseError, CausalContractError, ValueError), match=match
    ):
        compile_plan(profiles)


def test_profiles_from_independent_packages_compose_and_conflicts_fail_closed():
    profiles = load("profiles.json")["external_driver_profiles"]
    weather = json.loads(
        (ROOT / "tests/causal_fixtures/storm_external_driver_profile.json").read_text()
    )
    layers = [
        (
            f"organization:author{i}@1.5.0",
            "organization_package",
            {
                "schema_id": "lifeworld.world-dynamics",
                "profiles": {"external_driver_profiles": [row]},
            },
        )
        for i, row in enumerate([weather, *profiles])
    ]
    merged, _ = merge_world_dynamics(layers)
    assert len(merged["profiles"]["external_driver_profiles"]) == 3
    assert merge_world_dynamics(list(reversed(layers)))[0] == merged
    build_external_driver_compiler_registry(merged["profiles"])
    with pytest.raises(AppPackageError, match="duplicate external driver profile_ref"):
        merge_world_dynamics(layers + [layers[0]])


def test_public_notices_use_app_projection_and_do_not_grant_internal_information():
    from lifeworld.apps.kernel_protocol import (
        AppPermissionProfile,
        CapabilityDenied,
        KernelCapabilityGrant,
        KernelPort,
    )

    world = make_world()
    world.get_system("simulation").install_external_driver_plan(
        compile_plan(world=world)
    )
    port = KernelPort(
        world.kernel,
        AppPermissionProfile(
            "city-notices", kernel=(KernelCapabilityGrant("information.public.search"),)
        ),
        "resident",
    )
    before = port.query("information.public.search", {})
    assert before.ok and before.result == {"observations": []}
    world.settle_until(150)
    result = port.query("information.public.search", {"topic": "政务"})
    assert result.ok
    assert len(result.result["observations"]) == 1
    with pytest.raises(CapabilityDenied):
        port.query("information.search", {})
