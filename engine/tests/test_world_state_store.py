from copy import deepcopy
import json

import pytest

from lifeworld.core.events import Event
from lifeworld.core.identifiers import identifier_scope
from lifeworld.core.world import World
from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.kernel import WorldFaultedError
from tests.test_event_journal_scaling import _register_tick


def scene():
    world = World(seed=23)
    _register_tick(world)
    return world


def tick(world, value):
    world.publish_external_event(
        Event("JournalTick", {"value": value}, source="system:journal_test")
    )


def normalized(state):
    return json.loads(json.dumps(state))


def test_clock_delta_does_not_repeat_unchanged_owners(tmp_path):
    world = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    world.settle_until(60)
    changed = store.save(world)
    record = store.journal.recovery().tail[-1]
    assert record.kind == "world_state_delta"
    assert record.payload["base_sequence"] == -1
    assert "apps" not in record.payload["changes"]
    assert "systems" not in record.payload["changes"]
    assert changed == frozenset(record.payload["changes"])
    assert len(json.dumps(record.payload)) < len(json.dumps(world.snapshot())) / 2
    assert store.snapshot() == normalized(world.snapshot())
    store.close()


def test_native_clock_only_cut_can_skip_durable_save(tmp_path):
    """Fast-forward does not fsync a full World for every empty second."""
    world = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    world.settle_until(60)
    assert not store.needs_semantic_save(world)
    before = store.journal.head_sequence
    # A native owner update is a control-clock change, not a business owner
    # mutation.  The next event or explicit terminal export will save it.
    world.native_clock = {
        "run_id": "probe",
        "origin_world_sec": 0,
        "relative_ns": 60 * 1_000_000_000,
        "request_sequence": 1,
        "last_bound_ns": 60 * 1_000_000_000,
        "last_minimum_ns": 0,
        "settled_commit_seq": -1,
    }
    assert not store.needs_semantic_save(world)
    assert store.journal.head_sequence == before
    store.close()


def test_delta_cannot_claim_a_different_durable_prefix(tmp_path):
    from lifeworld.core.durability import DurabilityFormatError

    world = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = world.snapshot()
    with pytest.raises(DurabilityFormatError, match="preceding durable cut"):
        store.journal.append(
            kind="world_state_delta",
            correlation_id="bad-prefix",
            world_sec=0,
            payload={
                "base_sequence": 2,
                "after_commit_seq": -1,
                "commits": [],
                "changes": {
                    key: state[key]
                    for key in ("world_sec", "datetime", "settled_to", "native_clock")
                },
            },
        )
    assert store.journal.head_sequence == -1
    store.close()


def test_save_cannot_silently_drop_a_durable_owner(tmp_path):
    world = scene()
    initial = world.snapshot()
    initial["development_preview"] = {"paused": True}
    store = WorldStateStore.create(tmp_path / "state", initial)
    with pytest.raises(ValueError, match="remove a durable state owner"):
        store.save(world)
    assert store.snapshot() == normalized(initial)
    assert world.kernel.faulted
    store.close()


def test_cut_recovery_checkpoint_and_continuation_match_full_snapshot(tmp_path):
    world = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    for value in range(19):
        tick(world, value)
        world.settle_until(value + 1)
        store.save(world)
        assert store.snapshot() == normalized(world.snapshot())
    # A checkpoint has been published, followed by a nonempty tail.
    recovery = store.journal.recovery()
    assert recovery.checkpoint.journal_sequence == 15
    assert len(recovery.tail) == 3
    assert all(len(r.payload["commits"]) == 1 for r in recovery.tail)
    store.close()
    reopened, saved = WorldStateStore.open(tmp_path / "state")
    restored = scene()
    restored.restore(saved)
    assert normalized(restored.snapshot()) == normalized(world.snapshot())
    for target in (world, restored):
        with identifier_scope("continuation"):
            tick(target, 123)
            target.settle_until(30)
    assert normalized(restored.snapshot()) == normalized(world.snapshot())
    reopened.save(restored)
    reopened.close()


def test_no_commit_cut_preserves_lifecycle_state_and_preview(tmp_path):
    world = scene()
    initial = world.snapshot()
    initial["development_preview"] = {"paused": True}
    store = WorldStateStore.create(tmp_path / "state", initial)
    world.settle_until(60)
    store.save(world, preview_paused=False)
    store.close()
    reopened, saved = WorldStateStore.open(tmp_path / "state")
    assert saved.pop("development_preview") == {"paused": False}
    assert saved == normalized(world.snapshot())
    assert saved["kernel"]["event_store"]["commits"] == []
    reopened.close()


