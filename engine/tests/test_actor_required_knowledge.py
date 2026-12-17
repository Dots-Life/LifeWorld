"""The actor's actual decision input retains required knowledge per trigger."""

from copy import deepcopy

import pytest

from lifeworld.actors.authority import ActorAuthority
from lifeworld.actors.harness_policy import LLMPrincipalPolicy
from lifeworld.actors.protocol import Actor, ActorEventView, ActorObservation
from lifeworld.actors.scenario import scenario_context
from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package.actor_scenario_schema import validate_actor_scenario
from worldengine_sdk.roles import user_role


def fixture():
    config = user_role("owner", ["identity"])["config"]
    config["facts"] = {
        "appointment": "照片必须改至2026-10-10 10:00；下载任务由助理完成。"
    }
    config["objectives"] = ["按原委托归档全部原件"]
    config["persona"] = {"identity": {"name": "王宁"}}
    state = {
        **config,
        "active_constraints": [],
        "asks": [],
        "dialogue_history": [],
        "proactive_messages": [],
        "sent_proactive_ids": [],
        "constraint_revisions": [],
        "fired_scenario_trigger_ids": [],
        "unselected_private_field": "PRIVATE",
    }
    actor = Actor(
        "owner",
        "principal",
        "王宁",
        ActorAuthority.from_dict(config["authority"], actor_id="owner"),
    )
    event = ActorEventView(
        "UserMessageDelivered",
        {"message": "照片不用改了吧，表格你自己下载。"},
        0,
        "2026-09-29T09:00:00+08:00",
        "question",
    )
    return config, state, actor, event


def test_model_request_contains_authorized_facts_without_unioning_private_sources():
    config, state, actor, event = fixture()
    policy = LLMPrincipalPolicy(None, config["scenario"])
    view = ActorObservation(
        policy.manifest,
        actor,
        event,
        state,
        {"organization_private": {"secret": "PRIVATE"}},
        0,
    )
    sent = policy.context(view)["context"]
    assert sent["facts"] == config["facts"]
    assert sent["objectives"] == config["objectives"]
    assert sent["active_constraints"] == []
    assert "PRIVATE" not in str(sent)
    assert "verifier" not in sent
    # An independent trigger can still deliberately omit optional knowledge;
    # the runtime never unions every globally authorized source into its view.
    subset = deepcopy(state)
    subset["scenario"]["context"]["required_sources"] = []
    projected = scenario_context(
        subset, view, trigger_config={"context_sources": ["current_trigger"]}
    )
    assert "facts" not in projected and "persona" not in projected


def test_missing_required_trigger_knowledge_is_rejected_at_compile_and_request():
    config, state, actor, event = fixture()
    trigger = config["scenario"]["triggers"][0]
    trigger["context_sources"].remove("facts")
    with pytest.raises(AppPackageError, match="omits required role knowledge"):
        validate_actor_scenario(config["scenario"])
    with pytest.raises(ValueError, match="omitted required role knowledge"):
        scenario_context(
            state,
            ActorObservation(None, actor, event, state, {}, 0),
            trigger_config=trigger,
        )
