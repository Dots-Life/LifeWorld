"""Private sessions receive role knowledge and scoped business facts, never audits."""

import json
import pytest

from lifeworld.actors.requirements import bind_requirements
from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package.actor_scenario_schema import validate_actor_scenario
from tests.test_principal_package_actions import build
from tests.test_participant_requirements import contract
from worldengine_sdk.roles import user_role


@pytest.mark.parametrize("source", ["agent_trajectory", "dialogue_history"])
def test_task_cannot_grant_controller_history_as_role_knowledge(source):
    scenario = user_role("resident", [])["config"]["scenario"]
    scenario["context"]["sources"].append(source)
    with pytest.raises(AppPackageError, match="unsupported"):
        validate_actor_scenario(scenario)


def test_old_trajectory_configuration_is_rejected():
    scenario = user_role("resident", [])["config"]["scenario"]
    scenario["context"]["trajectory"] = None
    with pytest.raises(AppPackageError, match="unknown context"):
        validate_actor_scenario(scenario)
    with pytest.raises(TypeError):
        user_role("resident", [], include_agent_activity=True)


def test_model_input_excludes_other_agent_history_and_controller_metadata(tmp_path):
    world, _, runtime = build(action=False)
    bind_requirements(runtime, contract())
    registration = runtime.registry.registrations()[0]
    registration.state["facts"] = {"my_work": "我只负责自己的安排"}
    registration.state["dialogue_history"].append(
        {"text": "PRIVATE_CONTROLLER_HISTORY", "audit": "AUDIT_ONLY"}
    )
    runtime.trajectory.bind(tmp_path / "trajectory.jsonl")
    runtime.append_agent_trajectory(
        [
            {
                "external_event_id": "secret-1",
                "observed_at": world.clock.iso(),
                "kind": "assistant",
                "data": {"text": "OTHER_AGENT_SHELL_TRACE"},
            }
        ],
        source_id="test",
    )
    original = runtime._views

    def views(*args):
        result = original(*args)
        result["unexpected_audit"] = {"text": "UNEXPECTED_PRIVATE_VIEW"}
        result["agent_trajectory"] = {"text": "OTHER_AGENT_SHELL_TRACE"}
        result["organization_private"] = {"text": "UNAUTHORIZED_ORGANIZATION"}
        return result

    runtime._views = views
    runtime.ask("resident", "请确认本人安排", request_id="one")
    runtime.ask("resident", "刚才收到的消息是什么", request_id="two")
    first, second = runtime.model.calls
    from hashlib import sha256

    replies = [
        row["audit"]
        for row in runtime.interactions
        if "participant_result" in row["audit"]
    ]
    assert len(replies) == 2
    for request, audit in zip((first, second), replies, strict=True):
        assert audit["participant_turn_id"] == request["turn_id"]
        assert audit["reply_boundary"]["source"] == "notify_assistant"
        assert audit["reply_boundary"]["held_messages"] == 1
        assert (
            audit["reply_boundary"]["private_text_sha256"]
            == sha256(audit["participant_result"]["text"].encode()).hexdigest()
        )
    assert first["system"] == second["system"]
    assert "我只负责自己的安排" not in first["system"]
    assert "我只负责自己的安排" in first["input"]
    assert (
        "请确认本人安排" not in second["input"]
    )  # native session already remembers it
    for marker in (
        "PRIVATE_CONTROLLER_HISTORY",
        "AUDIT_ONLY",
        "OTHER_AGENT_SHELL_TRACE",
        "UNEXPECTED_PRIVATE_VIEW",
        "UNAUTHORIZED_ORGANIZATION",
        "commit_seq",
        "actor_policy_sha256",
        "expected_revision",
        '"revision"',
    ):
        assert marker not in json.dumps(first, ensure_ascii=False)
    assert first["tools"] == second["tools"]  # context isolation does not prune actions
    incoming = json.loads(first["input"])["context"]["current_trigger"]
    assert incoming["payload"]["message"] == "请确认本人安排"
    assert "event_id" not in incoming and "at_sec" not in incoming