def test_persistence_error_is_sticky_and_does_not_undo_world(tmp_path, monkeypatch):
    world = scene()
    initial = world.snapshot()
    store = WorldStateStore.create(tmp_path / "state", initial)
    tick(world, 42)

    def failed(*args):
        raise OSError("disk full")

    monkeypatch.setattr(store.journal, "_append_record", failed)
    with pytest.raises(Exception, match="outcome requires recovery"):
        store.save(world)
    assert world.kernel.faulted
    assert world.kernel.event_store.events()[0]["payload"] == {"value": 42}
    with pytest.raises(WorldFaultedError):
        store.save(world)
    store.close()
    reopened, saved = WorldStateStore.open(tmp_path / "state")
    assert saved == normalized(initial)
    reopened.close()


def test_detached_snapshot_and_cut_cannot_mutate_live_history():
    world = scene()
    tick(world, 1)
    baseline = deepcopy(world.snapshot())
    exported = world.snapshot()
    exported["kernel"]["event_store"]["commits"][0]["events"][0]["payload"][
        "value"
    ] = -5
    cut = world.persistence_cut(-1)
    cut["commits"][0]["events"][0]["payload"]["value"] = -6
    cut["state"]["kernel"]["causal"]["derived_sources"].clear()
    assert world.snapshot() == baseline


def test_partial_tail_is_never_reported_as_a_new_cut(tmp_path):
    world = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    tick(world, 1)
    store.save(world)
    expected = store.snapshot()
    path = next((tmp_path / "state/journal").glob("*.open"))
    store.close()
    with path.open("ab") as stream:
        stream.write(b'{"partial":')
    reopened, saved = WorldStateStore.open(tmp_path / "state")
    assert saved == expected
    reopened.close()


def test_checkpoint_preserves_exact_cut_when_wall_clock_moves_during_write(
    tmp_path, monkeypatch
):
    world = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    for _ in range(15):
        store.save(world)
    append = store.journal.append

    def advancing_write(**kwargs):
        result = append(**kwargs)
        world.clock.skip(5)
        return result

    monkeypatch.setattr(store.journal, "append", advancing_write)
    store.save(world)
    assert world.clock.seconds() == 5
    assert store.snapshot()["world_sec"] == 0
    store.close()


def test_saved_actor_revision_is_from_the_cut_not_later_inference(
    tmp_path, monkeypatch
):
    world = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    snapshot_cut = world.persistence_cut

    def cut_with_actor(cursor):
        cut = snapshot_cut(cursor)
        # A concurrent inference may advance the live Actor revision while
        # the already-detached state is being fsynced. The save acknowledges
        # only the revision actually captured, so the next sync persists more.
        cut["state"]["actors"] = {"persistence_revision": 7}
        return cut

    monkeypatch.setattr(world, "persistence_cut", cut_with_actor)
    store.save(world)
    assert store.saved_actor_revision == 7
    assert store.snapshot()["actors"]["persistence_revision"] == 7
    store.close()


def test_reopening_does_not_reset_periodic_checkpoint_budget(tmp_path):
    world = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    for _ in range(15):
        store.save(world)
    store.close()
    reopened, saved = WorldStateStore.open(tmp_path / "state")
    world.restore(saved)
    reopened.save(world)
    assert reopened.journal.checkpoint_sequence == 15
    assert reopened.journal.recovery().tail == ()
    reopened.close()


def test_wait_resumption_cannot_rewind_a_newer_persisted_wall_cut(
    tmp_path, monkeypatch
):
    """Real preview wall time can outlive a pending Actor and requested deadline."""
    from lifeworld.actors import ActorRuntime
    from lifeworld.core.clock import MODE_WALL
    from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator

    reading = [0.0]
    world = World(seed=23, mode=MODE_WALL)
    world.clock._monotonic = lambda: reading[0]
    world.clock.rebase(0)
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    pending = [True]
    monkeypatch.setattr(runtime, "has_pending_inference", lambda: pending[0])
    coordinator = WorldRuntimeCoordinator(world)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    saved = []

    def finish_inference():
        reading[0] += 601.0
        with coordinator.lifecycle("other-request-save"):
            store.save(world)
            saved.append(store.journal.head_world_sec)
        pending[0] = False
        return True

    monkeypatch.setattr(runtime, "wait_for_pending_inference", finish_inference)
    try:
        elapsed = coordinator.advance_by(600)
        assert saved == [601]
        assert elapsed >= 600
        store.save(world)
        assert store.snapshot()["world_sec"] == 601
        assert world._settled_to == 601
        assert not world.kernel.faulted
    finally:
        store.close()
