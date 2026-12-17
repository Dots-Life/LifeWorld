"""Production Actor journals and native cuts, without an evaluated agent."""

import pytest

from lifeworld.actors.messages import UserMessageError
from lifeworld.core.native_time import NS, NativeWorldTime
from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from lifeworld.core.world_state_store import WorldStateStore
from tests.test_principal_package_actions import (
    build,
    personal_trigger,
    fire_personal_trigger,
)


def ready_reply(*, delay=10, expiry=None, proactive=False, released=True):
    """An answered native question. ``released`` models the native tool's
    window ending without delivery, after which the answer is a message."""
    world, _, runtime = build(
        action=False,
        reply_delay_sec=delay,
        expires_after_sec=expiry,
        trigger=personal_trigger("world_event") if proactive else None,
    )
    runtime.ask_async("resident", "Confirm?", request_id="session:question")
    runtime._finish_actor_queue(runtime.registry.registrations()[0].key)
    if released:
        runtime.release_question("session:question")
    return world, runtime


def test_retry_cannot_reveal_a_future_answer_or_repeat_inference():
    world, runtime = ready_reply()
    for _ in range(2):
        receipt = runtime.ask_async(
            "resident", "Confirm?", request_id="session:question"
        )
        runtime.release_question("session:question")
        assert receipt["status"] == "PENDING"
        assert receipt["reply"] is None  # never revealed before its World time
        assert runtime.pending_messages() == []
    assert len(runtime.model.calls) == 1
    world.settle_until(10)
    receipt = runtime.ask_async("resident", "Confirm?", request_id="session:question")
    assert receipt["status"] == "ANSWERED"
    assert receipt["reply"] == runtime.pending_messages()[0]["text"]
    assert len(runtime.model.calls) == 1


def test_native_cut_cannot_skip_a_delayed_reply_and_restore_preserves_deadline(
    tmp_path,
):
    world, runtime = ready_reply()
    store = WorldStateStore.create(tmp_path / "store", world.snapshot())
    try:
        restored, _, actor = build(action=False, reply_delay_sec=10)
        restored.restore(store.snapshot())
        assert actor.next_wakeup_sec(0) == 10
        port = NativeWorldTime(WorldRuntimeCoordinator(restored))
        assert port.bind("run")["next_event_ns"] == 10 * NS
        cut = port.settle("run", request_sequence=1, minimum_ns=0, relative_ns=100 * NS)
        assert cut["relative_ns"] == 10 * NS
        assert port.last_settlement_requires_save
        assert len(actor.pending_messages()) == 1
        store.save(restored)
        assert len(store.pending_user_messages(0)["messages"]) == 1
        assert actor.model.calls == []
    finally:
        store.close()


@pytest.mark.parametrize("delay", [10, 20])
def test_reply_due_after_the_window_is_still_delivered_as_a_message(delay):
    """v3.6 I-21: the window only governs the tool result, never the reply."""
    world, runtime = ready_reply(delay=delay, expiry=10)
    world.settle_until(100)
    question = runtime.questions["session:question"]
    assert question["state"] == "ANSWERED"
    assert [row["text"] for row in runtime.pending_messages()] == [
        question["reply_text"]
    ]
    saved = world.snapshot()
    other, _, restored = build(
        action=False, reply_delay_sec=delay, expires_after_sec=10
    )
    other.restore(saved)
    assert len(restored.pending_messages()) == 1


def test_tool_delivered_answer_is_never_sent_again():
    world, runtime = ready_reply(delay=0)
    response = runtime.deliver_question_answer("session:question")
    assert response["status"] == "ANSWERED" and response["reply"]
    assert runtime.pending_messages() == []
    assert runtime.message_outbox[0]["status"] == "tool_delivered"
    assert runtime.deliver_question_answer("session:question") == response
    saved = world.snapshot()
    other, _, restored = build(action=False, reply_delay_sec=0)
    other.restore(saved)
    assert restored.pending_messages() == []


def test_unanswered_question_expires_without_a_message():
    other_world, _, other = build(
        action=False, reply_probability=0.0, expires_after_sec=10
    )
    other.ask_async("resident", "Confirm?", request_id="session:quiet")
    other._finish_actor_queue(other.registry.registrations()[0].key)
    other_world.settle_until(20)
    assert other.question_status("session:quiet")["status"] in {"IGNORED", "EXPIRED"}
    assert other.question_status("session:quiet")["reply"] is None
    assert other.pending_messages() == []


