import hashlib
import json
from pathlib import Path

from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.geography.schema import validate_geography_bundle
from lifeworld.task_package.content_packages import resolve_content_package
from lifeworld.world_data.materializer import (
    install_world_data_models,
    materialize_world_data_plan,
)
from lifeworld.world_data.plan import resolve_world_data_plan
from scripts.world_data.osm_import.compiler import compile_osm

ROOT = Path(__file__).resolve().parents[1]


def _snapshot():
    return {
        "elements": [
            {"type": "node", "id": 1, "lat": 31.2, "lon": 121.44},
            {"type": "node", "id": 2, "lat": 31.201, "lon": 121.441},
            {"type": "node", "id": 3, "lat": 31.202, "lon": 121.442},
            {
                "type": "node",
                "id": 10,
                "lat": 31.2002,
                "lon": 121.4402,
                "tags": {
                    "name": "测试咖啡馆",
                    "amenity": "cafe",
                    "addr:street": "测试路",
                    "addr:housenumber": "1号",
                },
            },
            {
                "type": "node",
                "id": 11,
                "lat": 31.2018,
                "lon": 121.4418,
                "tags": {"name": "测试公寓", "building": "apartments"},
            },
            {
                "type": "way",
                "id": 100,
                "nodes": [1, 2, 3],
                "geometry": [
                    {"lat": 31.2, "lon": 121.44},
                    {"lat": 31.201, "lon": 121.441},
                    {"lat": 31.202, "lon": 121.442},
                ],
                "tags": {
                    "highway": "residential",
                    "name": "测试路",
                    "maxspeed": "30",
                },
            },
            {
                "type": "way",
                "id": 101,
                "nodes": [1, 2],
                "geometry": [
                    {"lat": 31.2, "lon": 121.44},
                    {"lat": 31.201, "lon": 121.441},
                ],
                "tags": {
                    "highway": "footway",
                    "name": "测试步道",
                },
            },
            {
                "type": "way",
                "id": 102,
                "nodes": [2, 3],
                "geometry": [
                    {"lat": 31.201, "lon": 121.441},
                    {"lat": 31.202, "lon": 121.442},
                ],
                "tags": {
                    "highway": "residential",
                    "name": "单行测试路",
                    "oneway": "yes",
                },
            },
            {
                "type": "way",
                "id": 200,
                "geometry": [
                    {"lat": 31.2001, "lon": 121.4401},
                    {"lat": 31.2002, "lon": 121.4402},
                    {"lat": 31.2003, "lon": 121.4401},
                    {"lat": 31.2001, "lon": 121.4401},
                ],
                "tags": {"building": "commercial", "name": "测试中心"},
            },
        ]
    }


def _release():
    return {
        "bundle_id": "geography:test-osm",
        "city_id": "shanghai",
        "city_name": "上海市",
        "district": "徐汇区",
        "center": {"lat": 31.201, "lon": 121.441},
        "bounds": {"south": 31.19, "west": 121.43, "north": 31.21, "east": 121.45},
        "seed": 7,
        "snapshot_at": "2026-10-18",
        "max_places": 20,
        "overpass_query": {"bbox": [31.19, 121.43, 31.21, 121.45]},
    }


def test_osm_compiler_builds_routable_hybrid_geography_and_provenance():
    bundle = compile_osm(
        _snapshot(),
        release=_release(),
        raw_sha256=hashlib.sha256(b"snapshot").hexdigest(),
    )
    validate_geography_bundle(bundle)
    assert bundle["manifest"]["mode"] == "hybrid"
    assert bundle["manifest"]["provenance"]["source_license"] == "ODbL-1.0"
    assert bundle["map"]["buildings"][0]["name"] == "测试中心"
    assert any(
        place["name"] == "测试咖啡馆"
        and place["address"] == "中国上海市徐汇区测试路1号"
        for place in bundle["places"].values()
    )
    road_links = [link for link in bundle["links"].values() if link["name"] == "测试路"]
    assert len(road_links) == 2
    assert {"car", "van", "walk", "bicycle", "ebike"} <= set(road_links[0]["modes"])
    assert (
        next(link for link in bundle["links"].values() if link["name"] == "单行测试路")[
            "bidirectional"
        ]
        is False
    )


def test_checked_in_real_geography_pack_is_bounded_and_observed():
    pack = ROOT / "packages/geography/shanghai-xujiahui/1.0.0"
    bundle = json.loads((pack / "geography.json").read_text())
    validate_geography_bundle(bundle)
    assert bundle["manifest"]["city_name"] == "上海市"
    assert bundle["manifest"]["mode"] == "hybrid"
    assert 2_000 <= len(bundle["links"]) <= 20_000
    assert len(bundle["map"]["buildings"]) >= 1_000
    assert any(
        "徐家汇" in place.get("aliases", []) for place in bundle["places"].values()
    )
    assert (pack / "SOURCE.md").is_file()
    assert (pack / "sources/xujiahui-20261018.osm.json.gz").is_file()
    assert (pack / "sources/source-manifest.json").is_file()


def test_real_geography_pack_materializes_before_world_data():
    world = register_canonical_systems(World(seed=20261018))
    geography_package = resolve_content_package(
        "geography://shanghai-xujiahui@1.0.0",
        expected_kind="geography",
    )
    bundle = geography_package.component("geography", required=True)
    assert bundle is not None
    plan = resolve_world_data_plan(
        {
            "schema_id": "lifeworld.world-data-plan",
            "engine_version": "lifeworld-v2.7",
            "base_packs": [
                {
                    "ref": "world-data://shanghai-xujiahui@1.0.0",
                    "selectors": {"regions": ["shanghai-xujiahui"]},
                }
            ],
        },
        persona_overlay=None,
        task_overlay=None,
    )
    install_world_data_models(world, plan)
    world.get_system("geography").install(bundle)
    materialize_world_data_plan(world, plan, task_id="geography-package-test")
    geography = world.get_system("geography")
    projection = geography.map_projection()
    assert geography.city_identity() == {"city_id": "shanghai", "name": "上海市"}
    assert len(world.get_system("spatial").places) == len(bundle["places"])
    assert any(
        point["geography_bundle_ref"] == bundle["manifest"]["bundle_id"]
        for point in (
            place.get("attributes", {})
            for place in world.get_system("spatial").places.values()
        )
    )
    assert len(projection["roads"]) == 3400
    assert len(projection["buildings"]) == 1925
    restaurant = next(
        place_id
        for place_id, place in geography.bundle["places"].items()
        if place["kind"] == "restaurant" and "car" in place["access_nodes"]
    )
    route = world.get_system("mobility").estimate_route(
        "place:shanghai-xujiahui", restaurant, mode="car"
    )
    assert route["destination"] == restaurant
    assert route["distance_km"] > 0
    assert route["steps"]
