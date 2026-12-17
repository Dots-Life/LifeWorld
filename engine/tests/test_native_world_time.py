"""Actual World boundaries and retries behind the native provider's private port."""

from copy import deepcopy
import json
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.request import Request, urlopen

import pytest

from lifeworld.core.native_time import NS, NativeTimeError, NativeWorldTime
from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from lifeworld.core.world import World
from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.domain.communication import CommunicationSystem
from lifeworld.kernel import CommandEnvelope
from lifeworld.server import http_api


def scene():
    world = World(seed=918)
    world.register_system(CommunicationSystem(world.ctx))
    coordinator = WorldRuntimeCoordinator(world)
    return world, coordinator, NativeWorldTime(coordinator)


def mail(world, *, delay=180, identity="mail-1"):
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "communication.message.send",
                {
                    "message_id": identity,
                    "recipient_ref": "user",
                    "body": "A reply",
                    "delivery_delay_sec": delay,
                },
                actor_ref="clerk",
                source="app:mail",
                aggregate_ref="message:" + identity,
            ),
        )
    )
    assert result.ok


def test_world_event_caps_requested_600_without_claiming_guest_wakeup():
    world, _, port = scene()
    mail(world)
    bound = port.bind("run-1")
    assert bound["next_event_ns"] == 180 * NS
    first = port.settle("run-1", request_sequence=1, minimum_ns=0, relative_ns=600 * NS)
    assert first["relative_ns"] == 180 * NS
    assert world.clock.seconds() == 180
    assert world.get_system("communication").messages["mail-1"]["status"] == "delivered"
    before = world.snapshot()
    assert (
        port.settle("run-1", request_sequence=1, minimum_ns=0, relative_ns=600 * NS)
        == first
    )
    assert world.snapshot() == before
    second = port.settle(
        "run-1", request_sequence=2, minimum_ns=180 * NS, relative_ns=600 * NS
    )
    assert second["relative_ns"] == 600 * NS
    assert world.clock.seconds() == 600


def test_late_app_commit_invalidates_state_before_next_grant():
    world, _, port = scene()
    assert port.bind("run")["next_event_ns"] is None
    mail(world)
    # The caller still has the old 'no World event' observation. The new
    # commit has current-moment work and cannot be crossed by a 600s request.
    current = port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=600 * NS)
    assert current["relative_ns"] == 0
    assert current["next_event_ns"] == 180 * NS
    first = port.settle("run", request_sequence=2, minimum_ns=0, relative_ns=600 * NS)
    assert first["relative_ns"] == 180 * NS


def test_events_commit_in_order_at_their_own_clock_before_timer_endpoint():
    world, _, port = scene()
    observed = []
    world.bus.subscribe(
        "CommunicationMessageDelivered",
        lambda event: observed.append((event.at_sec, world.clock.seconds())),
        subscriber_name="communication",
    )
    mail(world, delay=180, identity="first")
    mail(world, delay=360, identity="second")
    current = port.bind("run")
    for expected in (180, 360, 600):
        current = port.settle(
            "run",
            request_sequence=current["request_sequence"] + 1,
            minimum_ns=current["relative_ns"],
            relative_ns=600 * NS,
        )
        assert current["relative_ns"] == expected * NS
        assert observed == [(t, t) for t in (180, 360) if t <= expected]
        assert world.clock.seconds() == expected


def test_subsecond_native_progress_cannot_be_rewound_or_skip_business_seconds():
    world, _, port = scene()
    port.bind("run")
    # Native has executed to 0.48s, within the same integer World second.
    mail(world)
    actual = port.settle(
        "run", request_sequence=1, minimum_ns=480_000_000, relative_ns=600 * NS
    )
    assert actual["relative_ns"] == 480_000_000
    assert actual["next_event_ns"] == 180 * NS
    assert world.clock.seconds() == 0
    before = world.snapshot()
    assert (
        port.settle(
            "run", request_sequence=1, minimum_ns=480_000_000, relative_ns=600 * NS
        )
        == actual
    )
    with pytest.raises(NativeTimeError):
        port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=600 * NS)
    with pytest.raises(NativeTimeError, match="uncommitted World seconds"):
        port.settle("run", request_sequence=2, minimum_ns=2 * NS, relative_ns=600 * NS)
    assert world.snapshot() == before


def test_native_state_is_read_only_and_fractional_time_is_retained():
    world, coordinator, port = scene()
    port.bind("run")
    out = port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=125_000_000)
    assert out["relative_ns"] == 125_000_000 and world.clock.seconds() == 0
    before = world.snapshot()
    assert port.state("run") == out
    assert world.snapshot() == before
    with pytest.raises(RuntimeError, match="only source"):
        coordinator.advance_by(1)


