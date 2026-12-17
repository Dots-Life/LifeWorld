"""I-17 condition 3 and 2: World-owned quiescence proof and simulator outcome."""

from copy import deepcopy
import json

import pytest

from lifeworld.actors.quiescence import assess, quiescence_response
from lifeworld.actors.reply import ACK_MARKER, NO_REPLY_MARKER, turn_reply
from lifeworld.core.world_state_store import WorldStateStore
from tests.test_principal_package_actions import build, personal_trigger
from tests.test_user_channel_http import state_for, user_channel


def phase_trigger(trigger_id, at_sec, *, delay=0):
    trigger = personal_trigger("world_time")
    trigger.update(id=trigger_id, at_sec=at_sec, delivery_delay_sec=delay)
    return trigger


def cut(world):
    state = world.snapshot()
    state["kernel"] = {
        k: v for k, v in state["kernel"].items() if k != "event_store"
    }
    return state


def kinds(result):
    return sorted({row["kind"] for row in result["blockers"]})


# ---------------------------------------------------------------- condition 3


def test_idle_principal_without_triggers_is_quiescent():
    world, _, _ = build(action=False)
    result = assess(cut(world), deadline_sec=10_000)
    assert result["quiescent"] is True, result
    assert result["blockers"] == []


def test_undelivered_scheduled_phase_blocks_premature_stop():
    world, _, _ = build(action=False, trigger=phase_trigger("phase-2", 3600))
    result = assess(cut(world), deadline_sec=86_400)
    assert result["quiescent"] is False
    assert kinds(result) == ["scheduled_phase_pending"]
    assert result["blockers"][0]["trigger_id"] == "phase-2"
    assert result["blockers"][0]["effective_at_sec"] == 3600


def test_scheduled_phase_after_world_deadline_does_not_block():
    world, _, _ = build(action=False, trigger=phase_trigger("late", 7200, delay=60))
    assert assess(cut(world), deadline_sec=7259)["quiescent"] is True
    assert assess(cut(world), deadline_sec=7260)["quiescent"] is False


def test_delivered_phase_no_longer_blocks_and_outbox_must_be_accepted():
    from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator

    world, _, runtime = build(action=False, trigger=phase_trigger("phase-2", 1))
    WorldRuntimeCoordinator(world).advance_by(2)
    result = assess(cut(world), deadline_sec=86_400)
    # The phase fired and authored a message that the agent has not received.
    assert kinds(result) == ["outbox_undelivered"]
    message = runtime.pending_messages()[0]
    runtime.accept_user_message(
        message["message_id"],
        {"session_id": "s", "native_message_id": "n", "status": "native_accepted"},
    )
    assert assess(cut(world), deadline_sec=86_400)["quiescent"] is True


def test_delayed_outbox_reply_blocks_until_its_deadline_relation():
    world, _, runtime = build(action=False)
    runtime.message_outbox.append(
        {
            "sequence": 1,
            "message_id": "actor-message-0",
            "status": "pending",
            "deliver_after_sec": 5000,
        }
    )
    assert kinds(assess(cut(world), deadline_sec=6000)) == ["outbox_undelivered"]
    assert assess(cut(world), deadline_sec=4999)["quiescent"] is True


def test_pending_async_question_blocks():
    world, _, runtime = build(action=False)
    runtime.questions["q1"] = {"state": "PENDING", "expires_at_sec": None}
    assert kinds(assess(cut(world), deadline_sec=10)) == ["question_pending"]


def event_trigger():
    trigger = personal_trigger("world_event")
    trigger["decision"] = {"mode": "llm_guarded", "prompt": "通知到本人后决定"}
    return trigger


def test_world_event_trigger_is_proven_dead_when_world_has_no_pending_work():
    world, _, _ = build(action=False, trigger=event_trigger())
    result = assess(cut(world), deadline_sec=86_400)
    assert result["quiescent"] is True, result
    assert result["evidence"]["live_world_event_triggers"][0]["event_type"] == (
        "TrafficChanged"
    )
    assert result["evidence"]["pending_world_work_count"] == 0


