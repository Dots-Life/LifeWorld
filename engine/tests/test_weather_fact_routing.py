from tests.test_mechanism_model_contracts import world
from lifeworld.core.events import Event, WorldEvents


def setup():
    value = world()
    for place in ("a", "b"):
        value.get_system("spatial").define_place(place, place, "test-city")
        value.get_system("environment").define_area(place, "clear")
        value.get_system("market").define_market(
            place, "taxi", base_price=10, demand=100, supply=100
        )
    return value


def weather(value, condition):
    value.publish_external_event(
        Event(
            WorldEvents.WEATHER_CHANGED,
            {"area": "a", "condition": condition},
            source="system:environment",
            category="world",
        )
    )


def test_one_weather_fact_path_updates_market_and_risk_without_fake_social_posts():
    value = setup()
    market, risk = value.get_system("market"), value.get_system("risk")
    before = market.get_price("a", "taxi")
    weather(value, "storm")
    higher = market.get_price("a", "taxi")
    assert higher > before
    assert len(risk.active("supply_chain", "a")) == 1
    weather(value, "storm")
    assert market.get_price("a", "taxi") == higher
    assert len(risk.active("supply_chain", "a")) == 1
    value.publish_external_event(
        Event(
            WorldEvents.AIR_QUALITY_CHANGED,
            {"area": "a", "aqi": 80},
            source="system:environment",
            category="world",
        )
    )
    assert market.get_price("a", "taxi") == higher
    assert len(risk.active("supply_chain", "a")) == 1
    weather(value, "clear")
    assert market.get_price("a", "taxi") == before
    assert not risk.active("supply_chain", "a")
    assert value.get_system("reputation").posts == {}


def test_regional_observation_projects_to_all_declared_member_places():
    value = setup()
    value.get_system("simulation").regional_area_bindings = {
        "area:test-region": {"place_ids": ["a", "b"]}
    }
    value.get_system("environment")._on_hazard_observation(
        Event(
            WorldEvents.HAZARD_OBSERVATION_RECORDED,
            {
                "area": "area:test-region",
                "rainfall_mm_per_hour": 20,
                "wind_speed_mps": 16,
                "hazard_kind": "coastal_storm",
                "observed_at": value.clock.iso(),
                "source_ref": "source:observatory",
            },
            source="system:external-driver",
            category="world",
        )
    )
    for place in ("a", "b"):
        assert value.get_system("environment").weather(place) == "storm"
        assert value.get_system("market").get_price(place, "taxi") > 10
        assert len(value.get_system("risk").active("supply_chain", place)) == 1
    assert "test-region" not in value.get_system("environment").conditions