@pytest.mark.parametrize(
    "sequence,bound", [(0, 1), (True, 1), (2, 1), (1, -1), (1, 1.5), (1, True)]
)
def test_native_sequence_and_bound_reject_before_writes(sequence, bound):
    world, _, port = scene()
    port.bind("run")
    before = world.snapshot()
    with pytest.raises(NativeTimeError):
        port.settle("run", request_sequence=sequence, minimum_ns=0, relative_ns=bound)
    assert world.snapshot() == before


def test_binding_cannot_be_replaced_and_retry_identity_cannot_change():
    world, _, port = scene()
    port.bind("run")
    port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=NS)
    before = world.snapshot()
    for call in (
        lambda: port.bind("other"),
        lambda: port.state("other"),
        lambda: port.settle(
            "run", request_sequence=1, minimum_ns=0, relative_ns=2 * NS
        ),
        lambda: port.settle("run", request_sequence=2, minimum_ns=0, relative_ns=0),
    ):
        with pytest.raises(NativeTimeError):
            call()
        assert world.snapshot() == before


def test_clock_binding_and_last_cut_survive_complete_durability(tmp_path):
    world, _, port = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    port.bind("run")
    expected = port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=NS + 12)
    store.save(world)
    store.close()
    reopened, saved = WorldStateStore.open(tmp_path / "state")
    other, _, resumed = scene()
    other.restore(saved)
    assert resumed.bind("run") == expected
    assert (
        resumed.settle("run", request_sequence=1, minimum_ns=0, relative_ns=NS + 12)
        == expected
    )
    bad = deepcopy(saved)
    bad["native_clock"]["relative_ns"] = 5 * NS
    with pytest.raises(NativeTimeError):
        other.restore(bad)
    assert other.clock.seconds() == 1
    reopened.close()


def test_http_native_clock_only_settlement_defers_world_save(tmp_path):
    """The HTTP lifecycle skips fsync until a semantic or terminal cut."""
    world, coordinator, port = scene()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    port.bind("run")
    from lifeworld.server.http_api import EngineState

    state = EngineState.__new__(EngineState)
    state.world = world
    state.coordinator = coordinator
    state._durable_state = store
    state._last_saved_actor_revision = store.saved_actor_revision
    state.state_path = tmp_path / "state"
    state.preview_enabled = False
    state.notif_dir = str(tmp_path / "notifications")
    state.persona_id = "user"
    before = store.journal.head_sequence
    port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=60 * NS)
    state._save(skip_clock_only=True)
    assert store.journal.head_sequence == before
    assert state._save_native_ingress_cut()
    assert store.snapshot()["world_sec"] == 60
    state.persisted_snapshot()
    assert store.snapshot()["world_sec"] == 60
    store.close()


def test_native_ingress_cut_does_not_wait_for_busy_business_lock(tmp_path):
    """Trajectory ingress must use the last fsynced cut during Actor work."""
    from concurrent.futures import ThreadPoolExecutor
    from lifeworld.server.http_api import EngineState

    world, coordinator, port = scene()
    port.bind("run")
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=60 * NS)
    state = EngineState.__new__(EngineState)
    state.world = world
    state.coordinator = coordinator
    state._durable_state = store
    state.state_path = tmp_path / "state"
    state.preview_enabled = False
    state.notif_dir = str(tmp_path / "notifications")
    state.persona_id = "user"

    with ThreadPoolExecutor(max_workers=1) as pool:
        with coordinator.lifecycle("actor:inference"):
            result = pool.submit(state._save_native_ingress_cut).result(timeout=2)
            assert result is False
            assert store.native_world_sec == 0

    assert state._save_native_ingress_cut() is True
    assert store.native_world_sec == 60
    store.close()


