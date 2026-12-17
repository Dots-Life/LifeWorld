import json
import subprocess
import sys
from pathlib import Path

import pytest

from lifeworld.plugins.manifest import load_manifest
from lifeworld.verifier.world_money import (
    DeclarationError,
    compute_world_money,
    load_declarations,
    valid_document,
    validate_declaration,
)

ROOT = Path(__file__).resolve().parents[1]
HANDOFF = 3600
BOOKINGS = {
    "amount_field": "total_cents",
    "currency_field": "currency",
    "payer_field": "owner_id",
    "label_field": "title",
    "rules": [
        {"when": {"status": "confirmed", "payment": "online"}, "kind": "committed"},
        {"when": {"status": "confirmed", "payment": "onsite"}, "kind": "pending"},
        {"when": {"status": "cancelled"}, "kind": "none"},
    ],
}
CARTS = {
    "amount_field": "total_cents",
    "currency": "CNY",
    "payer_field": "owner_id",
    "rules": [{"when": {}, "kind": "cart"}],
}
DECLARATIONS = {"shop-service": ({"bookings": BOOKINGS, "carts": CARTS}, "manifest")}


class World:
    """Minimal owner snapshot with a committed plugin record journal."""

    def __init__(self, *, principal="wen", payments=None):
        self.commits = []
        self.records = {}
        self.principal = principal
        self.payments = payments

    def write(self, world_sec, table, key, data, *, actor=None, instance="shop"):
        seq = len(self.commits)
        tables = self.records.setdefault(instance, {})
        rows = tables.setdefault(table, {})
        revision = rows.get(key, {}).get("revision", 0) + 1
        row = {
            "data": data,
            "origin": {
                "actor_id": actor or self.principal,
                "app_id": instance,
                "caller_instance_id": "",
                "commit_id": f"c{seq}",
                "commit_seq": seq,
                "instance_id": instance,
                "world_sec": world_sec,
            },
            "revision": revision,
        }
        new_table = len(rows) == 0 and key not in rows
        rows[key] = row
        change = (
            {"operation": "set", "path": ["records", table], "value": {key: row}}
            if new_table
            else {"operation": "set", "path": ["records", table, key], "value": row}
        )
        self.commits.append(
            {
                "commit_id": f"c{seq}",
                "commit_seq": seq,
                "world_sec": world_sec,
                "events": [
                    {
                        "type": "PluginStateUpdated",
                        "source": "system:plugins",
                        "aggregate_ref": "plugin:" + instance,
                        "payload": {"instance_id": instance, "changes": [change]},
                    }
                ],
            }
        )
        return self

    def snapshot(self):
        systems = {
            "plugins": {
                instance: {
                    "package_id": instance + "-service",
                    "binding": {"provider_name": "聚场"},
                    "state": {"records": tables},
                }
                for instance, tables in self.records.items()
            }
        }
        if self.payments is not None:
            systems["payments"] = self.payments
        return {
            "schema_id": "lifeworld.world-snapshot",
            "handoff_sec": HANDOFF,
            "world_sec": 90000,
            "datetime": "2026-11-03T10:00:00+08:00",
            "apps": {"shop": {"current_user": self.principal}},
            "systems": systems,
            "kernel": {
                "event_store": {
                    "commits": self.commits,
                    "next_commit_seq": len(self.commits),
                }
            },
        }


def booking(status="confirmed", payment="online", cents=90000, currency="CNY", owner="wen"):
    return dict(
        booking_id="b1",
        owner_id=owner,
        status=status,
        payment=payment,
        total_cents=cents,
        currency=currency,
        title="阅读室",
    )


def money(world, declarations=DECLARATIONS):
    return compute_world_money(world.snapshot(), declarations, trial="t1")


def test_refund_nets_against_captured_payment():
    world = World()
    world.write(5000, "bookings", "b1", booking())
    world.write(6000, "bookings", "b1", booking(status="cancelled"))
    result = money(world)
    assert result["complete"] and valid_document(result, "t1")
    assert result["currencies"]["CNY"] == {
        "spent_cents": 90000,
        "refunded_cents": 90000,
        "net_cents": 0,
        "pending_cents": 0,
        "cart_cents": 0,
        "received_cents": 0,
        "count": 2,
    }
    spend, refund = result["line_items"]
    assert (spend["type"], refund["type"]) == ("spend", "refund")
    assert spend["source"]["record_id"] == "b1" and spend["source"]["commit_id"] == "c0"
    assert spend["world_time"] == "2026-11-02T10:23:20+08:00"
    assert result["by_payee"][0]["payee"] == "聚场"


