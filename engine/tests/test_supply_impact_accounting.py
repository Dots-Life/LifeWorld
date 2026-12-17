"""Non-weather composition: sale blockers, per-item scarcity, and owned reads."""

from tests.kernel_replay import replay_domain_tail


from copy import deepcopy

import pytest

from lifeworld.core.world import World
from lifeworld.core.events import Event, WorldEvents, CATEGORY_WORLD
from lifeworld.domain import InventorySystem, MarketSystem, RiskSystem
from lifeworld.kernel import CommandEnvelope
from lifeworld.world_data import normalize_overlay
from lifeworld.apps.package_schema import AppPackageError


def make_world(multiplier=0.8):
    world = World(seed=19)
    for cls in (InventorySystem, MarketSystem, RiskSystem):
        world.register_system(cls(world.ctx))
    from tests.canonical_fixtures.model_data import install_model_data

    install_model_data(world)
    market = world.get_system("market")
    inv = world.get_system("inventory")
    for area, category in [
        ("east", "materials"),
        ("west", "materials"),
        ("east", "medicine"),
    ]:
        market.define_market(
            area,
            category,
            10,
            100,
            100,
            inventory_shortage_supply_multiplier=multiplier,
        )
    for ref, area, cat in [
        ("a", "east", "materials"),
        ("b", "east", "materials"),
        ("c", "west", "materials"),
        ("d", "east", "medicine"),
    ]:
        inv.define_item(
            ref, "product", 20, area, cat, available=10, low_stock_threshold=5
        )
    return world


def execute(world, kind, **payload):
    result = world.kernel.execute_batch(
        (CommandEnvelope(kind, payload, source="system:test"),)
    )
    assert result.ok, (result.error_code, result.result)
    return result


def signal(world, kind, ref, **payload):
    return world.publish_external_event(
        Event(
            kind,
            {"area": "east", "category": "materials", "disruption_ref": ref, **payload},
            "system:inventory",
            CATEGORY_WORLD,
        )
    )


def consume(world, ref, qty):
    return execute(world, "inventory.background.consume", entity_id=ref, quantity=qty)


def restock(world, ref, qty):
    return execute(world, "inventory.restock", entity_id=ref, quantity=qty)


def supply(world, area="east", category="materials"):
    return world.get_system("market").get_market_state(area, category)["supply"]


def stock_events(world, offset=0):
    return [
        row
        for row in world.kernel.event_store.events()[offset:]
        if row["type"] in {"StockRestored", "StockLow", "OutOfStock"}
    ]


def test_restock_is_not_recovery_and_each_root_releases_only_its_own_block():
    world = make_world()
    inv = world.get_system("inventory")
    consume(world, "a", 8)
    signal(world, WorldEvents.SUPPLY_SHOCK, "supplier-closed")
    signal(world, WorldEvents.SUPPLY_SHOCK, "quality-hold")
    offset = len(world.kernel.event_store.events())
    restock(world, "a", 8)
    assert inv.items["a"]["available"] == 10 and inv.get_available("a") == 0
    assert stock_events(world, offset) == []
    signal(world, WorldEvents.SUPPLY_RECOVERED, "supplier-closed")
    assert inv.get_available("a") == 0 and supply(world) == 80
    assert inv.items["a"]["blocked_by"] == {
        "supply_disruption:quality-hold": "供应暂时中断"
    }
    signal(world, WorldEvents.SUPPLY_RECOVERED, "quality-hold")
    assert inv.get_available("a") == 10 and supply(world) == 100
    assert supply(world, "west") == 100 and supply(world, category="medicine") == 100
    count = len(stock_events(world))
    signal(world, WorldEvents.SUPPLY_RECOVERED, "quality-hold")
    signal(world, WorldEvents.SUPPLY_SHOCK, "quality-hold")
    assert len(stock_events(world)) == count and inv.get_available("a") == 10
    assert (
        world.get_system("risk").incidents["supply_disruption:quality-hold"]["status"]
        == "resolved"
    )


def test_item_recovery_cannot_clear_another_item_and_sku_count_does_not_multiply():
    world = make_world()
    consume(world, "a", 6)
    assert supply(world) == 80
    consume(world, "b", 10)
    assert supply(world) == 80  # one declared category indicator, not 0.8 ** 2
    restock(world, "a", 6)
    assert supply(world) == 80
    restock(world, "b", 2)
    restored = stock_events(world)[-1]
    assert restored["type"] == "StockRestored"
    assert (
        restored["payload"]["available"] == 2 and restored["payload"]["threshold"] == 5
    )
    assert supply(world) == 80  # purchasable does not yet mean plentiful
    restock(world, "b", 4)
    assert supply(world) == 100