@pytest.mark.parametrize("save_on", ["native_cut", "terminal_export"])
def test_actor_acceptance_is_saved_without_new_commit_or_clock(tmp_path, save_on):
    from tests.test_actor_owner_recovery import RECEIPT, emitted

    world, _, runtime = emitted()
    world.register_system(CommunicationSystem(world.ctx))
    coordinator = WorldRuntimeCoordinator(world)
    NativeWorldTime(coordinator).bind("run")
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = http_api.EngineState.__new__(http_api.EngineState)
    state.world = world
    state.coordinator = coordinator
    state._durable_state = store
    state.state_path = tmp_path / "state"
    state.preview_enabled = False
    state.notif_dir = str(tmp_path / "notifications")
    state.persona_id = "resident"
    message = runtime.pending_messages()[0]
    try:
        with coordinator.lifecycle("actor:accept"):
            runtime.accept_user_message(message["message_id"], RECEIPT)
            assert world.kernel.event_store.position == store.cursor
            assert not store.needs_clock_save(world)
            assert store.needs_semantic_save(world)
            if save_on == "native_cut":
                state._save(skip_clock_only=True)
            else:
                state.persisted_snapshot()
        assert not store.needs_semantic_save(world)
        assert store.pending_user_messages(0)["messages"] == []
        saved = store.snapshot()
        store.close()
        store, recovered = WorldStateStore.open(tmp_path / "state")
        assert recovered == saved
        assert recovered["actors"]["message_outbox"][0]["native_receipt"] == RECEIPT
    finally:
        store.close()


def test_repeated_native_empty_settlement_does_not_revisit_current_moment(monkeypatch):
    world, _, port = scene()
    port.bind("run")
    calls = []
    original = world.settle_until

    def record(target, **kwargs):
        calls.append(kwargs.get("revisit_current", True))
        return original(target, **kwargs)

    monkeypatch.setattr(world, "settle_until", record)
    port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=NS)
    port.settle("run", request_sequence=2, minimum_ns=NS, relative_ns=2 * NS)
    assert calls == [False, False]


def test_settle_current_does_not_consume_a_future_timer():
    world, _, port = scene()
    mail(world)
    expected = port.bind("run")
    port.settle_current()
    assert port.state("run") == expected
    assert world.clock.seconds() == 0


def test_wall_preview_explicitly_transfers_to_one_native_clock():
    from lifeworld.core.clock import MODE_FROZEN, MODE_WALL

    world, _, port = scene()
    wall = [0.0]
    world.clock._monotonic = lambda: wall[0]
    world.clock.resume_wall()
    assert world.clock.mode == MODE_WALL
    wall[0] = 7.0
    initial = port.bind("run")
    assert world.clock.seconds() == 7
    assert world.clock.mode == MODE_FROZEN
    wall[0] = 1000.0
    assert port.state("run") == initial
    assert world.clock.seconds() == 7


def test_pending_actor_finishes_inside_cut_before_native_state_is_observable():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from tests.test_principal_package_actions import build, personal_trigger

    world, _, runtime = build(trigger=personal_trigger("world_time"))
    coordinator = WorldRuntimeCoordinator(world)
    port = NativeWorldTime(coordinator)
    port.bind("run")
    entered, release = Event(), Event()
    model = runtime.model
    original = model.run_turn

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    model.run_turn = blocked
    with ThreadPoolExecutor(max_workers=2) as pool:
        settlement = pool.submit(
            port.settle, "run", request_sequence=1, minimum_ns=0, relative_ns=600 * NS
        )
        try:
            assert entered.wait(3)
            state = pool.submit(port.state, "run")
            assert not state.done()
        finally:
            release.set()
        actual = settlement.result(timeout=3)
        assert actual["relative_ns"] == NS
        assert state.result(timeout=3) == actual
    assert len(runtime.pending_messages()) == 1


def test_private_http_native_round_trip_and_retired_advance(monkeypatch):
    world, coordinator, _ = scene()
    state = SimpleNamespace(
        world=world, coordinator=coordinator, _save=Mock(), sync=Mock()
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    server = http_api.CoordinatedThreadingHTTPServer(
        ("127.0.0.1", 0),
        http_api.PrivilegedHandler,
        state,
        coordinate_requests=False,
    )
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()

    def request(path, data):
        with urlopen(
            Request(
                f"http://127.0.0.1:{server.server_port}" + path,
                data=json.dumps(data).encode(),
                headers={"Content-Type": "application/json"},
            ),
            timeout=3,
        ) as response:
            return json.load(response)

    try:
        initial = request("/native-time/bind", {"run_id": "run"})
        assert set(initial) == {
            "run_id",
            "epoch_ns",
            "relative_ns",
            "request_sequence",
            "resolution_ns",
            "next_event_ns",
        }
        assert request("/native-time/state", {"run_id": "run"}) == initial
        result = request(
            "/native-time/settle",
            {
                "run_id": "run",
                "request_sequence": 1,
                "minimum_ns": 0,
                "relative_ns": 125_000_000,
            },
        )
        assert result["relative_ns"] == 125_000_000
        assert state._save.call_count == 2
        from urllib.error import HTTPError

        with pytest.raises(HTTPError) as error:
            request("/advance", {"seconds": 10})
        assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