def test_an_on_time_reply_remains_valid_after_question_deadline():
    world, runtime = ready_reply(delay=5, expiry=10)
    world.settle_until(20)
    assert runtime.questions["session:question"]["state"] == "ANSWERED"
    assert len(runtime.pending_messages()) == 1


def test_restore_rejects_question_deadline_corruption():
    from copy import deepcopy

    world, runtime = ready_reply(delay=20, expiry=10)
    world.settle_until(10)
    before = runtime.snapshot()
    candidate = deepcopy(before)
    candidate["message_outbox"][0]["deliver_after_sec"] += 1
    with pytest.raises(ValueError, match="question lifecycle"):
        runtime.restore(candidate)
    assert runtime.snapshot() == before


def test_native_receipt_cannot_accept_a_future_or_expired_message():
    world, runtime = ready_reply(delay=20, expiry=10)
    identity = runtime.message_outbox[0]["message_id"]
    receipt = {
        "session_id": "session",
        "native_message_id": "input",
        "status": "native_accepted",
    }
    with pytest.raises(UserMessageError):
        runtime.accept_user_message(identity, receipt)
    world.settle_until(10)
    with pytest.raises(UserMessageError):
        runtime.accept_user_message(identity, receipt)


def test_durable_outbox_keeps_earlier_delayed_reply_when_later_message_is_accepted(
    tmp_path,
):
    world, runtime = ready_reply(proactive=True)
    fire_personal_trigger(world, runtime, "world_event")
    late = runtime.pending_messages()[0]
    assert late["sequence"] == 2
    runtime.accept_user_message(
        late["message_id"],
        {
            "session_id": "session",
            "native_message_id": "input",
            "status": "native_accepted",
        },
    )
    world.settle_until(10)
    store = WorldStateStore.create(tmp_path / "store", world.snapshot())
    try:
        assert [
            row["sequence"] for row in store.pending_user_messages(0)["messages"]
        ] == [1]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_real_native_inbox_accepts_a_later_message_then_the_delayed_answer(
    tmp_path,
):
    import asyncio
    from types import SimpleNamespace
    from uuid import uuid4
    from harbor_cua.native_user_input import NativeUserInput

    world, actor = ready_reply(proactive=True)
    fire_personal_trigger(world, actor, "world_event")
    accepted_order = []

    async def source(cursor):
        return actor.pending_messages(cursor)

    async def submit(text, identity):
        inbox.observe_echo(identity, text)

    async def acknowledge(identity, receipt):
        actor.accept_user_message(identity, receipt)
        accepted_order.append(identity)
        if identity == "actor-message-1":
            world.settle_until(10)
        else:
            inbox.close()
        return True

    inbox = NativeUserInput(
        environment=SimpleNamespace(
            pending_user_messages=source, acknowledge_native_user_message=acknowledge
        ),
        session_id=str(uuid4()),
        submit=submit,
        path=tmp_path / "native-input.jsonl",
    )
    inbox.active.set()
    await asyncio.wait_for(inbox.run(), 5)
    assert accepted_order == ["actor-message-1", "actor-message-0"]
    assert inbox.cursor == 2
    assert all(row["status"] == "native_accepted" for row in actor.message_outbox)
    restored, _, other = build(
        action=False, reply_delay_sec=10, trigger=personal_trigger("world_event")
    )
    restored.restore(world.snapshot())
    assert other.pending_messages() == []


def test_request_identity_cannot_switch_to_a_synchronous_answer_channel():
    from lifeworld.actors.dialogue import DialogueRequestError

    _, runtime = ready_reply()
    with pytest.raises(DialogueRequestError):
        runtime.ask("resident", "Confirm?", request_id="session:question")
    world, _, runtime = build(action=False)
    runtime.ask("resident", "Confirm?", request_id="sync-question")
    with pytest.raises(DialogueRequestError):
        runtime.ask_async("resident", "Confirm?", request_id="sync-question")


