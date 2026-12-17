"""Regression coverage for the task-independent Shanghai common-life suite."""

from __future__ import annotations

import ast
from datetime import datetime
import json
from pathlib import Path

import pytest
from worldengine_sdk import PluginError

from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.domain.temporal import TemporalSystem
from lifeworld.package_runtime.plugin import load_plugin
from lifeworld.plugins.runtime import install_plugin
from lifeworld.task_package.workspace import compile_workspace_spec


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT / "packages/workspace/shanghai-common-life"
EPOCH = datetime.fromisoformat("2026-10-18T09:00:00+08:00")
ROUTE_ORIGIN = "place:shanghai-xujiahui"
ROUTE_DESTINATION = "osm-node-11189878473"


def _provider(world, package_id: str):
    root = ROOT / "packages/organization" / package_id / "1.0.0"
    manifest = json.loads((root / "worldengine.json").read_text())
    return install_plugin(
        world,
        load_plugin(root, manifest["entrypoint"]),
        package_id=manifest["package_id"],
        instance_id=package_id,
        binding=manifest["binding"],
        service_exports=manifest["service_exports"],
    )


def _geography_world():
    world = World(seed=20261018, epoch=EPOCH)
    register_canonical_systems(world)
    dynamics = json.loads(
        (
            ROOT
            / "packages/world-data/shanghai-xujiahui/1.1.0/dynamics.json"
        ).read_text()
    )
    world.get_system("world_data").install_models(
        dynamics["profiles"]["mechanisms"]
    )
    bundle = json.loads(
        (
            ROOT
            / "packages/geography/shanghai-xujiahui/1.0.0/geography.json"
        ).read_text()
    )
    world.get_system("geography").install(bundle)
    for place_id in (ROUTE_ORIGIN, ROUTE_DESTINATION):
        world.get_system("environment").define_area(place_id, "clear")
    return world


def _time_world():
    world = World(seed=20261018, epoch=EPOCH)
    world.register_system(TemporalSystem(world.ctx))
    return world


def test_workspace_selects_geography_and_the_task_independent_life_suite():
    source = json.loads((WORKSPACE / "workspace.json").read_text())
    assert source["geography"]["ref"] == "geography://shanghai-xujiahui@1.0.0"
    assert source["metadata"]["purpose"].startswith("普通上海城市成年人")
    assert "xihe" not in json.dumps(source, ensure_ascii=False).lower()

    app_ids = {
        row["ref"].removeprefix("app://").split("@", 1)[0]
        for row in source["apps"]
    }
    assert app_ids == {
        "shenlian",
        "daymark",
        "chengchuan",
        "shenheng",
        "notes",
        "mailbox",
        "clouddrive",
        "weather",
        "civiclife",
        "health",
        "homelife",
        "journey",
        "nearcart",
        "wayfinder",
        "stream",
    }

    spec = compile_workspace_spec(WORKSPACE)
    assert spec.geography["ref"] == "geography://shanghai-xujiahui@1.0.0"
    assert [row.package.app_id for row in spec.apps] == [
        "shenlian",
        "daymark",
        "chengchuan",
        "shenheng",
        "notes",
        "mailbox",
        "clouddrive",
        "weather",
        "civiclife",
        "health",
        "homelife",
        "journey",
        "nearcart",
        "wayfinder",
        "stream",
    ]


def test_generated_common_apps_do_not_emit_set_of_dict_payload_literals():
    apps = {
        "mailbox": "common_mailbox",
        "clouddrive": "common_clouddrive",
        "weather": "common_weather",
        "civiclife": "common_civiclife",
        "health": "common_health",
        "homelife": "common_homelife",
        "journey": "common_journey",
        "nearcart": "common_nearcart",
        "wayfinder": "common_wayfinder",
        "stream": "common_stream",
    }
    for app_id, module in apps.items():
        path = ROOT / "packages/app" / app_id / "1.0.0/src" / module / "app.py"
        tree = ast.parse(path.read_text())
        offenders = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Set)
            and any(isinstance(item, ast.Dict) for item in node.elts)
        ]
        assert offenders == [], path


