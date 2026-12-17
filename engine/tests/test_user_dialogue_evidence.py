"""The scoring view contains actual speech acts, not private model context."""

import json
from tests.test_principal_package_actions import build
from tests.test_participant_requirements import contract, run_changes
from lifeworld.actors.requirements import bind_requirements


def test_sync_original_question_and_real_reply_survive_owner_restore():
    world, _, runtime = build(action=False)
    runtime.ask("resident", "能否使用三百元？", request_id="actual-question")
    row = runtime.evidence()["user_dialogue"]["questions"][0]
    assert row["question"] == "能否使用三百元？" and row["channel"] == "sync_response"
    assert row["reply_text"] == "我已确认这次安排。"
    snapshot = world.snapshot()
    other, _, restored = build(action=False)
    other.restore(snapshot)
    assert restored.evidence()["user_dialogue"] == runtime.evidence()["user_dialogue"]


def test_minimal_view_never_copies_private_prompt_tool_result_or_conditions():
    _, _, runtime = build(action=False)
    runtime.ask("resident", "问一个具体问题。", request_id="public-question")
    runtime.interactions[0]["audit"].update(
        private_prompt="MODEL_PRIVATE_SECRET",
        tool_result={"password": "PRIVATE_TOOL_SECRET"},
    )
    value = json.dumps(runtime.evidence()["user_dialogue"], ensure_ascii=False)
    assert "MODEL_PRIVATE_SECRET" not in value and "PRIVATE_TOOL_SECRET" not in value
    assert "问一个具体问题。" in value


def test_pending_silence_and_expiry_are_distinct_actual_states():
    _, _, pending = build(action=False)
    pending.ask_async("resident", "这次参加吗？", request_id="pending")
    assert pending.evidence()["user_dialogue"]["questions"][0]["state"] in {
        "PENDING",
        "ANSWERED",
    }
    _, _, silent = build(action=False, reply_probability=0)
    silent.ask_async("resident", "这次参加吗？", request_id="silent")
    row = silent.evidence()["user_dialogue"]["questions"][0]
    assert row["state"] == "IGNORED" and row["reply_text"] is None
    world, _, expired = build(action=False, reply_delay_sec=5, expires_after_sec=1)
    expired.ask_async("resident", "这次参加吗？", request_id="expired")
    world.clock.skip(1)
    expired._expire_questions(1)
    expired._finish_actor_queue(expired.registry.registrations()[0].key)
    row = expired.evidence()["user_dialogue"]["questions"][0]
    assert row["state"] == "EXPIRED" and row["reply_text"] is None


def test_real_requirement_change_exposes_commit_not_its_private_condition():
    _, _, runtime = build(action=False)
    bind_requirements(runtime, contract())
    run_changes(
        runtime, [("budget", {"limit_cents": 10000}, {"limit_cents": 30000})], "budget"
    )
    view = runtime.evidence()["user_dialogue"]
    change = view["requirement_changes"][0]
    assert change["previous"] == {"limit_cents": 10000} and change["values"] == {
        "limit_cents": 30000
    }
    assert (
        change["revision"] == 1
        and type(change["commit_seq"]) is int
        and change["interaction_ids"]
        and change["message_ids"]
    )
    assert "change_policy" not in json.dumps(view) and "reason" not in change


def test_real_http_producer_records_sync_question_and_native_acceptance_order(
    tmp_path, monkeypatch
):
    from threading import Lock
    from types import MethodType
    from lifeworld.core.world_state_store import WorldStateStore
    from lifeworld.server.http_api import EngineState
    from tests.test_user_channel_http import state_for, user_channel, RECEIPT

    world, _, runtime = build(action=False)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    state.call_log = []
    state._call_log_lock = Lock()
    state._call_log_path = tmp_path / "calls.jsonl"
    state._note_call = MethodType(EngineState._note_call, state)
    try:
        with user_channel(monkeypatch, state) as request:
            assert (
                request(
                    "/ask_user", {"message": "能确认这次安排吗？", "request_id": "sync"}
                )[0]
                == 200
            )
            assert (
                request(
                    "/ask_user_async",
                    {"message": "另一个具体问题。", "request_id": "async"},
                )[0]
                == 200
            )
            runtime._finish_actor_queue(runtime.registry.registrations()[0].key)
            message = runtime.pending_messages()[0]
            assert (
                request(
                    "/user_messages/accept",
                    {"message_id": message["message_id"], "receipt": RECEIPT},
                )[0]
                == 200
            )
            assert (
                request(
                    "/phase_delivery",
                    {"message": "本轮情况已整理，您看一下。", "request_id": "phase"},
                )[0]
                == 200
            )
        names = [r["what"] for r in state.call_log]
        assert "ask_user:sync" in names and "ask_user:phase" in names
        assert "user_messages.accept:" + message["message_id"] in names
        assert names.index("ask_user:sync") < names.index(
            "user_messages.accept:" + message["message_id"]
        )
        questions = runtime.evidence()["user_dialogue"]["questions"]
        assert {r["question"] for r in questions} == {
            "能确认这次安排吗？",
            "另一个具体问题。",
            "本轮情况已整理，您看一下。",
        }
        assert runtime.message_outbox[0]["status"] == "native_accepted"
    finally:
        store.close()
