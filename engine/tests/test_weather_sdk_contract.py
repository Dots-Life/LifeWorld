"""Weather SDK output must remain valid after real, committed hazard inputs."""

import pytest

from lifeworld.authoring.contracts import capability
from lifeworld.authoring.schema import AuthoringError
from lifeworld.core.events import Event
from lifeworld.plugins.runtime import install_plugin
from tests.test_regional_business_settlement import make_world
from worldengine_sdk import Plugin


def weather_world():
    world, graph = make_world(recovery=True)
    world.get_system("spatial").define_place("xihe", "溪河")
    world.get_system("environment").define_area("xihe", "clear")
    plugin = Plugin()

    @plugin.query("weather_probe.read")
    def read(ctx, request):
        return ctx.query("weather.observation.read", {"area": "xihe"})

    runtime = install_plugin(
        world,
        plugin,
        package_id="weather-probe",
        binding={"resources": {"weather.observation.read": ["xihe"]}},
    )
    return world, graph, runtime


def commit_node(world, node):
    world.publish_external_event(
        Event(
            node.event_type,
            {**node.payload, **node.envelope.as_dict()},
            "system:external-driver",
            "world",
        )
    )
    world.sync()


def test_public_sdk_reads_ordinary_hazard_recovery_and_restored_observations():
    world, graph, runtime = weather_world()
    ordinary = runtime.query("weather_probe.read", {})
    assert ordinary["weather"] == "clear"
    assert "hazard_kind" not in ordinary
    commit_node(world, graph.nodes[0])
    peak = runtime.query("weather_probe.read", {})
    assert peak["weather"] == "typhoon"
    assert peak["hazard_kind"] == "typhoon"
    assert peak["rainfall_mm_per_hour"] == 38.0
    assert peak["wind_speed_mps"] == 31.0
    assert peak["observed_at"] == graph.nodes[0].payload["observed_at"]
    assert "causal_graph_ref" not in peak
    restored, _, reader = weather_world()
    restored.restore(world.snapshot())
    assert reader.query("weather_probe.read", {}) == peak
    world.settle_until(720)
    commit_node(world, graph.nodes[1])
    recovered = runtime.query("weather_probe.read", {})
    assert recovered["weather"] == "cloudy"
    assert recovered["rainfall_mm_per_hour"] == 0
    assert recovered["wind_speed_mps"] == 0
    assert recovered["observed_at"] == graph.nodes[1].payload["observed_at"]
    assert world.kernel.status == "RUNNING"
    assert restored.kernel.status == "RUNNING"


def test_hazard_contract_still_rejects_unknown_fields_and_wrong_units_value_type():
    world, graph, runtime = weather_world()
    commit_node(world, graph.nodes[0])
    observation = runtime.query("weather_probe.read", {})
    contract = capability("weather.observation.read")
    with pytest.raises(AuthoringError, match="unknown_fields"):
        contract.validate_output({**observation, "unpublished_forecast": []})
    with pytest.raises(AuthoringError, match="type"):
        contract.validate_output({**observation, "wind_speed_mps": "31 km/h"})