def test_answer_within_the_tool_window_is_never_offered_as_a_message():
    """v3.6 I-21 (R203): the native tool and the message inbox both took the
    same answer; the inbox's acceptance then hit the tool_delivered row."""
    world, runtime = ready_reply(delay=0, released=False)
    message_id = runtime.message_outbox[0]["message_id"]
    assert runtime.question_status("session:question")["status"] == "ANSWERED"
    assert runtime.pending_messages() == []  # held for the waiting tool
    receipt = {
        "session_id": "native-session",
        "native_message_id": "native-1",
        "status": "native_accepted",
    }
    with pytest.raises(UserMessageError, match="not available"):
        runtime.accept_user_message(message_id, receipt)
    assert runtime.deliver_question_answer("session:question")["reply"]
    assert runtime.pending_messages() == []
    assert runtime.message_outbox[0]["status"] == "tool_delivered"


def test_released_question_answer_becomes_an_ordinary_message():
    world, runtime = ready_reply(delay=0, released=False)
    assert runtime.pending_messages() == []
    runtime.release_question("session:question")
    assert [row["question_id"] for row in runtime.pending_messages()] == [
        "session:question"
    ]
    runtime.release_question("session:question")  # idempotent


def test_a_hold_whose_tool_was_lost_expires_by_world_time():
    from lifeworld.actors.runtime import TOOL_HOLD_LIMIT_SEC

    world, runtime = ready_reply(delay=0, released=False)
    assert runtime.pending_messages() == []
    world.settle_until(TOOL_HOLD_LIMIT_SEC + 1)
    assert len(runtime.pending_messages()) == 1


def test_restore_has_no_waiting_tool():
    world, runtime = ready_reply(delay=0, released=False)
    assert runtime.pending_messages() == []
    other, _, restored = build(action=False, reply_delay_sec=0)
    other.restore(world.snapshot())
    assert len(restored.pending_messages()) == 1


def test_durable_inbox_view_never_offers_an_answer_held_for_its_tool(tmp_path):
    """v3.6 I-21 (R204 probe): the controller's native inbox polls the durable
    store, not the runtime. OpenCode received the same answer twice because
    only the in-memory view honoured the hold. Both views must agree."""
    world, runtime = ready_reply(delay=0, released=False)
    store = WorldStateStore.create(tmp_path / "store", world.snapshot())
    try:
        assert runtime.pending_messages() == []
        assert store.pending_user_messages(0)["messages"] == []  # the bug
        runtime.deliver_question_answer("session:question")
        store.save(world)
        assert store.pending_user_messages(0)["messages"] == []
        assert runtime.message_outbox[0]["status"] == "tool_delivered"
    finally:
        store.close()


def test_durable_view_offers_the_answer_once_the_tool_releases(tmp_path):
    world, runtime = ready_reply(delay=0, released=False)
    store = WorldStateStore.create(tmp_path / "store", world.snapshot())
    try:
        assert store.pending_user_messages(0)["messages"] == []
        runtime.release_question("session:question")
        store.save(world)
        rows = store.pending_user_messages(0)["messages"]
        assert [row["question_id"] for row in rows] == ["session:question"]
    finally:
        store.close()


def test_durable_hold_lapses_by_world_time(tmp_path):
    from lifeworld.actors.runtime import TOOL_HOLD_LIMIT_SEC

    world, runtime = ready_reply(delay=0, released=False)
    world.settle_until(TOOL_HOLD_LIMIT_SEC + 1)
    store = WorldStateStore.create(tmp_path / "store", world.snapshot())
    try:
        assert len(store.pending_user_messages(0)["messages"]) == 1
    finally:
        store.close()


def test_snapshot_records_holds_and_restore_releases_them():
    world, runtime = ready_reply(delay=0, released=False)
    snapshot = world.snapshot()
    actors = snapshot["actors"]
    assert list(actors["tool_holds"]) == ["session:question"]
    other, _, restored = build(action=False, reply_delay_sec=0)
    other.restore(snapshot)
    assert restored._tool_held_questions == set()
    assert len(restored.pending_messages()) == 1


def test_snapshot_without_tool_holds_still_restores():
    world, runtime = ready_reply(delay=0)
    snapshot = world.snapshot()
    snapshot["actors"].pop("tool_holds")
    other, _, restored = build(action=False, reply_delay_sec=0)
    other.restore(snapshot)
    assert len(restored.pending_messages()) == 1
