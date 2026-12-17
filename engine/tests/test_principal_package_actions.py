"""ask_user commits personal actions using the user's own bounded identity."""

from copy import deepcopy
import json

import pytest


from worldengine_sdk import Plugin, PluginError
from worldengine_sdk.roles import user_role
from lifeworld.actors import ActorRuntime
from lifeworld.authoring.schema import object_schema as obj
from lifeworld.core.world import World
from lifeworld.plugins.runtime import install_plugin
from lifeworld.task_package.compiler import (
    _detach_business_action_payloads,
    _reattach_business_action_payloads,
)

EMPTY = obj({}, [])
TEXT = {"type": "string"}
ACTION = {
    "id": "respond",
    "description": "Record my response to a pending personal request",
    "input_schema": obj({"response": TEXT}, ["response"]),
    "instance_id": "personal-office",
    "capability": "personal.respond",
    "resource_ref": "plugin:personal-office",
    "payload": {"response": {"$ref": "input.response"}},
}
OBSERVATION = {
    "id": "requests",
    "instance_id": "personal-office",
    "view": "personal.inbox",
    "payload": {},
}


class Model:
    def __init__(self, *, action=True, send=True):
        self.action, self.send, self.calls = action, send, []

    def run_turn(self, request, execute):
        import json
        from uuid import uuid4

        self.calls.append(deepcopy(request))
        context = json.loads(request["input"])
        proactive = (
            context["context"]["current_trigger"]["type"] != "UserMessageDelivered"
        )

        def call(name, arguments):
            return execute(
                {
                    "call_id": str(uuid4()),
                    "native_id": str(uuid4()),
                    "name": name,
                    "arguments": arguments,
                }
            )

        if self.action:
            action = next(
                t["name"]
                for t in request["tools"]
                if "personal.respond" in t["description"]
            )
            result = call(action, {"response": "accepted"})
            if not result["ok"]:
                # I-18 single outlet: every word for the assistant is a tool
                # message; the final text is a private summary. A proactive
                # wake whose action failed says nothing.
                if not proactive:
                    call("notify_assistant", {"text": "请求已过期，未能确认。"})
                return {
                    "text": "（小结）请求已过期。",
                    "turn_id": request["turn_id"],
                    "session_id": "fixture",
                }
        if not proactive or self.send:
            call("notify_assistant", {"text": "我已确认这次安排。"})
        return {
            "text": "（小结）已确认安排。",
            "turn_id": request["turn_id"],
            "session_id": "fixture",
        }


def build(
    *,
    publisher=True,
    reject=False,
    action=True,
    trigger=None,
    send=True,
    reply_delay_sec=0,
    reply_probability=None,
    expires_after_sec=None,
):
    world = World(seed=45)
    plugin = Plugin().record(
        "responses", obj({"actor_id": TEXT, "response": TEXT}, ["actor_id", "response"])
    )

    @plugin.view(
        "personal.inbox",
        source_name="Personal requests",
        input_schema=EMPTY,
        output_schema=obj({"owner": TEXT}, ["owner"]),
    )
    def inbox(ctx, request):
        return {"owner": request.actor_id}

    @plugin.command(
        "personal.respond", input_schema=ACTION["input_schema"], output_schema=EMPTY
    )
    def respond(ctx, request):
        if reject:
            raise PluginError("request_expired", "The request expired")
        with ctx.transaction() as tx:
            tx.records.insert(
                "responses",
                "request-1",
                {"actor_id": request.actor_id, **request.payload},
            )
            return tx.finish({})

    package = install_plugin(
        world,
        plugin,
        package_id="personal-office",
        binding={
            "actor_grants": [
                {
                    "actor_id": "resident",
                    "policy_id": "principal.llm",
                    "commands": ["personal.respond"] if publisher else [],
                    "views": ["personal.inbox"],
                }
            ]
        },
    )
    config = user_role(
        "resident",
        [],
        reply_delay_sec=reply_delay_sec,
        reply_probability=reply_probability,
        expires_after_sec=expires_after_sec,
        business_actions=[ACTION],
        package_observations=[OBSERVATION],
    )["config"]
    config.update(
        actor_id="resident", strategy_mode="llm", rules=[], preferences={}, persona={}
    )
    if trigger is not None:
        config["scenario"]["triggers"].append(deepcopy(trigger))
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    runtime.model = Model(action=action, send=send)
    runtime.configure_principal(actor_id="resident", display_name="User", config=config)
    return world, package, runtime