def test_ending_disruption_with_empty_stock_does_not_publish_false_restoration():
    world = make_world()
    inv = world.get_system("inventory")
    consume(world, "a", 10)
    signal(world, WorldEvents.SUPPLY_SHOCK, "supplier-closed")
    offset = len(world.kernel.event_store.events())
    signal(world, WorldEvents.SUPPLY_RECOVERED, "supplier-closed")
    assert inv.get_available("a") == 0 and not inv.items["a"]["blocked_by"]
    assert not [
        e
        for e in stock_events(world, offset)
        if e["type"] == "StockRestored" and e["payload"]["entity_id"] == "a"
    ]
    assert supply(world) == 80


def test_background_demand_cannot_consume_blocked_stock():
    world = make_world()
    inv = world.get_system("inventory")
    signal(world, WorldEvents.SUPPLY_SHOCK, "quality-hold")
    before = deepcopy(inv.snapshot())
    consume(world, "a", 100)
    assert inv.snapshot() == before


def test_unknown_duration_does_not_invent_recovery_but_declared_duration_settles():
    world = make_world()
    signal(world, WorldEvents.SUPPLY_SHOCK, "unknown-duration")
    signal(world, WorldEvents.SUPPLY_SHOCK, "one-day", duration_days=1)
    world.settle_until(4 * 86400)
    risk = world.get_system("risk")
    assert risk.incidents["supply_disruption:one-day"]["status"] == "resolved"
    assert risk.incidents["supply_disruption:unknown-duration"]["status"] == "active"
    assert world.get_system("inventory").get_available("a") == 0
    signal(world, WorldEvents.SUPPLY_RECOVERED, "unknown-duration")
    assert world.get_system("inventory").get_available("a") == 10


def test_traffic_without_declared_duration_does_not_guess_ninety_minutes():
    world = make_world()
    world.publish_external_event(
        Event(
            WorldEvents.TRAFFIC_ACCIDENT,
            {"area": "east", "disruption_ref": "collision"},
            "system:risk",
            CATEGORY_WORLD,
        )
    )
    world.settle_until(7200)
    assert (
        world.get_system("risk").incidents["traffic_accident:collision"]["status"]
        == "active"
    )


def test_undeclared_inventory_feedback_does_not_turn_one_shop_into_city_inflation():
    world = World()
    from tests.canonical_fixtures.model_data import install_model_data

    install_model_data(world)
    inv = world.register_system(InventorySystem(world.ctx))
    market = world.register_system(MarketSystem(world.ctx))
    market.define_market("east", "materials", 10, 100, 100)
    inv.define_item("a", "product", 10, "east", "materials")
    consume(world, "a", 10)
    assert supply(world) == 100 and market.get_price("east", "materials") == 10


def test_stock_feedback_keeps_independent_market_effects_and_background_frames():
    world = make_world()
    execute(
        world,
        "market.effect.set",
        area="east",
        category="materials",
        effect_id="supplier-cost",
        supply_multiplier=0.5,
    )
    consume(world, "a", 6)
    assert supply(world) == 40
    execute(
        world,
        "market.pressure.background.set",
        area="east",
        category="materials",
        demand=100,
        supply=200,
    )
    assert supply(world) == 80
    restock(world, "a", 6)
    assert supply(world) == 100  # supplier-cost remains, on updated baseline


def test_market_decay_queries_are_pure_and_do_not_return_owner_references():
    world = make_world()
    market = world.get_system("market")
    execute(
        world,
        "market.effect.set",
        area="east",
        category="materials",
        effect_id="backlog",
        demand_multiplier=2,
        half_life_sec=60,
    )
    world.clock.skip_to(60)
    before, rng = deepcopy(market.snapshot()), deepcopy(world.rng.state())
    for _ in range(5):
        assert market.get_price("east", "materials") == 11.76
        state = market.get_market_state("east", "materials")
        assert state["demand"] == 150
        state["effects"]["backlog"]["demand_multiplier"] = 99
    assert market.snapshot() == before and world.rng.state() == rng


