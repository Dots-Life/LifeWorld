"""Postal delivery advances only after the resident actually hands over the parcel."""

import json
from datetime import datetime
from pathlib import Path

import pytest

from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.package_runtime.plugin import load_plugin
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import PluginError

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages/organization/lucheng-postal/1.0.0"
EPOCH = datetime.fromisoformat("2026-10-08T09:00:00+08:00")
DESTINATION = "osm-way-497893051"


def postal_world():
    world = World(seed=20261019, epoch=EPOCH)
    register_canonical_systems(world)
    dynamics = json.loads(
        (ROOT / "packages/world-data/shanghai-xujiahui/1.1.0/dynamics.json").read_text()
    )
    world.get_system("world_data").install_models(dynamics["profiles"]["mechanisms"])
    geography = json.loads(
        (ROOT / "packages/geography/shanghai-xujiahui/1.0.0/geography.json").read_text()
    )
    world.get_system("geography").install(geography)
    for place_id in ("place:shanghai-xujiahui", DESTINATION):
        world.get_system("environment").define_area(place_id, "clear")
    manifest = json.loads((PACKAGE / "worldengine.json").read_text())
    postal = install_plugin(
        world,
        load_plugin(PACKAGE, manifest["entrypoint"]),
        package_id="lucheng-postal",
        instance_id="lucheng-postal",
        binding=manifest["binding"],
        service_exports=manifest["service_exports"],
    )
    return world, postal


def checkout(postal):
    return postal.command(
        "commerce.checkout",
        {
            "product_id": "document-express",
            "quantity": 1,
            "delivery_place_id": DESTINATION,
            "delivery_address": "上海市徐汇区虹桥路1号18层材料受理处",
            "scheduled_at": "2026-10-08T18:00:00+08:00",
            "request_key": "visa-postal",
        },
        actor_id="wang_ning",
        idempotency_key="visa-postal",
    )


def test_parcel_waits_for_courier_arrival_and_explicit_user_handoff():
    world, postal = postal_world()
    order = checkout(postal)
    assert order["status"] == "awaiting_user_handoff"
    assert order["fulfillment_status"] == "awaiting_user_handoff"

    with pytest.raises(PluginError, match="取件员尚未到达"):
        postal.command(
            "commerce.confirm_handoff",
            {
                "order_id": order["order_id"],
                "expected_revision": order["revision"],
                "request_key": "too-early",
            },
            actor_id="wang_ning",
            idempotency_key="too-early",
        )

    world.settle_until(9 * 3600)
    waiting = postal.query(
        "commerce.track",
        {"order_id": order["order_id"]},
        actor_id="wang_ning",
    )
    assert waiting["status"] == "awaiting_user_handoff"
    assert waiting["fulfillment_status"] == "courier_waiting"
    notifications = world.get_system("communication").get_notifications("wang_ning")
    assert [row["title"] for row in notifications] == ["取件员已到达"]

    picked_up = postal.command(
        "commerce.confirm_handoff",
        {
            "order_id": order["order_id"],
            "expected_revision": waiting["revision"],
            "request_key": "handed-to-courier",
        },
        actor_id="wang_ning",
        idempotency_key="handed-to-courier",
    )
    assert picked_up["status"] == "in_transit"
    assert picked_up["fulfillment_status"] == "picked_up"

    world.settle_until((9 + 20) * 3600 + 30 * 60)
    delivered = postal.query(
        "commerce.track",
        {"order_id": order["order_id"]},
        actor_id="wang_ning",
    )
    assert delivered["status"] == "delivered"
    assert delivered["fulfillment_status"] == "delivered"