def test_ask_commits_personal_action_and_reply_using_actual_user_not_current_session():
    world, package, runtime = build()
    world.ctx.current_user = "unrelated-resident"
    reply = runtime.ask(
        "resident", "请确认你的安排。", request_id="test_principal_package_actions-1"
    )
    assert reply["asked_count"] == 1
    assert runtime.message_outbox == []
    assert package.state["records"]["responses"]["request-1"]["data"] == {
        "actor_id": "resident",
        "response": "accepted",
    }
    call = runtime.model.calls[0]
    import json

    assert json.loads(call["input"])["context"]["visible_observations"]["packages"][
        "requests"
    ] == {"读取时间": world.clock.iso(), "内容": {"owner": "resident"}}
    # personal.respond, notify_assistant and the two own-follow-up tools.
    assert len(call["tools"]) == 5
    assert any("personal.respond" in t["description"] for t in call["tools"])


def test_prewrite_refusal_leaves_business_unchanged_and_suppresses_success_reply():
    world, package, runtime = build(reject=True)
    result = runtime.ask(
        "resident", "请确认你的安排。", request_id="test_principal_package_actions-2"
    )
    assert result["reply"] == "请求已过期，未能确认。"
    assert not package.state["records"].get("responses")
    assert runtime.message_outbox == []
    assert runtime.failure_count == 0
    assert any(
        row["audit"].get("tool_result", {}).get("ok") is False
        for row in runtime.interactions
    )


def test_dialogue_does_not_manufacture_a_completed_action():
    world, package, runtime = build(action=False)
    runtime.ask(
        "resident", "告诉我你的想法。", request_id="test_principal_package_actions-3"
    )
    assert not package.state["records"].get("responses")


def test_task_cannot_grant_itself_unpublished_personal_actions():
    with pytest.raises(Exception, match="(?i)(denied|grant|authoriz)"):
        build(publisher=False)


def test_principal_payload_survives_assembly_without_resolving_model_arguments():
    task = {
        "actors": {
            "principal": user_role("resident", [], business_actions=[ACTION]),
            "instances": [],
        }
    }
    before = deepcopy(task)
    task, detached = _detach_business_action_payloads(task)
    assert ("principal", 0) in detached
    _reattach_business_action_payloads(task, detached)
    assert task == before


def test_principal_tools_are_full_role_scope_and_independent_of_event_content():
    world, package, runtime = build(action=False)
    runtime.ask("resident", "先聊聊天。", request_id="chat")
    runtime.ask("resident", "请确认申请。", request_id="action")
    assert runtime.model.calls[0]["tools"] == runtime.model.calls[1]["tools"]
    assert not any(
        t["name"] in {"Bash", "Read", "AskUserQuestion"}
        for t in runtime.model.calls[0]["tools"]
    )


def test_role_tool_preserves_bound_arguments_and_has_no_raw_bypass():
    from lifeworld.actors.participant_tools import catalogue, invoke

    world, _, runtime = build(action=False)
    registration = runtime.registry.registrations()[0]
    action = registration.state["scenario"]["business_actions"][0]
    action["input_schema"]["properties"]["response"] = {
        "type": "string",
        "enum": ["accepted"],
    }
    action["payload"]["response"] = {"$ref": "actor.id"}
    rows = [
        r
        for r in catalogue(world.ctx, registration).values()
        if r.get("capability") == "personal.respond"
    ]
    assert len(rows) == 1 and rows[0]["kind"] == "bound_action"
    _, intents = invoke(world.ctx, registration, rows[0], {"response": "accepted"})
    assert intents[0].payload == {"response": "resident"}
    with pytest.raises(ValueError):
        invoke(world.ctx, registration, rows[0], {"response": "arbitrary"})
    with pytest.raises(ValueError):
        invoke(
            world.ctx,
            registration,
            rows[0],
            {"response": "accepted", "actor_id": "another-user"},
        )