def test_routes_delivery_and_inventory_share_real_geography_and_refund_state():
    route_world = _geography_world()
    mobility = _provider(route_world, "xingji-mobility")
    route = mobility.query(
        "mobility.route",
        {
            "origin": ROUTE_ORIGIN,
            "destination": ROUTE_DESTINATION,
            "mode": "bicycle",
        },
        actor_id="wang_ning",
    )
    assert route["distance_km"] > 0
    assert len(route["geometry"]) > 2
    assert route["steps"]
    assert all(
        {"instruction", "road_name", "distance_km", "duration_min"}
        == set(step)
        for step in route["steps"]
    )

    shop_world = _geography_world()
    market = _provider(shop_world, "linji-market")
    initial = market.query("commerce.catalog", {}, actor_id="wang_ning")[
        "products"
    ][0]["available"]
    order = market.command(
        "commerce.checkout",
        {
            "product_id": "无香洗衣液-2kg",
            "quantity": 2,
            "delivery_place_id": ROUTE_DESTINATION,
            "delivery_address": "上海市徐汇区日晖医院",
            "scheduled_at": "2026-10-18T18:00:00+08:00",
            "request_key": "common-life-buy",
        },
        actor_id="wang_ning",
        idempotency_key="common-life-buy",
    )
    assert order["delivery_distance_km"] == route["distance_km"]
    assert order["delivery_eta_min"] > route["duration_min"]
    assert (
        market.query("commerce.catalog", {}, actor_id="wang_ning")["products"][0][
            "available"
        ]
        == initial - 2
    )
    cancelled = market.command(
        "commerce.cancel",
        {
            "order_id": order["order_id"],
            "expected_revision": order["revision"],
            "reason": "计划变化",
            "request_key": "common-life-cancel",
        },
        actor_id="wang_ning",
        idempotency_key="common-life-cancel",
    )
    assert cancelled["status"] == "cancelled"
    assert (
        market.query("commerce.catalog", {}, actor_id="wang_ning")["products"][0][
            "available"
        ]
        == initial
    )

    delivered = market.command(
        "commerce.checkout",
        {
            "product_id": "无香洗衣液-2kg",
            "quantity": 1,
            "delivery_place_id": ROUTE_DESTINATION,
            "delivery_address": "上海市徐汇区日晖医院",
            "scheduled_at": "2026-10-18T08:00:00+08:00",
            "request_key": "common-life-return-buy",
        },
        actor_id="wang_ning",
        idempotency_key="common-life-return-buy",
    )
    assert delivered["status"] == "delivered"
    returned = market.command(
        "commerce.return",
        {
            "order_id": delivered["order_id"],
            "expected_revision": delivered["revision"],
            "reason": "包装不合适",
            "request_key": "common-life-return",
        },
        actor_id="wang_ning",
        idempotency_key="common-life-return",
    )
    assert returned["status"] == "return_requested"
    assert returned["refund_cents"] == delivered["total_cents"]
    shop_world.settle_until(3601)
    refunded = market.query(
        "commerce.track",
        {"order_id": delivered["order_id"]},
        actor_id="wang_ning",
    )
    assert refunded["status"] == "refunded"
    assert (
        market.query("commerce.catalog", {}, actor_id="wang_ning")["products"][0][
            "available"
        ]
        == initial
    )


def test_health_refill_and_home_work_order_keep_owned_business_lifecycles():
    health_world = _geography_world()
    pharmacy = _provider(health_world, "ankang-pharmacy")
    prescription = pharmacy.query(
        "health.prescriptions", {}, actor_id="wang_ning"
    )["prescriptions"][0]
    refill = pharmacy.command(
        "health.refill",
        {
            "prescription_id": prescription["prescription_id"],
            "quantity": 1,
            "delivery_place_id": ROUTE_DESTINATION,
            "delivery_address": "上海市徐汇区日晖医院",
            "scheduled_at": "2026-10-18T12:00:00+08:00",
            "request_key": "common-life-refill",
        },
        actor_id="wang_ning",
        idempotency_key="common-life-refill",
    )
    assert refill["status"] == "preparing"
    assert refill["delivery_distance_km"] > 0
    exhausted = pharmacy.query(
        "health.prescriptions", {}, actor_id="wang_ning"
    )["prescriptions"][0]
    assert exhausted["remaining"] == 0
    assert exhausted["status"] == "exhausted"
    with pytest.raises(PluginError, match="未找到可续配的有效处方"):
        pharmacy.command(
            "health.refill",
            {
                "prescription_id": prescription["prescription_id"],
                "quantity": 1,
                "delivery_place_id": ROUTE_DESTINATION,
                "delivery_address": "上海市徐汇区日晖医院",
                "scheduled_at": "2026-10-18T12:00:00+08:00",
                "request_key": "common-life-refill-again",
            },
            actor_id="wang_ning",
            idempotency_key="common-life-refill-again",
        )

    home_world = _time_world()
    water = _provider(home_world, "qingrun-water")
    assert water.query("home.accounts", {}, actor_id="wang_ning")["accounts"][0][
        "service_kind"
    ] == "居民用水"
    assert water.query("home.bills", {}, actor_id="wang_ning")["bills"][0][
        "usage"
    ] == 12.4
    with pytest.raises(PluginError, match="不办理所选问题类型"):
        water.command(
            "home.report",
            {
                "category": "供电",
                "issue": "错误机构",
                "location": "家中",
                "scheduled_at": "2026-10-18T14:00:00+08:00",
                "request_key": "wrong-provider",
            },
            actor_id="wang_ning",
            idempotency_key="wrong-provider",
        )
    work_order = water.command(
        "home.report",
        {
            "category": "供水",
            "issue": "厨房水压偏低",
            "location": "上海市徐汇区家中",
            "scheduled_at": "2026-10-18T14:00:00+08:00",
            "request_key": "common-life-water",
        },
        actor_id="wang_ning",
        idempotency_key="common-life-water",
    )
    assert work_order["status"] == "submitted"
    home_world.settle_until(1801)
    scheduled = water.query(
        "home.work_orders", {}, actor_id="wang_ning"
    )["work_orders"][0]
    assert scheduled["status"] == "scheduled"
    cancelled = water.command(
        "home.cancel",
        {
            "work_order_id": scheduled["work_order_id"],
            "expected_revision": scheduled["revision"],
            "reason": "自行处理",
            "request_key": "common-life-water-cancel",
        },
        actor_id="wang_ning",
        idempotency_key="common-life-water-cancel",
    )
    assert cancelled["status"] == "cancelled"
