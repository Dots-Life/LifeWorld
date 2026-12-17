from __future__ import annotations

import pytest

from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.assembly import register_canonical_systems
from lifeworld.core.clock import MODE_FROZEN, WorldClock
from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope
from worldengine_sdk import PluginError
from worldengine_sdk.files import Files


def domain_world():
    world = World(seed=13)
    register_canonical_systems(world)
    world.ctx.current_user = "alice"
    return world


def command(world, name, payload, *, key="", actor="alice", app="docs"):
    return world.kernel.execute_batch(
        (
            CommandEnvelope(
                name, payload, actor_ref=actor, source=f"app:{app}", idempotency_key=key
            ),
        ),
    )


def test_file_share_uses_same_bytes_with_explicit_target_handle(tmp_path):
    world = domain_world()
    store = ScopedDocumentStore(tmp_path / "files")
    source = Files(store, "alice", "docs", world.clock)
    target = Files(store, "alice", "visa", world.clock)
    original = source.put("proof.txt", b"proof")
    shared = source.share(original["document_id"], "visa", delivery_id="share-proof")
    assert shared["digest"] == original["digest"]
    assert shared["document_id"] != original["document_id"]
    assert target.read(shared["document_id"]) == b"proof"
    with pytest.raises(PluginError):
        target.read(original["document_id"])
    assert len(list(store.blob_root.iterdir())) == 1


def test_published_review_is_readable_as_community_post_and_not_overwritten():
    world = domain_world()
    payload = {
        "review_id": "review:one",
        "entity_ref": "shop:q",
        "content": "A useful review",
        "rating": 4,
    }
    result = command(world, "reputation.review.submit", payload, app="ugc")
    assert result.ok, result
    reputation = world.get_system("reputation")
    post = reputation._query_post(
        {"post_id": result.result["review_id"]}, "alice", "", {}
    )["post"]
    assert post["content"] == payload["content"]
    assert reputation.search("shop:q")[0]["post_id"] == post["post_id"]
    conflict = command(
        world,
        "reputation.review.submit",
        {**payload, "content": "overwrite"},
        app="ugc",
    )
    assert not conflict.ok and conflict.error_code == "review_id_conflict"
    assert reputation.summary("shop:q")["review_count"] == 1


def test_frozen_clock_does_not_suppress_handler_exception():
    clock = WorldClock()
    with (
        pytest.raises(RuntimeError, match="package handler failed"),
        clock.pinned(10),
    ):
        raise RuntimeError("package handler failed")


def test_preview_resume_does_not_charge_preparation_time():
    now = [0.0]
    clock = WorldClock(mode=MODE_FROZEN, monotonic=lambda: now[0])
    clock.skip(7)
    clock.start()
    now[0] = 1000.0
    assert clock.seconds() == 7
    clock.resume_wall()
    now[0] += 5
    assert clock.seconds() == 12
    clock.resume_wall()
    now[0] += 3
    assert clock.seconds() == 15