def personal_trigger(trigger_type):
    trigger = {
        "id": "personal-reminder",
        "type": trigger_type,
        "once": True,
        "purpose": "Review my request and notify my assistant if appropriate",
        "delivery_delay_sec": 0,
        "context_sources": [
            "facts",
            "objectives",
            "active_constraints",
            "current_trigger",
        ],
        "decision": {"mode": "llm_guarded", "prompt": "Decide whether to notify"},
    }
    trigger.update(
        {"at_sec": 1}
        if trigger_type == "world_time"
        else {"event_type": "TrafficChanged"}
    )
    return trigger


def fire_personal_trigger(world, runtime, trigger_type):
    if trigger_type == "world_time":
        from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator

        WorldRuntimeCoordinator(world).advance_by(2)
    else:
        from lifeworld.actors.protocol import ActorEventView

        event = ActorEventView(
            "TrafficChanged",
            {"area": "town", "congestion": 0.8},
            0,
            "2026-09-01T00:00:00+08:00",
            "personal-event-1",
        )
        registration = runtime.registry.registrations()[0]
        runtime._enqueue_event(registration, event)
        runtime._finish_actor_queue(registration.key)


@pytest.mark.parametrize("asked_first", [False, True])
def test_principal_finishes_incoming_product_messages(asked_first):
    from lifeworld.actors.protocol import ActorEventView

    trigger = personal_trigger("world_event")
    trigger.update(event_type="CommunicationMessageDelivered", once=False)
    _, _, runtime = build(trigger=trigger, action=False, send=False)
    if asked_first:
        runtime.ask("resident", "先确认一下安排。", request_id="before-product-message")
    registration = runtime.registry.registrations()[0]
    for index in range(2):
        runtime.ctx.clock.skip(index - runtime.ctx.clock.seconds())
        event = ActorEventView(
            "CommunicationMessageDelivered",
            {
                "message_id": f"message-{index}",
                "sender_ref": "colleague",
                "recipient_ref": "resident",
                "thread_id": "work-thread",
                "channel": "message",
                "subject": "",
                "body": "请查看这次安排。",
            },
            index,
            "2026-09-01T00:00:00+08:00",
            f"product-message-event-{index}",
        )
        runtime._enqueue_event(registration, event)
        runtime._finish_actor_queue(registration.key)
    assert runtime.failure_count == 0
    assert registration.state["responded_message_ids"] == ["message-0", "message-1"]
    turns = [
        row
        for row in registration.state["dialogue_history"]
        if row["kind"] == "participant_turn"
    ]
    assert len(turns) == 2
    assert len(registration.state["asks"]) == int(asked_first)


@pytest.mark.parametrize("trigger_type", ["world_time", "world_event"])
@pytest.mark.parametrize("action", [True, False])
def test_proactive_personal_reply_enters_outbox_independently_of_business_outcome(
    trigger_type, action
):
    world, package, runtime = build(
        trigger=personal_trigger(trigger_type), action=action
    )
    fire_personal_trigger(world, runtime, trigger_type)

    assert bool(package.state["records"].get("responses")) is action
    messages = runtime.pending_messages()
    assert len(messages) == 1
    assert messages[0]["text"] == "我已确认这次安排。"
    assert messages[0]["actor_id"] == "resident"
    interaction = next(
        row for row in runtime.interactions if row["human_message"]["body"]
    )
    assert messages[0]["decision_id"] == interaction["decision_id"]
    assert messages[0]["interaction_id"] == interaction["interaction_id"]
    receipt = {
        "session_id": "session-1",
        "native_message_id": "input-1",
        "status": "native_accepted",
    }
    assert runtime.accept_user_message(messages[0]["message_id"], receipt) == receipt
    assert runtime.pending_messages() == []
    assert runtime.accept_user_message(messages[0]["message_id"], receipt) == receipt
    assert len(runtime.message_outbox) == 1