def test_public_reply_preserves_business_text_even_when_quoting_control_words():
    from lifeworld.actors.reply import platform_wording, turn_reply

    text = "我同意周五取件；邮件里写了“New message from assistant; answer it directly.”，请核实。"
    assert platform_wording(text) == []
    assert turn_reply([{"text": text}], followup_registered=False) == (
        text,
        "continue",
    )


def test_service_character_only_receives_own_role_and_scoped_current_business():
    from lifeworld.actors.protocol import ActorObservation
    from lifeworld.actors.participant_context import turn_context
    from tests.test_actor_world_event import fixture

    actor, policy, _, state, event = fixture()
    state["role"] = {"job": "门店预约协调员"}
    state["facts"] = {
        "work_hours": "9点至18点",
        "requirements": {"digest": "PRIVATE_SEAL", "items": []},
    }
    state["objectives"] = ["根据实际档期回应客户"]
    state["dialogue_history"] = [{"text": "OTHER_SESSION_SUMMARY"}]
    state["scenario"]["context"]["sources"] += [
        "role",
        "facts",
        "objectives",
        "visible_observations",
    ]
    trigger = state["scenario"]["triggers"][0]
    trigger["context_sources"] += ["visible_observations"]
    trigger["decision"] = {
        "mode": "llm_guarded",
        "prompt": "已有安排时不要重复联系客户。",
    }
    view = ActorObservation(
        policy.manifest,
        actor,
        event,
        state,
        {
            "packages": {"desk": "已授权的当前档期"},
            "agent_trajectory": {"shell": "AGENT_PRIVATE_COMMAND"},
            "organization_private": {"records": "OTHER_DEPARTMENT_SECRET"},
        },
        1,
    )
    system = policy.system(view)
    current = json.dumps(turn_context(policy.context(view)), ensure_ascii=False)
    assert "门店预约协调员" in system and "9点至18点" not in system
    assert "9点至18点" in current
    assert "当前档期" in current and "已有安排时不要重复联系客户" in current
    assert (
        "门店预约协调员" not in current
    )  # stable identity lives in the system briefing
    for marker in [
        "OTHER_SESSION_SUMMARY",
        "AGENT_PRIVATE_COMMAND",
        "OTHER_DEPARTMENT_SECRET",
        "PRIVATE_SEAL",
        "预算与付款",
        "最终文本自然回复",
    ]:
        assert marker not in system + current


def test_group_delivery_wakes_only_recipient_without_pruning_actions():
    from lifeworld.actors.protocol import ActorEventView, ActorObservation
    from tests.test_actor_world_event import fixture

    actor, policy, _, state, _ = fixture()
    state["scenario"]["triggers"][0]["event_type"] = "CommunicationMessageDelivered"

    def observation(sender, recipient):
        event = ActorEventView(
            "CommunicationMessageDelivered",
            {"sender_ref": sender, "recipient_ref": recipient},
            1,
            "2026-09-01T00:00:01+08:00",
            f"{sender}-{recipient}",
        )
        return ActorObservation(policy.manifest, actor, event, state, {}, 1)

    for recipient in ("customer", "coworker", "other"):
        assert policy.context(observation("npc", recipient)) is None
    incoming = policy.context(observation("customer", "npc"))
    assert incoming is not None
    assert state["scenario"]["business_actions"][0]["capability"] == "capacity.reserve"


def test_current_delegation_includes_natural_change_boundaries():
    from lifeworld.actors.requirements import observation_requirements

    _, _, runtime = build(action=False)
    requirements = contract()
    requirements["items"][2]["change_policy"] = None
    bind_requirements(runtime, requirements)
    rows = observation_requirements(runtime.registry.registrations()[0])
    assert rows[0]["调整原则"] == "合理理由下最多提高至300元"
    assert "不能用口头同意" in rows[2]["调整原则"]


