"""Regional inputs must change actual owner schedules and survive commit replay."""

from tests.kernel_replay import replay_domain_tail

from pathlib import Path
import json

import pytest

from lifeworld.assembly import register_canonical_systems
from lifeworld.core.causality import CausalGraph
from lifeworld.core.events import Event
from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin

ROOT = Path(__file__).resolve().parents[1]


def make_world(*, recovery=False):
    world = World(seed=13)
    register_canonical_systems(world)
    mechanisms = json.loads(
        (ROOT / "packages/world-data/xihe-minitown/1.3.0/dynamics.json").read_text()
    )["profiles"]["mechanisms"]
    world.get_system("world_data").install_models(mechanisms)
    spatial = world.get_system("spatial")
    for place in ("hailan_xihe_center", "hailan_xihe_west_home"):
        spatial.define_place(place, place, attributes={"district": "West district"})
        world.get_system("environment").define_area(
            place, mechanisms["environment"]["calm_condition"]
        )
    world.get_system("geography").install(
        json.loads(
            (
                ROOT / "packages/geography/xihe-minitown/1.3.0/geography.json"
            ).read_text()
        )
    )
    world.get_system("traffic").initialize()
    world.get_system("organizations").add(
        "shop", "Shop", "restaurant", place_id="hailan_xihe_center"
    )
    world.get_system("dispatch").add_courier(
        "courier",
        "Courier",
        "hailan_xihe_center",
        shift_start_hour=0,
        shift_end_hour=24,
    )
    world.get_system("inventory").define_item(
        "lunch", "product", 10, "hailan_xihe_center", "food", facility_ref="shop"
    )
    fixture = ROOT / "tests/causal_fixtures"
    declaration = json.loads((fixture / "typhoon_causal_graph.json").read_text())
    if recovery:
        declaration["nodes"][1]["payload"].update(
            wind_speed_mps=0.0,
            gust_speed_mps=0.0,
            rainfall_mm_per_hour=0.0,
            pressure_hpa=1013.0,
        )
    graph = CausalGraph.from_mapping(declaration, event_contracts=world.event_contracts)
    world.kernel.external_driver_plans.register(graph)
    host = world.get_system("simulation")
    host.profiles["regional_impact"] = {
        "layers": {"macro_enabled": True, "meso_enabled": True},
        "profiles": [
            json.loads((fixture / "xihe_regional_impact_profile.json").read_text())
        ],
        "area_bindings": {"area:xihe": {"districts": ["West district"]}},
    }
    host._configure_regional_impacts()
    return world, graph


def create_order(world, via_plugin):
    data = {
        "order_id": "order",
        "business_ref": "shop:sale:order",
        "merchant_ref": "shop",
        "customer_ref": "alice",
        "origin": "hailan_xihe_center",
        "destination": "hailan_xihe_west_home",
        "items": [{"inventory_ref": "lunch", "quantity": 1, "name": "Lunch"}],
        "mode": "local",
    }
    if via_plugin:
        return (
            world.get_system("plugins")
            .instances["shop"]
            .command("shop.place", data, actor_id="shop")
        )
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "fulfillment.dispatch", data, actor_ref="shop", source="app:food"
            ),
        )
    )
    assert result.ok, result
    return result.result


def install_shop(world):
    plugin = Plugin()

    @plugin.command("shop.place")
    def place(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(tx.command("fulfillment.dispatch", request.payload))

    install_plugin(
        world,
        plugin,
        package_id="shop",
        binding={
            "resources": {
                "fulfillment.dispatch": [
                    "organization:shop",
                    "place:hailan_xihe_center",
                    "place:hailan_xihe_west_home",
                    "inventory:lunch",
                ]
            }
        },
    )


@pytest.mark.parametrize("via_plugin", [False, True])
def test_regional_preparation_and_delivery_keep_reducer_schedules_after_replay(
    via_plugin,
):
    world, graph = make_world()
    if via_plugin:
        install_shop(world)
    node = graph.nodes[0]
    world.publish_external_event(
        Event(
            node.event_type,
            {**node.payload, **node.envelope.as_dict()},
            "system:external-driver",
            "world",
        )
    )
    before = world.snapshot()
    position = world.kernel.event_store.position
    create_order(world, via_plugin)
    fulfillment = world.get_system("fulfillment").get("order")
    assert fulfillment["prep_minutes"] > fulfillment["base_prep_minutes"]
    committed = world.kernel.event_store.tail(position)
    assert any(
        row["command"]["kind"] == "fulfillment.merchant.accept"
        for commit in committed
        for row in commit["schedules"]
    )
    restored, _ = make_world()
    if via_plugin:
        install_shop(restored)
    replay_domain_tail(restored, before, committed)
    assert restored.kernel.scheduler.snapshot() == world.kernel.scheduler.snapshot()
    assert (
        restored.get_system("fulfillment").regional_inputs
        == world.get_system("fulfillment").regional_inputs
    )
    restored.settle_until(120)
    pending = [
        row
        for row in restored.kernel.scheduler.pending()
        if row.command.kind == "fulfillment.preparation.complete"
    ]
    assert len(pending) == 1
    assert pending[0].due_sec > 120 + int(fulfillment["base_prep_minutes"] * 60)
    # Run all real merchant/courier stages. No simulated delay is shortened.
    restored.settle_until(7200)
    assert restored.get_system("fulfillment").get("order")["status"] == "delivered"
    assert (
        restored.get_system("fulfillment").get("order")["current_place_id"]
        == "hailan_xihe_west_home"
    )


def test_new_physical_observation_restores_resource_capacity_without_reapplying_hazard():
    world, graph = make_world(recovery=True)
    mobility = world.get_system("mobility")
    baseline = mobility.estimate_route("hailan_xihe_center", "hailan_xihe_west_home")[
        "duration_min"
    ]
    node = graph.nodes[0]
    world.publish_external_event(
        Event(
            node.event_type,
            {**node.payload, **node.envelope.as_dict()},
            "system:external-driver",
            "world",
        )
    )
    assert (
        mobility.estimate_route("hailan_xihe_center", "hailan_xihe_west_home")[
            "duration_min"
        ]
        > baseline
    )
    world.settle_until(720)
    followup = graph.nodes[1]
    world.publish_external_event(
        Event(
            followup.event_type,
            {**followup.payload, **followup.envelope.as_dict()},
            "system:external-driver",
            "world",
        )
    )
    assert (
        mobility.estimate_route("hailan_xihe_center", "hailan_xihe_west_home")[
            "duration_min"
        ]
        == baseline
    )
    assert (
        world.get_system("fulfillment").regional_value(
            "hailan_xihe_center", "logistics_throughput"
        )
        == 1.0
    )
    assert (
        world.get_system("workforce").regional_value(
            "hailan_xihe_center", "workforce_attendance_pressure"
        )
        == 0.0
    )
    create_order(world, False)
    order = world.get_system("fulfillment").get("order")
    assert order["prep_minutes"] == order["base_prep_minutes"]
    restored, _ = make_world(recovery=True)
    restored.restore(world.snapshot())
    assert (
        restored.get_system("fulfillment").regional_value(
            "hailan_xihe_center", "logistics_throughput"
        )
        == 1.0
    )
