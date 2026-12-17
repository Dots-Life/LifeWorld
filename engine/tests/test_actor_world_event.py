"""World-event actors commit business effects independently of sending a message."""

import pytest

from lifeworld.actors import ActorAuthority, ActorRuntime
from lifeworld.actors.harness_policy import LLMServicePolicy
from tests.participant_fixture import call, finished
from lifeworld.actors.protocol import Actor, ActorEventView
from lifeworld.authoring.schema import object_schema as obj
from lifeworld.core.world import World
from lifeworld.domain.capacity import CapacitySystem
from lifeworld.domain.resources import ResourceSystem
from lifeworld.domain.communication import CommunicationSystem


class Model:
    def __init__(self, *, send=False, quantity=1):
        self.send, self.quantity, self.calls = send, quantity, []

    def run_turn(self, request, execute):
        self.calls.append(request)
        result = call(
            request,
            execute,
            "capacity.reserve",
            {"ref": "booking:one", "quantity": self.quantity},
            resource_ref="capacity:desk",
        )
        self.result = result
        if result["ok"] and self.send:
            assert call(
                request,
                execute,
                "communication.message.send",
                {
                    "recipient_ref": "customer",
                    "thread_id": "service-thread",
                    "body": "已完成预约",
                    "subject": "",
                    "channel": "message",
                },
                resource_ref="thread:service-thread",
            )["ok"]
        return finished(request)


def fixture(*, send=False, quantity=1, once=False):
    none = dict(
        effect_type="none",
        subject_scope=["npc"],
        resource_pattern="",
        allowed_fulfillments=["none"],
        backing_intent_capability=None,
    )

    def outcome(name, effect, resource, backing, intents):
        return dict(
            outcome_id=name,
            claim=dict(
                effect_type=effect,
                subject_scope=["npc"],
                resource_pattern=resource,
                allowed_fulfillments=["fulfilled"],
                backing_intent_capability=backing,
            ),
            domain_intents=intents,
        )

    authority = ActorAuthority.from_dict(
        dict(
            subject_scope=["npc"],
            capabilities=[
                dict(capability="capacity.reserve", resource_scope=["capacity:*"]),
                dict(
                    capability="communication.message.send", resource_scope=["thread:*"]
                ),
            ],
            fulfillment_policy=dict(
                mode="keeps_promises",
                reachable_outcomes=[
                    dict(outcome_id="no_message", claim=none, domain_intents=[]),
                    outcome(
                        "reserved",
                        "capacity.reserved",
                        "capacity:*",
                        "capacity.reserve",
                        ["capacity.reserve"],
                    ),
                    outcome(
                        "send_message",
                        "communication.message.queued",
                        "thread:*",
                        "communication.message.send",
                        ["communication.message.send", "capacity.reserve"],
                    ),
                ],
            ),
        ),
        actor_id="npc",
    )
    action = dict(
        id="hold",
        description="预留服务资源",
        capability="capacity.reserve",
        input_schema=obj(
            {"ref": {"type": "string"}, "quantity": {"type": "integer"}},
            ["ref", "quantity"],
        ),
        payload=dict(
            resource_id="capacity:desk",
            reservation_id={"$ref": "input.ref"},
            quantity={"$ref": "input.quantity"},
        ),
        resource_ref="capacity:desk",
    )
    trigger = dict(
        id="booking-created",
        type="world_event",
        event_type="TrafficChanged",
        once=once,
        purpose="准备服务",
        delivery_delay_sec=1,
        context_sources=["current_trigger"],
        decision=dict(mode="always", prompt=""),
        recipient_ref="customer",
        thread_id="service-thread",
        channel="message",
    )
    scenario = dict(
        schema_id="lifeworld.actor-scenario",
        scenario_id="service-world-event",
        business_actions=[action],
        restriction_prompt="按事件安排服务。",
        context=dict(required_sources=[], sources=["current_trigger"]),
        dialogue_policy=dict(
            strategy="按职责处理。", on_repeated_pressure="不越权。", negotiation={}
        ),
        triggers=[trigger],
    )
    state = dict(
        active_constraints=[],
        system_prompt="",
        persona={},
        role={},
        facts={},
        objectives=[],
        responded_message_ids=[],
        sent_proactive_ids=[],
        proactive_messages=[],
        dialogue_history=[],
        fired_scenario_trigger_ids=[],
        scenario=scenario,
    )
    actor = Actor("npc", "service_worker", "服务人员", authority)
    model = Model(send=send, quantity=quantity)
    policy = LLMServicePolicy(model, scenario)
    event = ActorEventView(
        "TrafficChanged",
        {"area": "town", "congestion": 0.8},
        1,
        "2026-09-01T00:00:01+08:00",
        "world-event-1",
    )
    return actor, policy, model, state, event


