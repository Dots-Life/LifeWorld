"""Native observation ingress stays independent of slow business settlement."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Event, Thread
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from lifeworld.actors import ActorRuntime
from lifeworld.core.native_time import NS, NativeWorldTime
from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from lifeworld.core.world import World
from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.domain.communication import CommunicationSystem
from lifeworld.server import http_api


@pytest.fixture
def ingress(tmp_path, monkeypatch, request):
    world = World(seed=7)
    world.register_system(CommunicationSystem(world.ctx))
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    runtime.bind_trajectory_journal(tmp_path / "actor-trajectory.jsonl")
    world.settle_until(7)
    coordinator = WorldRuntimeCoordinator(world)
    if getattr(request, "param", True):
        NativeWorldTime(coordinator).bind("run")
    state = http_api.EngineState.__new__(http_api.EngineState)
    state.world = world
    state.coordinator = coordinator
    state._durable_state = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state._last_saved_actor_revision = state._durable_state.saved_actor_revision
    state.state_path = tmp_path / "state"
    state.preview_enabled = False
    state.notif_dir = str(tmp_path / "notifications")
    state.persona_id = "user"
    state.sync = Mock(wraps=state.sync)
    state._save = Mock(wraps=state._save)
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    server = http_api.CoordinatedThreadingHTTPServer(
        ("127.0.0.1", 0),
        http_api.PrivilegedHandler,
        state,
        coordinate_requests=False,
    )
    serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serving.start()

    def post(events, *, path="/agent-trajectory"):
        body = {"events": events} if path == "/agent-trajectory" else events
        request = Request(
            f"http://127.0.0.1:{server.server_port}" + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            response = urlopen(request, timeout=2)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    try:
        yield state, post
    finally:
        server.shutdown()
        server.server_close()
        serving.join(timeout=3)
        assert not serving.is_alive()
        state._durable_state.close()


def observation(world, identity="event", *, second=7):
    return {
        "external_event_id": identity,
        "observed_at": world.clock.iso_at(second),
        "kind": "tool_call",
        "data": {"name": "AskUserQuestion", "arguments": {"question": "Ready?"}},
    }


def test_ingress_uses_durable_cut_while_business_clock_is_ahead(ingress):
    state, post = ingress
    world = state.world
    event = observation(world)
    with state.coordinator.lifecycle("native_actor_inference"):
        # Native settlement has advanced its working clock, but cannot publish
        # or save this cut until current-moment Actor inference completes.
        world.clock.skip(30)
        assert post([event]) == (
            200,
            {"accepted": 1, "high_water_sequence": 1, "deferred": 0},
        )
        # A slow business cut defers, never rejects, a later native observation.
        assert post([observation(world, "future", second=8)]) == (
            200,
            {"accepted": 0, "high_water_sequence": 1, "deferred": 1},
        )
        # Ingress did not release the lifecycle gate to make progress.
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert not pool.submit(state.coordinator._lock.acquire, False).result(2)
    (row,) = world.actor_runtime.trajectory.all_events()
    assert row["observed_at"] == event["observed_at"]
    assert row["ingested_world_sec"] == 7
    assert world.clock.seconds() == 37
    state.sync.assert_not_called()
    state._save.assert_not_called()


def native_settle(post, seconds, *, sequence=1, minimum=0):
    status, result = post({
        "run_id": "run", "request_sequence": sequence,
        "minimum_ns": minimum * NS, "relative_ns": seconds * NS,
    }, path="/native-time/settle")
    assert status == 200 and "error" not in result, result
    return result


@pytest.mark.parametrize("export", ["trajectory", "terminal"])
def test_clock_only_http_wait_publishes_on_export_and_recovers(
    ingress, tmp_path, export
):
    state, post = ingress
    store = state._durable_state
    before = store.journal.head_sequence
    assert native_settle(post, 30)["relative_ns"] == 30 * NS
    assert store.journal.head_sequence == before
    assert store.native_world_sec == 7
    assert state.world.clock.seconds() == 37
    if export == "trajectory":
        assert post([observation(state.world, second=37)])[0] == 200
    else:
        status, snapshot = post(None, path="/persisted-state")
        assert status == 200 and snapshot["world_sec"] == 37
    assert store.journal.head_sequence == before + 1
    assert store.native_world_sec == 37
    assert post([observation(state.world, "future", second=38)])[1]["deferred"] == 1
    assert store.journal.head_sequence == before + 1

    store.close()
    state._durable_state, saved = WorldStateStore.open(tmp_path / "state")
    restored = World(seed=7)
    restored.register_system(CommunicationSystem(restored.ctx))
    runtime = restored.attach_actor_runtime(ActorRuntime(restored.ctx))
    restored.restore(saved)
    runtime.bind_trajectory_journal(tmp_path / "actor-trajectory.jsonl")
    assert restored.clock.seconds() == 37
    assert runtime.trajectory.all_events() == state.world.actor_runtime.trajectory.all_events()


@pytest.mark.parametrize("owner", ["projection", "outbox"])
@pytest.mark.parametrize("delay", [0, 30])
def test_delivery_only_native_event_is_saved_without_a_new_commit(ingress, owner, delay):
    from lifeworld.kernel import EffectRequest

    state, post = ingress
    world, store = state.world, state._durable_state
    if owner == "projection":
        world.kernel.projections.publish_observation(
            consumer_id="consumer:test", actor_id="actor:test", topic="notice",
            payload={"text": "ready"}, source_id="test", delay_sec=delay,
        )
    else:
        world.kernel.outbox.register_handler("test", lambda message: None)
        world.kernel.outbox.enqueue(EffectRequest(
            kind="notice", payload={"text": "ready"}, destination="test",
            not_before_sec=7 + delay, effect_id="delayed-notice",
        ))
    state._save()
    before = store.journal.head_sequence
    commit = world.kernel.event_store.position
    assert native_settle(post, 60)["relative_ns"] == delay * NS
    assert world.kernel.event_store.position == commit
    assert store.journal.head_sequence == before + 1
    assert store.native_world_sec == 7 + delay
    saved = store.snapshot()["kernel"]
    if owner == "projection":
        assert not saved["projections"]["pending"]
        assert len(saved["projections"]["inboxes"]["consumer:test"]) == 1
    else:
        assert saved["outbox"]["messages"][0]["status"] == "delivered"
    assert native_settle(post, 60)["relative_ns"] == delay * NS
    assert store.journal.head_sequence == before + 1


@pytest.mark.parametrize("save_fails", [False, True])
def test_ingress_never_outpaces_recoverable_world_cut(
    ingress, tmp_path, monkeypatch, save_fails
):
    state, post = ingress
    world, store = state.world, state._durable_state
    entered, release = Event(), Event()
    append = store.journal.append

    def delayed_append(**kwargs):
        entered.set()
        assert release.wait(5)
        if save_fails:
            raise OSError("disk unavailable before append")
        return append(**kwargs)

    monkeypatch.setattr(store.journal, "append", delayed_append)

    def advance_and_save():
        with state.coordinator.lifecycle("native:settle-and-save"):
            NativeWorldTime(state.coordinator).settle(
                "run", request_sequence=1, minimum_ns=0, relative_ns=30 * NS
            )
            store.save(world)

    with ThreadPoolExecutor(max_workers=1) as pool:
        saving = pool.submit(advance_and_save)
        try:
            assert entered.wait(3)
            assert world.native_clock["relative_ns"] == 30 * NS
            assert world.clock.seconds() == 37
            assert store.native_world_sec == 7
            assert post([observation(world)]) == (
                200,
                {"accepted": 1, "high_water_sequence": 1, "deferred": 0},
            )
            assert post([observation(world, "future", second=37)])[1]["deferred"] == 1
        finally:
            release.set()
        if save_fails:
            with pytest.raises(OSError, match="disk unavailable"):
                saving.result(timeout=3)
        else:
            saving.result(timeout=3)
            assert store.native_world_sec == 37
            assert post([observation(world, "future", second=37)]) == (
                200,
                {"accepted": 1, "high_water_sequence": 2, "deferred": 0},
            )

    # Reopen the actual World journal, then bind the independently durable
    # trajectory journal. Neither its source times nor ingestion times can lie
    # ahead of that recovered World, even if saving the next cut failed.
    store.close()
    state._durable_state, saved = WorldStateStore.open(tmp_path / "state")
    restored = World(seed=7)
    restored.register_system(CommunicationSystem(restored.ctx))
    runtime = restored.attach_actor_runtime(ActorRuntime(restored.ctx))
    restored.restore(saved)
    runtime.bind_trajectory_journal(tmp_path / "actor-trajectory.jsonl")
    assert restored.clock.seconds() == (7 if save_fails else 37)
    assert state._durable_state.native_world_sec == restored.clock.seconds()
    assert (
        runtime.trajectory.all_events() == world.actor_runtime.trajectory.all_events()
    )


def test_concurrent_duplicate_ingress_is_exactly_once_and_recovers(ingress, tmp_path):
    state, post = ingress
    event = observation(state.world)
    together = Barrier(4)

    def append():
        together.wait(timeout=3)
        return post([event])

    with state.coordinator.lifecycle("busy_actor"):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: append(), range(4)))
    assert all(status == 200 for status, _ in results)
    assert sum(result["accepted"] for _, result in results) == 1
    assert all(result["high_water_sequence"] == 1 for _, result in results)
    status, rejected = post([{**event, "data": {"different": True}}])
    assert status == 400 and "conflicts" in rejected["error"]
    restored = ActorRuntime(state.world.ctx)
    restored.bind_trajectory_journal(tmp_path / "actor-trajectory.jsonl")
    assert (
        restored.trajectory.all_events()
        == state.world.actor_runtime.trajectory.all_events()
    )
    assert restored.trajectory.metadata() == {
        "event_count": 1,
        "high_water_sequence": 1,
    }


def test_faulted_world_rejects_ingress_without_reassigning_fault(ingress):
    state, post = ingress
    world = state.world
    world.kernel.mark_fault(
        "persistence_failure", "world_state_save", message="disk failed"
    )
    fault = world.kernel.fault
    with state.coordinator.lifecycle("faulted_lifecycle"):
        status, rejected = post([observation(world)])
    assert status == 500
    assert fault["incident_id"] in rejected["error"]
    assert world.kernel.fault == fault
    assert world.actor_runtime.trajectory.count == 0
    state.sync.assert_not_called()
    state._save.assert_not_called()


@pytest.mark.parametrize("ingress", [False], indirect=True)
def test_preview_ingress_keeps_its_serialized_lifecycle(ingress, monkeypatch):
    state, post = ingress
    waiting = Event()
    original = state.coordinator.lifecycle

    def lifecycle(operation):
        if operation == "http:privileged:post":
            waiting.set()
        return original(operation)

    monkeypatch.setattr(state.coordinator, "lifecycle", lifecycle)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with state.coordinator.lifecycle("preview_business"):
            pending = pool.submit(post, [observation(state.world)])
            assert waiting.wait(1)
            assert not pending.done()
            state.sync.assert_not_called()
        assert pending.result(timeout=3) == (
            200,
            {"accepted": 1, "high_water_sequence": 1, "deferred": 0},
        )
    state.sync.assert_called_once()