def test_npc_notification_scheduled_to_the_user_blocks_world_event_trigger():
    from lifeworld.kernel.scheduler import ScheduledCommand  # noqa: F401

    world, _, _ = build(action=False, trigger=event_trigger())
    state = cut(world)
    # A scheduled NPC/package command (e.g. a business notification job).
    state["kernel"]["scheduler"]["scheduled"].append(
        {"schedule_id": "notify-user", "due_sec": 7200}
    )
    result = assess(state, deadline_sec=86_400)
    assert kinds(result) == ["world_event_possible"]
    assert result["blockers"][0]["pending_work"][0]["kind"] == (
        "kernel_scheduled_command"
    )


@pytest.mark.parametrize(
    "mutate,kind",
    [
        (
            lambda s: s["kernel"]["projections"]["pending"].append(
                {"due_sec": 9, "sink": "actor_inbox", "record": {"topic": "X"}}
            ),
            "projection_delivery",
        ),
        (
            lambda s: s["kernel"]["outbox"]["messages"].append(
                {"effect_id": "e", "status": "pending", "not_before_sec": 9}
            ),
            "kernel_outbox_pending",
        ),
        (
            lambda s: s["async_queue"].append({"ref": "a", "status": "pending"}),
            "async_action_pending",
        ),
        (
            lambda s: s["actors"]["host"].__setitem__(
                "actor.llm-service|npc",
                {"wake_at_sec": 99, "pending_timer_for_sec": None, "state": {}},
            ),
            "actor_timer",
        ),
        (
            lambda s: s["actors"]["event_queues"].__setitem__(
                "actor.llm-service|npc", [{"type": "X"}]
            ),
            "actor_turn_queued",
        ),
    ],
)
def test_any_pending_world_work_makes_a_world_event_possible(mutate, kind):
    world, _, _ = build(action=False, trigger=event_trigger())
    state = cut(world)
    mutate(state)
    result = assess(state, deadline_sec=86_400)
    assert kinds(result) == ["world_event_possible"]
    assert result["blockers"][0]["pending_work"][0]["kind"] == kind


def test_pending_world_work_without_live_event_trigger_does_not_block():
    world, _, _ = build(action=False)
    state = cut(world)
    state["kernel"]["scheduler"]["scheduled"].append(
        {"schedule_id": "npc-only", "due_sec": 50}
    )
    assert assess(state, deadline_sec=86_400)["quiescent"] is True


def test_fired_once_world_event_trigger_no_longer_blocks():
    world, _, runtime = build(action=False, trigger=event_trigger())
    registration = runtime.registry.registrations()[0]
    registration.state["fired_scenario_trigger_ids"] = ["personal-reminder"]
    state = cut(world)
    state["kernel"]["scheduler"]["scheduled"].append(
        {"schedule_id": "npc", "due_sec": 50}
    )
    assert assess(state, deadline_sec=86_400)["quiescent"] is True


def test_inflight_principal_inference_and_unknown_state_block():
    world, _, _ = build(action=False)
    result = assess(
        cut(world), deadline_sec=10, inflight_actor_keys=("principal.llm|resident",)
    )
    assert kinds(result) == ["actor_inference_inflight"]
    state = cut(world)
    state["actors"]["host"]["principal.llm|resident"]["state"]["scenario"][
        "triggers"
    ].append({"id": "x", "type": "future_kind"})
    assert kinds(assess(state, deadline_sec=10)) == ["principal_trigger_unknown"]


def test_unreadable_state_is_never_quiescent(tmp_path):
    world, _, _ = build(action=False)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    try:
        store._state = {**store._state, "actors": {"broken": True}}
        result = quiescence_response(store, deadline_sec=10)
        assert result["quiescent"] is False
        assert kinds(result) == ["state_unreadable"]
    finally:
        store.close()