def setup(*, send=False, quantity=1, once=False):
    actor, policy, model, state, event = fixture(
        send=send, quantity=quantity, once=once
    )
    world = World(seed=45)
    world.register_system(ResourceSystem(world.ctx))
    world.register_system(CapacitySystem(world.ctx))
    world.register_system(CommunicationSystem(world.ctx))
    world.get_system("capacity").add_resource("capacity:desk", "provider", "desk", 1)
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    runtime.register_policy(
        package_app_id="actor-runtime",
        actor=actor,
        policy=policy,
        permissions=runtime._permissions_for("actor-runtime", actor.authority),
        initial_state=state,
    )
    return world, runtime, model, event


def fire(runtime, event):
    registration = runtime.registry.registrations()[0]
    # This fixture declares a one-second scenario delay after an event at t=1.
    due = registration.policy.ready_at_sec(registration.state, event)
    runtime.ctx.clock.skip(max(0, due - runtime.ctx.clock.seconds()))
    runtime._enqueue_event(registration, event)
    runtime._finish_actor_queue(registration.key)


@pytest.mark.parametrize("once", [False, True])
def test_business_only_event_and_replay_keep_one_committed_effect(once):
    world, runtime, model, event = setup(once=once)
    fire(runtime, event)
    assert model.result["ok"]
    assert world.get_system("capacity").available("capacity:desk") == 0
    assert runtime.pending_messages() == []
    before = runtime.snapshot()
    runtime.restore(before)
    fire(runtime, event)
    assert len(model.calls) == 1
    assert runtime.failure_count == 0


def test_business_rejection_is_a_tool_result_and_does_not_send_success():
    world, runtime, model, event = setup(send=True, quantity=2)
    fire(runtime, event)
    assert model.result["ok"] is False
    assert world.get_system("capacity").available("capacity:desk") == 1
    assert not world.get_system("communication").messages
    assert runtime.failure_count == 0
    assert runtime.snapshot()["corrections"] == {}


def test_npc_business_message_does_not_create_main_agent_input():
    world, runtime, model, event = setup(send=True)
    fire(runtime, event)
    assert model.result["ok"] is True
    assert world.get_system("communication").messages
    assert runtime.pending_messages() == []
    runtime.restore(runtime.snapshot())
    assert runtime.pending_messages() == []


def test_business_source_evidence_survives_restore_and_source_mutation():
    _, runtime, model, event = setup()
    event.payload["reference_ref"] = "booking:one"
    fire(runtime, event)
    assert model.result["ok"]
    runtime.restore(runtime.snapshot())
    event.payload["reference_ref"] = "booking:changed"
    tool_rows = [
        row for row in runtime.interactions if row["audit"].get("participant_call")
    ]
    assert len(tool_rows) == 1
    audit = tool_rows[0]["audit"]
    assert audit["trigger_event"] == {
        "type": "TrafficChanged",
        "event_id": "world-event-1",
        "at_sec": 1,
        "payload": {"area": "town", "congestion": 0.8, "reference_ref": "booking:one"},
    }
    assert audit["participant_tool_kind"] == "bound_action"
    assert audit["world_mutated"] is True
    assert audit["tool_result"]["ok"] is True


def test_model_failure_after_success_reports_committed_effect():
    from lifeworld.actors.model import ActorModelError

    world, runtime, model, event = setup()
    original = model.run_turn

    def fail_after_commit(request, execute):
        original(request, execute)
        raise ActorModelError("provider disconnected after accepting the booking")

    model.run_turn = fail_after_commit
    fire(runtime, event)
    assert world.get_system("capacity").available("capacity:desk") == 0
    assert runtime.failure_count == 1
    assert runtime.failures[-1]["world_mutated"] is True
    assert runtime.failures[-1]["owner"] == "model_service"
