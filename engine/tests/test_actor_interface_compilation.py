"""Broken Actor/package bindings fail before a model or package is executed."""

from copy import deepcopy

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.authoring.schema import object_schema
from lifeworld.task_package.actor_interfaces import actor_interface_report


def fixture():
    query = dict(id="detail", instance_id="office", view="office.detail", payload=None)
    scenario = dict(package_observations=[query], business_actions=[])
    actors = dict(principal=dict(actor_id="resident", scenario=scenario), members=[])
    contract = dict(
        kind="query",
        input_schema=object_schema({"request_id": {"type": "string"}}, ["request_id"]),
        output_schema=object_schema({"status": {"type": "string"}}, ["status"]),
    )
    plugins = [
        dict(
            instance_id="office",
            service_exports={"office.detail": contract},
            binding=dict(
                actor_grants=[
                    dict(
                        actor_id="resident",
                        policy_id="principal.llm",
                        commands=[],
                        views=["office.detail"],
                    )
                ]
            ),
        )
    ]
    return actors, plugins


def test_parameterized_detail_is_available_without_inventing_prefetch_arguments():
    actors, plugins = fixture()
    original = deepcopy((actors, plugins))
    report = actor_interface_report(actors, plugins)
    detail = report[0]["interfaces"][0]
    assert not detail["prefetch"]
    assert detail["output_schema"]["required"] == ["status"]
    assert (actors, plugins) == original


@pytest.mark.parametrize(
    "broken", ["instance", "identity", "policy", "publication", "kind", "arguments"]
)
def test_declared_query_requires_all_links(broken):
    actors, plugins = fixture()
    query = actors["principal"]["scenario"]["package_observations"][0]
    grant = plugins[0]["binding"]["actor_grants"][0]
    if broken == "instance":
        query["instance_id"] = "other-office"
    elif broken == "identity":
        grant["actor_id"] = "someone-else"
    elif broken == "policy":
        grant["policy_id"] = "actor.llm-service"
    elif broken == "publication":
        plugins[0]["service_exports"] = {}
    elif broken == "kind":
        plugins[0]["service_exports"]["office.detail"]["kind"] = "command"
    else:
        query["payload"] = {}
    with pytest.raises(AppPackageError):
        actor_interface_report(actors, plugins)


def test_service_member_uses_its_own_policy_and_declared_observations():
    actors, plugins = fixture()
    member = dict(
        actor_id="clerk",
        attributes=dict(
            package_observations=deepcopy(
                actors["principal"]["scenario"]["package_observations"]
            )
        ),
        policy=dict(type="llm_service", scenario=dict(business_actions=[])),
    )
    actors["members"] = [member]
    with pytest.raises(AppPackageError, match="clerk.*publisher"):
        actor_interface_report(actors, plugins)
    plugins[0]["binding"]["actor_grants"].append(
        dict(
            actor_id="clerk",
            policy_id="actor.llm-service",
            commands=[],
            views=["office.detail"],
        )
    )
    assert len(actor_interface_report(actors, plugins)) == 2


def test_bound_command_input_is_checked_against_publisher():
    actors, plugins = fixture()
    schema = object_schema({"request_id": {"type": "string"}}, ["request_id"])
    plugins[0]["service_exports"]["office.approve"] = dict(
        kind="command", input_schema=schema, output_schema=object_schema({})
    )
    plugins[0]["binding"]["actor_grants"][0]["commands"] = ["office.approve"]
    action = dict(
        id="approve",
        instance_id="office",
        capability="office.approve",
        input_schema=schema,
        payload={"request_id": {"$ref": "input.request_id"}},
    )
    actors["principal"]["scenario"]["business_actions"] = [action]
    actor_interface_report(actors, plugins)
    action["payload"]["request_id"] = 9
    with pytest.raises(AppPackageError):
        actor_interface_report(actors, plugins)