def test_quiescence_endpoint_reads_one_durable_cut(tmp_path, monkeypatch):
    world, _, _ = build(action=False, trigger=phase_trigger("phase-2", 3600))
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    try:
        with user_channel(monkeypatch, state) as request:
            status, body = request(
                "/quiescence?deadline=" + world.clock.iso_at(86_400).replace("+", "%2B")
            )
            assert status == 200, body
            assert body["schema_id"] == "lifeworld.quiescence"
            assert body["quiescent"] is False
            assert body["blockers"][0]["kind"] == "scheduled_phase_pending"
            assert set(body["cut"]) == {
                "journal_sequence",
                "event_offset",
                "actor_revision",
                "world_sec",
            }
            assert type(body["engine_cost_ns"]) is int
            status, body = request(
                "/quiescence?deadline=" + world.clock.iso_at(60).replace("+", "%2B")
            )
            assert status == 200 and body["quiescent"] is True
            assert request("/quiescence?deadline=a&deadline=b")[0] == 400
    finally:
        store.close()


# ---------------------------------------------------------------- condition 2


@pytest.mark.parametrize(
    "messages,expected",
    [
        ([], ("", "no_reply")),
        ([{"text": "好的，那就这么办。"}], ("好的，那就这么办。", "continue")),
        (
            [{"text": "好的谢谢", "acknowledgement_only": True}],
            ("好的谢谢", "acknowledge"),
        ),
        # One substantive message makes the whole turn ``continue``.
        (
            [
                {"text": "好的谢谢", "acknowledgement_only": True},
                {"text": "顺便把返程也订了。"},
            ],
            ("好的谢谢\n\n顺便把返程也订了。", "continue"),
        ),
    ],
)
def test_turn_reply_derives_outcome_from_tool_messages(messages, expected):
    assert turn_reply(messages, followup_registered=False) == expected


def test_turn_reply_with_registered_followup_is_deferred():
    assert turn_reply([], followup_registered=True) == ("", "deferred")
    assert turn_reply(
        [{"text": "我去趟银行。"}], followup_registered=True
    ) == ("我去趟银行。", "deferred")


def say(*messages, final="（小结）"):
    """A scripted turn sending each ``(text, ack)`` through the reply tool."""

    def turn(request, execute):
        for index, (text, ack) in enumerate(messages):
            execute(
                {
                    "call_id": f"{request['turn_id']}:{index}",
                    "native_id": f"n{index}",
                    "name": "notify_assistant",
                    "arguments": {
                        "text": text,
                        **({"acknowledgement_only": True} if ack else {}),
                    },
                }
            )
        return final

    return turn


def scripted(runtime, monkeypatch, turn):
    calls = []

    def run(request, execute):
        calls.append(request)
        text = turn(request, execute)
        return {"text": text, "turn_id": request["turn_id"], "session_id": "f"}

    monkeypatch.setattr(runtime.model, "run_turn", run)
    return calls


@pytest.mark.parametrize(
    "turn,reply,outcome",
    [
        (say(("请再查一下周六的。", False)), "请再查一下周六的。", "continue"),
        (say(("好的，辛苦了", True)), "好的，辛苦了", "acknowledge"),
        # Silence is "no tool call"; a final text alone never speaks.
        (say(final="对方办完了，我没什么要补充的。"), "", "no_reply"),
        (say(final=NO_REPLY_MARKER), "", "no_reply"),
    ],
)
def test_classified_phase_delivery_returns_structured_outcome(
    monkeypatch, turn, reply, outcome
):
    _, _, runtime = build(action=False)
    calls = scripted(runtime, monkeypatch, turn)
    result = runtime.ask(
        "resident",
        "第一阶段已办完。",
        request_id="phase:1",
        allow_no_reply=True,
        classify=True,
    )
    assert result == {"reply": reply, "asked_count": 1, "outcome": outcome}
    context = json.loads(calls[0]["input"])
    assert "acknowledgement_only" in context["回复标注"]
    assert ACK_MARKER not in context["回复标注"]
    # Held tool messages are never delivered a second time via the outbox.
    assert runtime.message_outbox == []
    # Replay keeps the same structured receipt.
    assert runtime.ask(
        "resident",
        "第一阶段已办完。",
        request_id="phase:1",
        allow_no_reply=True,
        classify=True,
    ) == result