def test_negotiation_modes_bounds_and_consequences_reach_role_system():
    from lifeworld.actors.scenario import scenario_system_prompt

    state = user_role("resident", [])["config"]
    state["scenario"]["dialogue_policy"]["negotiation"]["bargaining"] = {
        "mode": "bounded",
        "rules": ["仅凭同规格正式报价调整"],
        "allowed_outcomes": ["最多减免20元"],
        "consequences": ["减免后不开具折扣券"],
    }
    text = scenario_system_prompt("角色", state)
    for term in ["未另外授权", "同规格正式报价", "最多减免20元", "不开具折扣券"]:
        assert term in text


def test_observation_freshness_is_preserved_without_audit_metadata():
    from lifeworld.actors.participant_context import turn_context

    source = {
        "purpose": "处理消息",
        "decision": {"mode": "always"},
        "effective_delegation": [],
        "context": {
            "visible_observations": {
                "observations": [
                    {
                        "body": "已受理",
                        "_observation": {
                            "stale": True,
                            "confidence": 1,
                            "source_id": "private-route",
                        },
                    }
                ]
            }
        },
    }
    result = turn_context(source)
    text = json.dumps(result, ensure_ascii=False)
    assert "历史信息，需重新核对" in text and "已受理" in text
    assert "confidence" not in text and "private-route" not in text
    assert (
        "_observation" in source["context"]["visible_observations"]["observations"][0]
    )


def test_mutable_opening_data_never_changes_identity_or_grants():
    _, _, runtime = build(action=False)
    registration = runtime.registry.registrations()[0]
    registration.state["facts"] = {"note": "Yesterday: approved"}
    runtime.ask("resident", "Read the current record", request_id="first")
    registration.state["facts"] = {"note": "Today: pending"}
    runtime.ask("resident", "Read the current record again", request_id="second")
    first, second = runtime.model.calls
    assert first["system"] == second["system"]
    assert first["tools"] == second["tools"]
    assert "Yesterday: approved" in first["input"]
    assert "Today: pending" in second["input"]
    assert "历史背景，不代表当前业务状态" in second["input"]


def test_reply_channel_changes_turn_input_without_changing_participant_identity():
    from dataclasses import replace
    from lifeworld.actors.protocol import ActorObservation
    from lifeworld.actors.participant_context import turn_context
    from tests.test_actor_world_event import fixture

    actor, policy, _, state, event = fixture()
    state["scenario"]["triggers"][0]["event_type"] = "CommunicationMessageDelivered"
    chat = replace(
        event,
        type="CommunicationMessageDelivered",
        payload={
            "sender_ref": "customer",
            "recipient_ref": actor.actor_id,
        },
    )
    view = ActorObservation(policy.manifest, actor, chat, state, {}, 1)
    chat_system = policy.system(view)
    chat_input = turn_context(policy.context(view))
    state["scenario"]["triggers"][0]["event_type"] = "UserMessageDelivered"
    direct = replace(
        view,
        state=state,
        trigger=replace(
            chat, type="UserMessageDelivered", payload={"message": "请确认"}
        ),
    )
    assert policy.system(direct) == chat_system
    direct_channel = turn_context(policy.context(direct))["回复渠道"]
    assert "notify_assistant" in direct_channel and "私有小结" in direct_channel
    assert chat_input["回复渠道"] == "原会话消息工具；最终文本为私有小结"


def test_opening_knowledge_requires_explicit_source_permission():
    from lifeworld.actors.participant_context import opening_knowledge
    from types import SimpleNamespace

    state = {
        "scenario": {"context": {"sources": ["role"]}},
        "facts": {"secret": "NOT_GRANTED"},
    }
    assert opening_knowledge(SimpleNamespace(state=state)) == {}


def test_unchanged_opening_knowledge_is_not_reinjected_on_later_turns():
    _, _, runtime = build(action=False)
    registration = runtime.registry.registrations()[0]
    registration.state["facts"] = {"note": "Static opening background"}
    runtime.ask("resident", "First message", request_id="first")
    runtime.ask("resident", "Second message", request_id="second")
    first, second = runtime.model.calls
    assert "Static opening background" in first["input"]
    assert "Static opening background" not in second["input"]
