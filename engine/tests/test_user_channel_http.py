"""Real HTTP user traffic while an Actor owns the serialized World gate."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import socket
from threading import Event, Thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from lifeworld.actors.model import ActorModelHTTPError
from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.server import http_api, long_response
from tests.test_principal_package_actions import (
    build,
    fire_personal_trigger,
    personal_trigger,
)

RECEIPT = {
    "session_id": "session",
    "native_message_id": "native-input",
    "status": "native_accepted",
}


@contextmanager
def user_channel(monkeypatch, state):
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    monkeypatch.setattr(long_response, "HEARTBEAT_SECONDS", 0.01)
    server = http_api.CoordinatedThreadingHTTPServer(
        ("127.0.0.1", 0),
        http_api.PrivilegedHandler,
        state,
        coordinate_requests=False,
    )
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()

    def request(path, body=None, *, timeout=2):
        req = Request(
            f"http://127.0.0.1:{server.server_port}" + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            response = urlopen(req, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    request.port = server.server_port
    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        assert not thread.is_alive()


def state_for(world, store):
    return SimpleNamespace(
        world=world,
        persona_id="resident",
        coordinator=WorldRuntimeCoordinator(world),
        _durable_state=store,
        sync=lambda: None,
        _save=lambda: store.save(world),
        _note_call=lambda _name: None,
    )


def test_slow_actor_does_not_block_outbox_and_acceptance_waits_without_repeating(
    tmp_path, monkeypatch
):
    world, _, runtime = build(action=False, trigger=personal_trigger("world_time"))
    fire_personal_trigger(world, runtime, "world_time")
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    message = runtime.pending_messages()[0]
    entered, release = Event(), Event()
    complete = runtime.model.run_turn

    def slow_model(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return complete(*args, **kwargs)

    monkeypatch.setattr(runtime.model, "run_turn", slow_model)
    try:
        with user_channel(monkeypatch, state) as request, ThreadPoolExecutor(2) as pool:
            answer = pool.submit(
                request,
                "/ask_user",
                {"message": "确认", "request_id": "ask-1"},
                timeout=0.1,
            )
            try:
                assert entered.wait(2)
                # No World lifecycle acquisition, clock synchronization, or live
                # partially committed state is needed by the notification reader.
                assert request("/user_messages", timeout=0.1)[1]["messages"] == [
                    message
                ]
                accepted = pool.submit(
                    request,
                    "/user_messages/accept",
                    {"message_id": message["message_id"], "receipt": RECEIPT},
                    timeout=0.1,
                )
                time.sleep(
                    0.3
                )  # Three complete client idle deadlines, with heartbeats.
                assert not answer.done() and not accepted.done()
            finally:
                release.set()
            assert answer.result(2)[1]["reply"] == "我已确认这次安排。"
            assert accepted.result(2)[1]["receipt"] == RECEIPT
            assert request("/user_messages")[1]["messages"] == []
            assert (
                request("/ask_user", {"message": "确认", "request_id": "ask-1"})[1][
                    "asked_count"
                ]
                == 1
            )
            assert len(runtime.model.calls) == 2  # Initial proactive message + one ask.
    finally:
        store.close()
    reopened, recovered = WorldStateStore.open(tmp_path / "state")
    try:
        assert reopened.pending_user_messages(0)["messages"] == []
        assert recovered["actors"]["message_outbox"][0]["native_receipt"] == RECEIPT
    finally:
        reopened.close()


def test_async_question_returns_before_actor_and_later_reaches_outbox(
    tmp_path, monkeypatch
):
    world, _, runtime = build(action=False)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)

    def sync_without_waiting_for_actor():
        assert not runtime.has_pending_inference(), (
            "asynchronous question must not settle a prior Actor inference"
        )

    state.sync = sync_without_waiting_for_actor
    entered, release = Event(), Event()
    complete = runtime.model.run_turn

    def slow_model(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return complete(*args, **kwargs)

    monkeypatch.setattr(runtime.model, "run_turn", slow_model)
    body = {"message": "请确认使用哪个账户。", "request_id": "async-question-1"}
    try:
        with user_channel(monkeypatch, state) as request:
            started = time.monotonic()
            status, pending = request("/ask_user_async", body, timeout=2)
            assert status == 200
            assert time.monotonic() - started < 1
            assert pending.get("status") == "PENDING", pending
            assert pending["question_id"] == "async-question-1"
            assert entered.wait(2)
            assert runtime.questions["async-question-1"]["state"] == "PENDING"
            assert (
                store.snapshot()["actors"]["questions"]["async-question-1"]["state"]
                == "PENDING"
            )
            assert request("/user_messages")[1]["messages"] == []

            release.set()
            with state.coordinator.lifecycle("test:finish-question"):
                runtime._finish_actor_queue(runtime.registry.registrations()[0].key)
                store.save(world)

            message = request("/user_messages")[1]["messages"][0]
            assert message["question_id"] == "async-question-1"
            assert message["text"] == "我已确认这次安排。"
            assert runtime.questions["async-question-1"]["state"] == "ANSWERED"
    finally:
        release.set()
        store.close()


def test_consecutive_async_questions_do_not_wait_for_prior_actor(tmp_path, monkeypatch):
    world, _, runtime = build(action=False)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)

    def sync_without_waiting_for_actor():
        assert not runtime.has_pending_inference(), (
            "asynchronous question must not settle a prior Actor inference"
        )

    state.sync = sync_without_waiting_for_actor
    entered, release = Event(), Event()
    complete = runtime.model.run_turn

    def slow_model(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return complete(*args, **kwargs)

    monkeypatch.setattr(runtime.model, "run_turn", slow_model)
    try:
        with user_channel(monkeypatch, state) as request:
            started = time.monotonic()
            status, first = request(
                "/ask_user_async",
                {"message": "第一个问题", "request_id": "async-question-1"},
                timeout=2,
            )
            assert status == 200 and first["status"] == "PENDING"
            assert entered.wait(2)

            for index in (2, 3):
                status, pending = request(
                    "/ask_user_async",
                    {
                        "message": f"第 {index} 个问题",
                        "request_id": f"async-question-{index}",
                    },
                    timeout=2,
                )
                assert status == 200 and pending["status"] == "PENDING"

            assert time.monotonic() - started < 1
    finally:
        release.set()
        store.close()


def test_phase_delivery_returns_an_immediate_user_simulator_reply(
    tmp_path, monkeypatch
):
    world, _, _ = build(action=False)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    try:
        with user_channel(monkeypatch, state) as request:
            status, result = request(
                "/phase_delivery",
                {
                    "message": "The application was submitted.",
                    "request_id": "native-session:phase-1",
                },
            )
            assert status == 200, result
            assert result == {"reply": "我已确认这次安排。", "asked_count": 1}
    finally:
        store.close()


def test_phase_delivery_allows_the_user_simulator_to_stay_silent(tmp_path, monkeypatch):
    world, _, runtime = build(action=False)

    def silent_turn(request, execute):
        del execute
        return {
            "text": "",
            "turn_id": request["turn_id"],
            "session_id": "fixture",
        }

    monkeypatch.setattr(runtime.model, "run_turn", silent_turn)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    try:
        with user_channel(monkeypatch, state) as request:
            status, result = request(
                "/phase_delivery",
                {
                    "message": "The application was submitted.",
                    "request_id": "native-session:phase-silent",
                },
            )
            assert status == 200, result
            assert result["reply"] == ""
            assert result["asked_count"] == 1
    finally:
        store.close()


@pytest.mark.parametrize("fails", [False, True])
def test_outbox_publication_cannot_pass_an_unfinished_or_failed_save(
    tmp_path, monkeypatch, fails
):
    world, _, runtime = build(action=False, trigger=personal_trigger("world_time"))
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    old_time = world.clock.iso()
    entered, release = Event(), Event()
    append = store.journal.append

    def blocked_append(**kwargs):
        entered.set()
        assert release.wait(5)
        if fails:
            raise OSError("fixture disk failure")
        return append(**kwargs)

    monkeypatch.setattr(store.journal, "append", blocked_append)

    def publish():
        with state.coordinator.lifecycle("publish"):
            world.clock.skip(10)
            fire_personal_trigger(world, runtime, "world_time")
            store.save(world)

    try:
        with user_channel(monkeypatch, state) as request, ThreadPoolExecutor(1) as pool:
            saving = pool.submit(publish)
            try:
                assert entered.wait(2)
                assert runtime.pending_messages()
                assert request("/user_messages")[1] == {
                    "messages": [],
                    "world_time": old_time,
                }
            finally:
                release.set()
            if fails:
                with pytest.raises(OSError):
                    saving.result(2)
                assert request("/user_messages")[0] == 500
            else:
                saving.result(2)
                assert (
                    request("/user_messages")[1]["messages"]
                    == runtime.pending_messages()
                )
    finally:
        store.close()


@pytest.mark.parametrize("query", ["-1", "01", "", "false", "1&after_sequence=2"])
def test_outbox_cursor_is_strict(tmp_path, monkeypatch, query):
    world, _, _ = build()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    try:
        with user_channel(monkeypatch, state_for(world, store)) as request:
            status, result = request("/user_messages?after_sequence=" + query)
            assert status == 400 and result["code"] == "native_user_message_invalid"
    finally:
        store.close()


def test_streamed_actor_fault_keeps_model_ownership(tmp_path, monkeypatch):
    world, _, runtime = build()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())

    def fail(*args, **kwargs):
        raise ActorModelHTTPError("model unavailable")

    monkeypatch.setattr(runtime.model, "run_turn", fail)
    try:
        with user_channel(monkeypatch, state_for(world, store)) as request:
            status, result = request(
                "/ask_user", {"message": "确认", "request_id": "ask-1"}
            )
            assert status == 200  # Streaming headers precede the completed operation.
            assert (
                result["failure"] == ActorModelHTTPError("model unavailable").failure()
            )
            assert store.snapshot()["actors"]["dialogue_receipts"] == {}
    finally:
        store.close()


@pytest.mark.parametrize("path", ["/ask_user", "/user_messages/accept"])
def test_invalid_json_rejected_before_stream_or_world_mutation(
    tmp_path, monkeypatch, path
):
    world, _, runtime = build()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    try:
        with user_channel(monkeypatch, state_for(world, store)) as request:
            req = Request(f"http://127.0.0.1:{request.port}" + path, data=b"{invalid")
            with pytest.raises(HTTPError) as caught:
                urlopen(req, timeout=2)
            with caught.value as response:
                assert response.code == 400
                assert json.load(response)["code"] == "user_operation_invalid"
            assert not runtime.model.calls
    finally:
        store.close()


def test_disconnected_ask_commits_once_and_replays_original_reply(
    tmp_path, monkeypatch
):
    world, package, runtime = build()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    entered, release, saved = Event(), Event(), Event()
    complete = runtime.model.run_turn

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return complete(*args, **kwargs)

    monkeypatch.setattr(runtime.model, "run_turn", slow)

    def save():
        store.save(world)
        saved.set()

    state._save = save
    body = {"message": "确认", "request_id": "ask-1"}
    try:
        with user_channel(monkeypatch, state) as request:
            payload = json.dumps(body).encode()
            sock = socket.create_connection(("127.0.0.1", request.port), timeout=2)
            sock.sendall(
                b"POST /ask_user HTTP/1.1\r\nHost: localhost\r\nContent-Length: "
                + str(len(payload)).encode()
                + b"\r\n\r\n"
                + payload
            )
            try:
                assert entered.wait(2)
                assert sock.recv(4096).startswith(b"HTTP/1.1 200")
            finally:
                sock.close()
                release.set()
            assert saved.wait(2)
            assert request("/ask_user", body)[1] == {
                "reply": "我已确认这次安排。",
                "asked_count": 1,
            }
            assert len(runtime.model.calls) == 1
            assert len(package.state["records"]["responses"]) == 1
    finally:
        store.close()