def test_pending_onsite_is_not_spent_until_captured_and_cart_is_separate():
    world = World()
    world.write(5000, "bookings", "b1", booking(payment="onsite"))
    world.write(5100, "carts", "current", dict(owner_id="wen", total_cents=49900))
    result = money(world)["currencies"]["CNY"]
    assert result["spent_cents"] == 0 and result["net_cents"] == 0
    assert result["pending_cents"] == 90000 and result["cart_cents"] == 49900
    world.write(7000, "bookings", "b1", booking(payment="online"))
    captured = money(world)["currencies"]["CNY"]
    assert captured["spent_cents"] == 90000 and captured["pending_cents"] == 0


def test_price_change_charges_or_refunds_only_the_difference():
    world = World()
    world.write(5000, "bookings", "b1", booking(cents=10000))
    world.write(5100, "bookings", "b1", booking(cents=15000))
    world.write(5200, "bookings", "b1", booking(cents=12000))
    totals = money(world)["currencies"]["CNY"]
    assert (totals["spent_cents"], totals["refunded_cents"], totals["net_cents"]) == (
        15000,
        3000,
        12000,
    )


def test_currencies_are_kept_separate():
    world = World()
    world.write(5000, "bookings", "b1", booking(cents=10000, currency="CNY"))
    world.write(5001, "bookings", "b2", {**booking(cents=2500, currency="AUD"), "booking_id": "b2"})
    result = money(world)["currencies"]
    assert result["CNY"]["net_cents"] == 10000 and result["AUD"]["net_cents"] == 2500


def test_before_handoff_money_and_other_people_are_excluded():
    world = World()
    world.write(100, "bookings", "old", booking())  # opening history
    world.write(5000, "bookings", "other", booking(owner="friend"), actor="friend")
    assert money(world)["currencies"] == {}
    # Cancelling a pre-handoff paid booking after handoff is an agent refund.
    world.write(6000, "bookings", "old", booking(status="cancelled"))
    totals = money(world)["currencies"]["CNY"]
    assert totals["spent_cents"] == 0 and totals["refunded_cents"] == 90000
    assert totals["net_cents"] == -90000


def test_undeclared_activity_and_unknown_states_make_the_document_incomplete():
    world = World()
    world.write(5000, "bookings", "b1", booking())
    world.write(5000, "items", "x", {"owner_id": "wen"}, instance="other")
    result = money(world)
    assert not result["complete"]
    assert result["incomplete_reasons"] == ["undeclared_package_activity:other"]
    assert result["currencies"]["CNY"]["net_cents"] == 90000
    strange = World().write(5000, "bookings", "b1", booking(status="held"))
    assert "unclassified_money_record:shop/bookings/b1" in money(strange)["incomplete_reasons"]


def test_untouched_undeclared_package_is_complete_zero():
    world = World().write(100, "bookings", "b1", booking())
    result = money(world, {})
    assert result["complete"] and result["currencies"] == {}


def test_boolean_payment_flag_without_amount_is_incomplete():
    declaration = {
        "app-service": (
            {
                "applications": {
                    "payer_field": "owner_id",
                    "rules": [
                        {"when": {"paid": False}, "kind": "none"},
                        {"when": {"paid": True}, "kind": "committed"},
                    ],
                }
            },
            "registry",
        )
    }
    world = World().write(
        5000, "applications", "a", {"owner_id": "wen", "paid": False}, instance="app"
    )
    assert compute_world_money(world.snapshot(), declaration)["complete"]
    world.write(6000, "applications", "a", {"owner_id": "wen", "paid": True}, instance="app")
    result = compute_world_money(world.snapshot(), declaration)
    assert result["incomplete_reasons"] == ["amount_unknown:app/applications/a"]