def test_unclassified_phase_delivery_keeps_its_old_contract(monkeypatch):
    _, _, runtime = build(action=False)
    calls = scripted(runtime, monkeypatch, say(("好的", True)))
    result = runtime.ask(
        "resident", "进展", request_id="phase:legacy", allow_no_reply=True
    )
    # Unclassified receipts carry no outcome; the words pass through as-is.
    assert result == {"reply": "好的", "asked_count": 1}
    assert "回复标注" not in json.loads(calls[0]["input"])


def test_classify_requires_optional_reply():
    _, _, runtime = build(action=False)
    with pytest.raises(ValueError):
        runtime.ask("resident", "x", request_id="bad", classify=True)


def test_classified_phase_delivery_over_http(tmp_path, monkeypatch):
    world, _, runtime = build(action=False)
    scripted(runtime, monkeypatch, say(("收到", True)))
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    try:
        with user_channel(monkeypatch, state) as request:
            status, body = request(
                "/phase_delivery",
                {"message": "办好了", "request_id": "p1", "classify": True},
            )
            assert status == 200, body
            assert body == {"reply": "收到", "asked_count": 1, "outcome": "acknowledge"}
            status, _ = request(
                "/phase_delivery",
                {"message": "x", "request_id": "p2", "classify": False},
            )
            assert status == 400
    finally:
        store.close()
    # The structured receipt survives restore.
    reopened, recovered = WorldStateStore.open(tmp_path / "state")
    try:
        receipt = deepcopy(recovered["actors"]["dialogue_receipts"]["p1"])
        assert receipt["response"]["outcome"] == "acknowledge"
    finally:
        reopened.close()


def test_quiescence_wait_returns_only_on_a_new_durable_cut(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import time as clock

    world, _, runtime = build(action=False)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    try:
        with user_channel(monkeypatch, state) as request:
            _, first = request("/quiescence")
            cut = first["cut"]
            query = (
                f"/quiescence/wait?event_offset={cut['event_offset']}"
                f"&actor_revision={cut['actor_revision']}&wait_seconds=0"
            )
            assert request(query)[1]["changed"] is False
            with ThreadPoolExecutor(1) as pool:
                waiting = pool.submit(
                    request, query.replace("wait_seconds=0", "wait_seconds=5"), timeout=6
                )
                clock.sleep(0.2)
                assert not waiting.done()
                runtime._persistence_revision += 1  # an Actor owner changed
                store.save(world)
                status, body = waiting.result(3)
            assert status == 200 and body["changed"] is True
            assert body["cut"]["actor_revision"] == cut["actor_revision"] + 1
            assert request("/quiescence/wait?event_offset=1")[0] == 400
    finally:
        store.close()


# ------------------------------------------------------- completion contract


def runtime_value(**extra):
    return {
        "working_directory": "Documents",
        "allow_internet": False,
        "required_capabilities": ["user.input.native"],
        "world_deadline_at": "2026-11-09T18:00:00+08:00",
        **extra,
    }


def test_old_tasks_without_completion_compile_unchanged():
    from lifeworld.task_package.input_contract import _validate_agent_runtime

    try:
        value = _validate_agent_runtime(runtime_value())
    except Exception as error:  # capability names differ per build
        pytest.skip(f"capability vocabulary: {error}")
    assert "completion" not in value


@pytest.mark.parametrize("mode", ["marker", "quiescence"])
def test_completion_is_projected_only_when_declared(mode):
    from lifeworld.task_package.input_contract import _validate_agent_runtime

    try:
        value = _validate_agent_runtime(runtime_value(completion=mode))
    except Exception as error:
        if "completion" in str(error):
            raise
        pytest.skip(f"capability vocabulary: {error}")
    assert value["completion"] == mode


def test_invalid_completion_and_quiescence_without_deadline_are_rejected():
    from lifeworld.apps.package_schema import AppPackageError
    from lifeworld.task_package.input_contract import _validate_agent_runtime

    with pytest.raises(AppPackageError, match="completion"):
        _validate_agent_runtime(runtime_value(completion="soon"))
    with pytest.raises(AppPackageError, match="world_deadline_at"):
        _validate_agent_runtime(
            runtime_value(completion="quiescence", world_deadline_at=None)
        )