def test_snapshot_and_commit_tail_keep_exact_shortage_contributors_and_closed_roots():
    world = make_world()
    consume(world, "a", 10)
    signal(world, WorldEvents.SUPPLY_SHOCK, "closure-a")
    signal(world, WorldEvents.SUPPLY_SHOCK, "closure-b")
    snapshot = deepcopy(world.snapshot())
    offset = world.kernel.event_store.position
    restored = make_world()
    restored.restore(snapshot)

    def finish(w):
        signal(w, WorldEvents.SUPPLY_RECOVERED, "closure-a")
        restock(w, "a", 2)
        signal(w, WorldEvents.SUPPLY_RECOVERED, "closure-b")
        return {
            name: deepcopy(w.get_system(name).snapshot())
            for name in ("inventory", "market", "risk")
        }

    expected = finish(world)
    assert finish(restored) == expected
    replayed = make_world()
    replay_domain_tail(replayed, snapshot, world.kernel.event_store.tail(offset))
    assert {name: replayed.get_system(name).snapshot() for name in expected} == expected
    for w in (world, restored, replayed):
        assert supply(w) == 80
        restock(w, "a", 5)
        assert supply(w) == 100
        signal(w, WorldEvents.SUPPLY_SHOCK, "closure-b")
        assert w.get_system("inventory").get_available("a") == 7


@pytest.mark.parametrize("value", [0, -1, 1.1, True, "0.8"])
def test_invalid_content_market_feedback_rejected_before_assembly(value):
    with pytest.raises(AppPackageError, match="inventory_shortage_supply_multiplier"):
        normalize_overlay(
            {
                "engine_version": "lifeworld-v2.7",
                "schema_id": "lifeworld.world-overlay",
                "overlay_id": "test",
                "scope": "organization",
                "default_provenance": {"source_id": "test", "data_mode": "synthetic"},
                "operations": [
                    {
                        "operation": "add",
                        "collection": "markets",
                        "data": {
                            "area": "east",
                            "category": "materials",
                            "base_price": 10,
                            "inventory_shortage_supply_multiplier": value,
                        },
                    }
                ],
            },
            expected_scope="organization",
        )


def test_transaction_late_rejection_rolls_back_stock_and_market():
    world = make_world()
    before = deepcopy(world.snapshot())

    def commit(tx):
        tx.command(
            CommandEnvelope(
                "inventory.background.consume",
                {"entity_id": "a", "quantity": 10},
                source="system:test",
            )
        )
        assert supply(world) == 80
        tx.command(
            CommandEnvelope(
                "inventory.restock",
                {"entity_id": "missing", "quantity": 1},
                source="system:test",
            )
        )
        return {}

    result = world.kernel.execute_transaction(commit)
    assert not result.ok and result.error_code == "inventory_item_not_found"
    assert world.snapshot() == before


def test_market_effect_cannot_overwrite_the_stock_reducers_identity():
    world = make_world()
    consume(world, "a", 6)
    before = deepcopy(world.snapshot())
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "market.effect.set",
                {
                    "area": "east",
                    "category": "materials",
                    "effect_id": "stock:east:materials",
                    "supply_multiplier": 1,
                },
                source="system:test",
            ),
        )
    )
    assert not result.ok and result.error_code == "reserved_market_effect"
    assert world.snapshot() == before


def test_threshold_is_a_declared_item_quantity_not_five_of_every_unit():
    world = make_world()
    inv = world.get_system("inventory")
    inv.define_item(
        "bulk", "material", 1000, "west", "materials", low_stock_threshold=200
    )
    consume(world, "bulk", 850)
    assert stock_events(world)[-1]["payload"]["threshold"] == 200
    assert supply(world, "west") == 80
    restock(world, "bulk", 100)
    assert supply(world, "west") == 100
    inv.define_item("rare", "part", 4, "west", "materials")  # default: only depletion
    consume(world, "rare", 1)
    assert supply(world, "west") == 100


@pytest.mark.parametrize("threshold", [-1, 21, True, 1.5])
def test_bad_item_threshold_rejects_content(threshold):
    with pytest.raises(AppPackageError, match="low_stock_threshold"):
        normalize_overlay(
            {
                "engine_version": "lifeworld-v2.7",
                "schema_id": "lifeworld.world-overlay",
                "overlay_id": "test",
                "scope": "organization",
                "default_provenance": {"source_id": "test", "data_mode": "synthetic"},
                "operations": [
                    {
                        "operation": "add",
                        "collection": "inventory",
                        "data": {
                            "item_id": "a",
                            "total": 20,
                            "low_stock_threshold": threshold,
                        },
                    }
                ],
            },
            expected_scope="organization",
        )
