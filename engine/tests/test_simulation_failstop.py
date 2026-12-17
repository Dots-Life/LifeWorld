"""Uncommitted process/catalog changes roll back; snapshots stay detached."""

from copy import deepcopy

from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope, CommandRejected
from lifeworld.simulation import BackgroundProcessHost


def test_rejected_sample_update_restores_trimmed_history_and_detached_snapshot():
    world = World(seed=13)
    host = world.register_system(BackgroundProcessHost(world.ctx))
    host.configure(
        {
            "schema_id": host.schema_id,
            "macro_drivers": [
                {
                    "process_id": "history",
                    "factor": "demand",
                    "baseline": 1,
                    "interval_sec": 3600,
                }
            ],
        }
    )
    host.samples = [
        {"process_id": "history", "sample": {"value": n}} for n in range(10000)
    ]
    before = deepcopy(host.samples)
    snapshot = world.snapshot()
    runtime_before = deepcopy(host.runtime)

    def fail(transaction):
        transaction.command(
            CommandEnvelope(
                "simulation.macro.set",
                {"factor": "demand", "value": 9},
                source="system:simulation",
            )
        )
        transaction.command(
            CommandEnvelope(
                "simulation.process.commit",
                {
                    "process_id": "history",
                    "tick": 0,
                    "at_sec": 0,
                    "next_due_sec": 3600,
                    "enabled": True,
                    "state": {},
                    "sample": {"value": 10000},
                    "command_kinds": [],
                },
                source="system:simulation",
            )
        )
        raise CommandRejected("business_rejected", "undo this transaction")

    result = world.kernel.execute_transaction(fail)
    assert not result.ok and result.error_code == "business_rejected"
    assert host.samples == before
    assert host.runtime == runtime_before
    assert host.macro == snapshot["systems"]["simulation"]["macro"]
    assert world.kernel.status == "RUNNING"
    world.settle_until(host.next_wakeup_sec())
    assert len(host.samples) == 10000 and host.samples[0] == before[1]
    assert host.runtime["history"]["tick"] == 1
    host.samples[0]["sample"]["value"] = -1
    assert snapshot["systems"]["simulation"]["samples"][0]["sample"]["value"] == 0


def test_catalog_rejection_rolls_back_existing_and_new_offers():
    from lifeworld.domain.catalog import CatalogSystem

    world = World(seed=13)
    catalog = world.register_system(CatalogSystem(world.ctx))
    catalog.add("offer", "shop", "Book", "book", attributes={"terms": {"returns": 7}})
    snapshot = world.snapshot()

    def fail(transaction):
        transaction.command(
            CommandEnvelope(
                "catalog.offer.availability.set",
                {"offer_id": "offer", "available": False},
            )
        )
        transaction.command(
            CommandEnvelope(
                "catalog.offer.register",
                {
                    "offer_id": "new",
                    "provider_ref": "shop",
                    "name": "Another",
                    "category": "book",
                },
            )
        )
        raise CommandRejected("rejected", "cancel the batch")

    assert not world.kernel.execute_transaction(fail).ok
    assert world.kernel.status == "RUNNING"
    assert catalog.offers["offer"]["available"] is True
    assert "new" not in catalog.offers
    catalog.offers["offer"]["attributes"]["terms"]["returns"] = 30
    assert (
        snapshot["systems"]["catalog"]["offers"]["offer"]["attributes"]["terms"][
            "returns"
        ]
        == 7
    )
