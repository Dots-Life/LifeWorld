"""Asset title, promised right, physical handover, and reservations stay distinct."""

from tests.kernel_replay import replay_domain_tail

from copy import deepcopy
import pytest

from lifeworld.core.world import World
from lifeworld.domain.assets import AssetSystem
from lifeworld.kernel import CommandEnvelope


def world():
    current = World(seed=7)
    assets = current.register_system(AssetSystem(current.ctx))
    assets.add("room", "landlord", "room", "Shared room")
    return current


def grant(key="lease", **updates):
    return dict(
        grant_id=key,
        asset_id="room",
        grantee_ref="resident",
        rights=["use", "access"],
        start_sec=0,
        end_sec=100,
        exclusive=True,
        revocable=False,
        **updates,
    )


def execute(current, kind, payload, actor="landlord"):
    return current.kernel.execute_batch(
        (CommandEnvelope(kind, payload, actor_ref=actor, source="app:property"),)
    )


def test_handover_and_release_do_not_transfer_title():
    current = world()
    assets = current.get_system("assets")
    assert execute(current, "asset.right.grant", grant()).ok
    assert not assets.access("room", "resident", "access")
    assert not assets.access("room", "landlord", "use")
    assert execute(current, "asset.right.handover", {"grant_id": "lease"}).ok
    assert assets.access("room", "resident", "use")
    assert not assets.access("room", "resident", "alter")
    assert not execute(
        current, "asset.right.revoke", {"grant_id": "lease", "reason": "changed mind"}
    ).ok
    assert execute(
        current,
        "asset.right.revoke",
        {"grant_id": "lease", "reason": "returned keys"},
        actor="resident",
    ).ok
    assert not assets.access("room", "resident", "access")
    assert assets.access("room", "landlord", "use")
    assert assets.assets["room"]["owner_ref"] == "landlord"


def test_preplanned_overlapping_grants_roll_back_as_one_transaction():
    current = world()
    before = current.snapshot()
    commands = tuple(
        CommandEnvelope("asset.right.grant", grant(key), actor_ref="landlord")
        for key in ("a", "b")
    )
    result = current.kernel.execute_batch(commands)
    assert not result.ok and result.error_code == "batch_authority_conflict"
    assert current.snapshot() == before
    assert current.kernel.status == "RUNNING"


def test_adjacent_rights_and_exact_expiry_are_pure():
    current = world()
    assets = current.get_system("assets")
    assert execute(current, "asset.right.grant", grant()).ok
    second = {
        **grant("next"),
        "start_sec": 100,
        "end_sec": 200,
        "grantee_ref": "next-resident",
    }
    assert execute(current, "asset.right.grant", second).ok
    assert not execute(current, "asset.right.handover", {"grant_id": "next"}).ok
    assert execute(current, "asset.right.handover", {"grant_id": "lease"}).ok
    current.clock.skip_to(100)
    before = deepcopy(current.snapshot())
    assert not assets.access("room", "resident", "use")
    assert not assets.access("room", "next-resident", "use")
    assert current.snapshot() == before
    assert execute(current, "asset.right.handover", {"grant_id": "next"}).ok
    assert assets.access("room", "next-resident", "use")


@pytest.mark.parametrize(
    "field,value",
    [
        ("grantee_ref", ""),
        ("rights", ["ownership"]),
        ("end_sec", 0),
        ("rights", ["use", "use"]),
        ("contract_ref", "missing"),
    ],
)
def test_invalid_grants_fail_without_residual_state(field, value):
    current = world()
    before = current.snapshot()
    assert not execute(current, "asset.right.grant", {**grant(), field: value}).ok
    assert current.snapshot() == before


def test_owner_authentication_and_snapshot_tail_recovery():
    current = world()
    before = current.snapshot()
    assert not execute(current, "asset.right.grant", grant(), actor="resident").ok
    assert execute(current, "asset.right.grant", grant()).ok
    assert not execute(
        current, "asset.right.handover", {"grant_id": "lease"}, actor="resident"
    ).ok
    assert execute(current, "asset.right.handover", {"grant_id": "lease"}).ok
    snapshot = current.snapshot()
    replay = world()
    replay_domain_tail(replay, before, current.kernel.event_store.tail(-1))
    assert (
        replay.get_system("assets").snapshot()
        == current.get_system("assets").snapshot()
    )
    restored = world()
    restored.restore(snapshot)
    assert restored.get_system("assets").access("room", "resident", "use")
    assert restored.kernel.registry.query(
        "asset.right.read", {"grant_id": "lease"}, "stranger", "", {}
    ) == {"right": None}