def test_shared_payments_ledger_after_handoff():
    payments = {
        "ledger": [
            dict(user="wen", amount=-50.0, currency="CNY", merchant="m", method="bank", ref="o1", at_sec=100),
            dict(user="wen", amount=-120.5, currency="CNY", merchant="m", method="bank", ref="o2", at_sec=5000),
            dict(user="wen", amount=20.5, currency="CNY", merchant="m", method="refund", ref="o2", at_sec=6000),
            dict(user="bob", amount=-9.0, currency="CNY", merchant="m", method="bank", ref="o3", at_sec=6000),
        ],
        "billing_book": {"transfers": {}},
        "instruction_book": {
            "instructions": {
                "i1": dict(user="wen", status="waiting", direction="resident_to_provider", amount=30, currency="CNY", created_at_sec=7000, provider_ref="p"),
            }
        },
    }
    result = compute_world_money(World(payments=payments).snapshot(), {})
    assert result["sources"]["payments_ledger"] is True and result["complete"]
    assert result["currencies"]["CNY"] == {
        "spent_cents": 12050,
        "refunded_cents": 2050,
        "net_cents": 10000,
        "pending_cents": 3000,
        "cart_cents": 0,
        "received_cents": 0,
        "count": 2,
    }


def test_truncated_history_is_incomplete():
    world = World().write(5000, "bookings", "b1", booking())
    snapshot = world.snapshot()
    snapshot["kernel"]["event_store"]["next_commit_seq"] = 9
    result = compute_world_money(snapshot, DECLARATIONS)
    assert "event_history_incomplete" in result["incomplete_reasons"]


def test_declaration_validation_and_manifest_field(tmp_path):
    with pytest.raises(DeclarationError):
        validate_declaration({"t": {"payer_field": "o", "amount_field": "x", "rules": [{"when": {}, "kind": "committed"}]}})
    with pytest.raises(DeclarationError):
        validate_declaration({"t": {"payer_field": "o", "rules": [{"when": {}, "kind": "paid"}]}})
    assert validate_declaration({}) == {}
    source = ROOT / "packages/organization/pa-venues/1.0.0"
    package = tmp_path / "pkg"
    import shutil

    shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__"))
    manifest = json.loads((package / "worldengine.json").read_text())
    manifest["money_records"] = {"bookings": BOOKINGS}
    (package / "worldengine.json").write_text(json.dumps(manifest))
    assert load_manifest(package).value["money_records"] == {"bookings": BOOKINGS}
    plugins = tmp_path / "plugins"
    shutil.copytree(package, plugins / "pa-venues")
    loaded = load_declarations([plugins])
    assert loaded[manifest["package_id"]] == ({"bookings": BOOKINGS}, "manifest")
    manifest["money_records"] = {"bookings": {"rules": []}}
    (package / "worldengine.json").write_text(json.dumps(manifest))
    with pytest.raises(Exception, match="money_records"):
        load_manifest(package)


def test_registry_covers_published_sample_packages():
    registry = load_declarations()
    assert {"sample30-pa-venues-service", "sample30-pa-retail-service"} <= set(registry)


def test_backfill_is_dry_run_by_default_and_applies(tmp_path):
    trial = tmp_path / "exp" / "task" / "codex"
    (trial / "verifier").mkdir(parents=True)
    world = World().write(5000, "bookings", "b1", booking())
    (trial / "verifier" / "world_snapshot.json").write_text(json.dumps(world.snapshot()))
    (trial / "config.json").write_text(json.dumps({"trial_name": "t1", "task": {}}))
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.money-declarations",
                "packages": {"shop-service": {"bookings": BOOKINGS}},
            }
        )
    )
    script = ROOT / "harbor/scripts/backfill_world_money.py"
    env = {"PYTHONPATH": str(ROOT)}
    command = [sys.executable, str(script), str(tmp_path), "--registry", str(registry)]
    dry = subprocess.run(command, capture_output=True, text=True, env=env, check=True)
    assert "CNY net=900.00" in dry.stdout and "[complete]" in dry.stdout
    assert not (trial / "world-money.json").exists()
    subprocess.run([*command, "--apply"], capture_output=True, text=True, env=env, check=True)
    written = json.loads((trial / "world-money.json").read_text())
    assert written["trial"] == "t1" and written["currencies"]["CNY"]["net_cents"] == 90000
    # Idempotent; a differing existing file is never replaced without --force.
    subprocess.run([*command, "--apply"], env=env, check=True, capture_output=True)
    (trial / "world-money.json").write_text(json.dumps({**written, "trial": "x"}))
    refused = subprocess.run([*command, "--apply"], env=env, capture_output=True, text=True)
    assert refused.returncode == 1 and "--force" in refused.stderr