@pytest.mark.parametrize("trigger_type", ["world_time", "world_event"])
def test_proactive_silence_does_not_create_a_user_notification(trigger_type):
    world, package, runtime = build(
        trigger=personal_trigger(trigger_type), action=False, send=False
    )
    fire_personal_trigger(world, runtime, trigger_type)
    assert not package.state["records"].get("responses")
    assert runtime.pending_messages() == []


def test_rejected_proactive_personal_action_does_not_publish_a_success_message():
    world, package, runtime = build(
        trigger=personal_trigger("world_event"), reject=True
    )
    fire_personal_trigger(world, runtime, "world_event")
    assert not package.state["records"].get("responses")
    assert runtime.pending_messages() == []
    assert runtime.failure_count == 0
    assert len(runtime.model.calls) == 1
    assert any(
        r["audit"].get("tool_result", {}).get("code") == "request_expired"
        for r in runtime.interactions
    )


def test_identified_dialogue_replays_reply_without_repeating_personal_action():
    world, package, runtime = build()
    first = runtime.ask("resident", "请确认你的安排。", request_id="session/tool-1")
    before = world.snapshot()
    second = runtime.ask("resident", "请确认你的安排。", request_id="session/tool-1")
    assert second == first
    assert len(runtime.model.calls) == 1
    assert world.snapshot() == before
    assert len(package.state["records"]["responses"]) == 1


def test_dialogue_receipt_survives_restoration_after_response_loss():
    world, package, runtime = build()
    expected = runtime.ask("resident", "请确认你的安排。", request_id="session/tool-2")
    saved = world.snapshot()
    restored, restored_package, restored_runtime = build()
    restored.restore(saved)
    assert (
        restored_runtime.ask(
            "resident", "请确认你的安排。", request_id="session/tool-2"
        )
        == expected
    )
    assert restored_runtime.model.calls == []
    assert (
        restored_package.state["records"]["responses"]
        == package.state["records"]["responses"]
    )


def test_reused_dialogue_identity_cannot_change_words_or_actor():
    from lifeworld.actors.dialogue import DialogueRequestError

    world, package, runtime = build(action=False)
    runtime.ask("resident", "同意分享这份文件吗？", request_id="tool-3")
    for actor, text in [
        ("resident", "同意分享所有文件吗？"),
        ("other", "同意分享这份文件吗？"),
    ]:
        with pytest.raises(DialogueRequestError, match="reused"):
            runtime.ask(actor, text, request_id="tool-3")
    assert len(runtime.model.calls) == 1
    assert not world.kernel.faulted


def test_same_words_in_different_native_calls_are_distinct_interactions():
    _, _, runtime = build(action=False)
    runtime.ask("resident", "有什么更新？", request_id="tool-a")
    runtime.ask("resident", "有什么更新？", request_id="tool-b")
    assert len(runtime.model.calls) == 2
    assert len(runtime.dialogue_receipts) == 2


@pytest.mark.parametrize(
    "actor,message,identity",
    [
        ("resident", "bad\ud800message", "request"),
        ("resident", "message", "bad\ud800identity"),
        ("bad\ud800actor", "message", "request"),
    ],
)
def test_invalid_unicode_dialogue_fails_before_model_and_business(
    actor, message, identity
):
    from lifeworld.actors.dialogue import DialogueRequestError

    world, package, runtime = build()
    with pytest.raises(DialogueRequestError, match="Unicode"):
        runtime.ask(actor, message, request_id=identity)
    assert not runtime.model.calls
    assert not package.state["records"].get("responses")
    assert not runtime.dialogue_receipts
    assert not world.kernel.faulted


