"""Owner commits, native input receipts, and current-only Actor recovery."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifeworld.actors.messages import UserMessageError
from lifeworld.server import http_api
from tests.test_principal_package_actions import (
    build,
    fire_personal_trigger,
    personal_trigger,
)


def emitted():
    world, package, runtime = build(trigger=personal_trigger("world_time"))
    fire_personal_trigger(world, runtime, "world_time")
    return world, package, runtime


RECEIPT = {
    "session_id": "native-session-1",
    "native_message_id": "native-input-1",
    "status": "native_accepted",
}


def test_native_acceptance_survives_complete_owner_restore_without_resending():
    world, _, runtime = emitted()
    message = runtime.pending_messages()[0]
    runtime.accept_user_message(message["message_id"], RECEIPT)
    accepted_at = world.clock.seconds()
    snapshot = world.snapshot()
    other, _, resumed = build(trigger=personal_trigger("world_time"))
    other.restore(snapshot)
    assert resumed.snapshot() == runtime.snapshot()
    assert resumed.pending_messages() == []
    other.clock.skip(10)
    assert resumed.accept_user_message(message["message_id"], RECEIPT) == RECEIPT
    assert resumed.message_outbox[0]["accepted_world_sec"] == accepted_at
    with pytest.raises(UserMessageError) as conflict:
        resumed.accept_user_message(
            message["message_id"], {**RECEIPT, "native_message_id": "other"}
        )
    assert conflict.value.status == 409


@pytest.mark.parametrize(
    "receipt",
    [
        {},
        {**RECEIPT, "status": "delivered"},
        {**RECEIPT, "model_read": True},
        {**RECEIPT, "session_id": ""},
        {**RECEIPT, "native_message_id": 12},
    ],
)
def test_native_acceptance_rejects_unproven_receipts_without_mutation(receipt):
    _, _, runtime = emitted()
    before = runtime.snapshot()
    with pytest.raises(UserMessageError):
        runtime.accept_user_message(
            runtime.pending_messages()[0]["message_id"], receipt
        )
    assert runtime.snapshot() == before


def corrupt_snapshot(state, case):
    if case == "missing":
        del state["message_sequence"]
    elif case == "extra":
        state["trajectory"] = []
    elif case == "counter":
        state["audit_sequence"] = True
    elif case == "registry":
        state["host"] = {}
    elif case == "old_key":
        key = next(iter(state["host"]))
        state["host"][key.replace("|", ":")] = state["host"].pop(key)
    elif case == "timer":
        next(iter(state["host"].values()))["pending_timer_for_sec"] = 999
    elif case == "route":
        state["consumer_ids"] = {}
    elif case == "outbox":
        state["message_outbox"][0]["text"] = "invented message"
    elif case == "early_accept":
        row = state["message_outbox"][0]
        row.update(
            status="native_accepted", native_receipt=RECEIPT, accepted_world_sec=0
        )
    elif case == "unbacked_revision":
        state["constraint_revisions"].append({"interaction_id": "absent"})


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "extra",
        "counter",
        "registry",
        "old_key",
        "timer",
        "route",
        "outbox",
        "early_accept",
        "unbacked_revision",
    ],
)
def test_actor_restore_rejects_corruption_before_publishing_any_owner_state(case):
    _, _, runtime = emitted()
    before = runtime.snapshot()
    candidate = deepcopy(before)
    corrupt_snapshot(candidate, case)
    with pytest.raises(ValueError):
        runtime.restore(candidate)
    assert runtime.snapshot() == before


def test_http_native_acceptance_and_removed_protocol(tmp_path, monkeypatch):
    from lifeworld.core.world_state_store import WorldStateStore
    from tests.test_user_channel_http import state_for, user_channel

    world, _, runtime = emitted()
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    try:
        with user_channel(monkeypatch, state_for(world, store)) as request:
            status, response = request("/user_messages?after_sequence=0")
            assert status == 200 and set(response) == {"messages", "world_time"}
            message = response["messages"][0]
            assert request(
                "/user_messages/accept",
                {"message_id": message["message_id"], "receipt": RECEIPT},
            )[1] == {
                "accepted": True,
                "message_id": message["message_id"],
                "receipt": RECEIPT,
            }
            assert runtime.pending_messages() == []
            assert store.pending_user_messages(0)["messages"] == []
            assert request("/actor-messages")[0] == 404
            assert request("/actor-messages/ack", {})[0] == 404
    finally:
        store.close()


@pytest.mark.parametrize("path", ["/user_messages", "/user_messages/accept"])
def test_native_user_channel_is_not_an_application_surface(monkeypatch, path):
    monkeypatch.setattr(
        http_api, "_get_state", lambda: SimpleNamespace(sync=Mock(), domain_apps={})
    )
    monkeypatch.setattr(
        "lifeworld.gui.static_client.serve_client_api", lambda *_args: False
    )
    monkeypatch.setattr(
        "lifeworld.gui.client_sessions.serve_desktop_api", lambda *_args: False
    )
    handler = object.__new__(http_api.PublicHandler)
    handler.path, handler.headers = path, {}
    handler._404, handler._json = Mock(), Mock()
    handler.do_GET()
    handler._404.assert_called_once()
    handler._json.assert_not_called()