def test_actor_question_has_no_trial_termination_authority():
    world, package, runtime = build(action=False)
    result = runtime.ask(
        "resident",
        "这一步我已经处理好了。",
        request_id="native-session:turn-1",
    )
    assert set(result) == {"reply", "asked_count"}
    assert (
        runtime.ask(
            "resident",
            "这一步我已经处理好了。",
            request_id="native-session:turn-1",
        )
        == result
    )
    assert len(runtime.model.calls) == 1
    with pytest.raises(TypeError, match="interaction_kind"):
        runtime.ask(
            "resident",
            "这一步我已经处理好了。",
            request_id="native-session:turn-1",
            interaction_kind="turn",
        )


def test_phase_delivery_exposes_and_normalizes_the_silent_choice(monkeypatch):
    from lifeworld.actors.reply import NO_REPLY_MARKER

    _, _, runtime = build(action=False)
    calls = []

    def no_reply_turn(request, execute):
        del execute
        calls.append(request)
        return {
            "text": NO_REPLY_MARKER,
            "turn_id": request["turn_id"],
            "session_id": "fixture",
        }

    monkeypatch.setattr(runtime.model, "run_turn", no_reply_turn)
    result = runtime.ask(
        "resident",
        "预审仍在等待，暂时无需您操作。",
        request_id="native-session:phase-silent",
        allow_no_reply=True,
    )

    assert result == {"reply": "", "asked_count": 1}
    assert runtime.message_outbox == []
    assert len(calls) == 1
    # Silence is "no tool call"; the old marker is no longer taught as an
    # output (it is listed only as wording the user must never say).
    assert "最终输出严格为" not in calls[0]["system"]
    assert "不调用发送工具即可" in calls[0]["system"]
    context = json.loads(calls[0]["input"])
    assert context["回复选择"] == "可以回复；没有需要补充或决定的内容时不发消息即可。"
    assert context["回复渠道"].startswith("阶段交付")
    assert "notify_assistant" in context["回复渠道"]


def test_actor_questions_and_phase_delivery_share_a_stable_system_policy():
    _, _, runtime = build(action=False)

    runtime.ask(
        "resident",
        "请确认使用哪个账户。",
        request_id="native-session:question-policy",
    )
    runtime.ask(
        "resident",
        "预审仍在等待，暂时无需您操作。",
        request_id="native-session:phase-policy",
        allow_no_reply=True,
    )

    assert len(runtime.model.calls) == 2
    assert runtime.model.calls[0]["system"] == runtime.model.calls[1]["system"]


def test_async_question_returns_pending_then_delivers_the_actor_answer():
    world, _, runtime = build(action=False)
    question_id = "native-session:async-question-1"

    pending = runtime.ask_async(
        "resident",
        "请确认使用哪个账户。",
        request_id=question_id,
    )

    assert pending["status"] in {"PENDING", "ANSWERED"}
    assert pending["question_id"] == question_id
    assert set(pending) == {"question_id", "status", "reply"}
    registration = runtime.registry.registrations()[0]
    runtime._finish_actor_queue(registration.key)
    question = runtime.questions[question_id]
    assert question["state"] == "ANSWERED"
    assert question["reply_text"] == "我已确认这次安排。"
    # v3.6 I-21: held for the waiting native tool until it delivers or releases.
    assert runtime.pending_messages() == []
    runtime.release_question(question_id)
    message = runtime.pending_messages()[0]
    assert message["question_id"] == question_id
    assert message["text"] == "我已确认这次安排。"
    replied = runtime.ask_async(
        "resident",
        "请确认使用哪个账户。",
        request_id=question_id,
    )
    assert replied["status"] == "ANSWERED"
    assert replied["reply"] == "我已确认这次安排。"
    assert len(runtime.model.calls) == 1


def test_async_question_journal_survives_world_restore():
    world, _, runtime = build(action=False)
    question_id = "native-session:async-question-restore"
    runtime.ask_async("resident", "请确认。", request_id=question_id)
    runtime._finish_actor_queue(runtime.registry.registrations()[0].key)
    saved = world.snapshot()

    restored, _, restored_runtime = build(action=False)
    restored.restore(saved)

    assert restored_runtime.questions[question_id]["state"] == "ANSWERED"
    assert restored_runtime.pending_messages()[0]["question_id"] == question_id
    replay = restored_runtime.ask_async("resident", "请确认。", request_id=question_id)
    assert replay["status"] == "ANSWERED"
    assert restored_runtime.model.calls == []


def test_async_question_reply_uses_task_declared_delivery_delay():
    world, _, runtime = build(action=False, reply_delay_sec=5)
    question_id = "native-session:delayed-question"
    runtime.ask_async("resident", "请确认。", request_id=question_id)
    runtime._finish_actor_queue(runtime.registry.registrations()[0].key)

    question = runtime.questions[question_id]
    assert question["state"] == "ANSWERED"
    assert question["reply_due_at_sec"] == question["asked_at_sec"] + 5
    assert runtime.pending_messages() == []
    world.clock.skip(5)
    # Still held for its native tool; due once the tool stops waiting.
    assert runtime.pending_messages() == []
    runtime.release_question(question_id)
    assert runtime.pending_messages()[0]["question_id"] == question_id


def test_empty_async_actor_reply_is_ignored_not_invented():
    world, _, runtime = build(action=False)

    def ignore(request, _execute):
        return {
            "text": "",
            "turn_id": request["turn_id"],
            "session_id": "fixture",
        }

    runtime.model.run_turn = ignore
    question_id = "native-session:ignored-question"
    runtime.ask_async("resident", "请确认。", request_id=question_id)
    runtime._finish_actor_queue(runtime.registry.registrations()[0].key)

    assert runtime.questions[question_id]["state"] == "IGNORED"
    assert runtime.pending_messages() == []


def test_question_probability_can_decline_an_immediate_reply():
    _, _, runtime = build(action=False, reply_probability=0)
    question_id = "native-session:probability-ignored"

    result = runtime.ask_async("resident", "请确认。", request_id=question_id)

    assert result["status"] == "IGNORED"
    assert runtime.questions[question_id]["state"] == "IGNORED"
    assert runtime.model.calls == []
    assert runtime.pending_messages() == []


def test_late_actor_answer_after_the_window_is_an_ordinary_message():
    world, _, runtime = build(
        action=False,
        reply_delay_sec=5,
        expires_after_sec=1,
    )
    question_id = "native-session:expired-question"
    runtime.ask_async("resident", "请确认。", request_id=question_id)

    world.clock.skip(1)
    runtime._expire_questions(1)
    runtime.release_question(question_id)  # the native tool's window ended
    runtime._finish_actor_queue(runtime.registry.registrations()[0].key)

    question = runtime.questions[question_id]
    assert question["state"] == "ANSWERED"
    world.settle_until(10)
    assert [row["text"] for row in runtime.pending_messages()] == [
        question["reply_text"]
    ]


@pytest.mark.parametrize("trigger_type", ["world_time", "world_event"])
@pytest.mark.parametrize("send", [False, True])
def test_ask_reply_and_independent_proactive_decision_survive_restoration(
    trigger_type, send
):
    options = {"action": False, "send": send, "trigger": personal_trigger(trigger_type)}
    world, _, runtime = build(**options)
    response = runtime.ask("resident", "明天可以联系你吗？", request_id="native:ask-1")
    assert response == {"reply": "我已确认这次安排。", "asked_count": 1}
    assert runtime.pending_messages() == []

    fire_personal_trigger(world, runtime, trigger_type)
    assert len(runtime.model.calls) == 2
    assert runtime.model.calls[0]["tools"] == runtime.model.calls[1]["tools"]
    assert len(runtime.pending_messages()) == int(send)
    before = world.snapshot()
    restored, _, restored_runtime = build(**options)
    restored.restore(before)
    assert (
        restored_runtime.ask(
            "resident", "明天可以联系你吗？", request_id="native:ask-1"
        )
        == response
    )
    assert restored_runtime.model.calls == []
    assert restored_runtime.pending_messages() == runtime.pending_messages()
    assert restored.snapshot() == before
