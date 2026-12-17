"""A role can query authorized detail without fabricating a prefetch argument."""

from copy import deepcopy
import json
from uuid import uuid4

import pytest

from lifeworld.actors import ActorRuntime
from lifeworld.actors.observation_schema import validate_observation_declarations
from lifeworld.authoring.schema import object_schema
from lifeworld.core.world import World
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin
from worldengine_sdk.roles import user_role


def build(payload, *, published=True):
    world = World(seed=45)
    reads = []
    plugin = Plugin()

    @plugin.view(
        "office.detail",
        source_name="My request detail",
        input_schema=object_schema({"request_id": {"type": "string"}}, ["request_id"]),
        output_schema=object_schema({"status": {"type": "string"}}, ["status"]),
    )
    def detail(ctx, request):
        reads.append((request.actor_id, request.payload["request_id"]))
        return {"status": "pending"}

    install_plugin(
        world,
        plugin,
        package_id="office",
        binding={
            "actor_grants": [
                {
                    "actor_id": "resident",
                    "policy_id": "principal.llm",
                    "commands": [],
                    "views": ["office.detail"] if published else [],
                }
            ]
        },
    )
    declaration = {
        "id": "detail",
        "instance_id": "office",
        "view": "office.detail",
        "payload": payload,
    }
    config = user_role("resident", [], package_observations=[declaration])["config"]
    config.update(
        actor_id="resident", strategy_mode="llm", rules=[], preferences={}, persona={}
    )
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    runtime.configure_principal(actor_id="resident", display_name="User", config=config)
    return world, runtime, reads


def test_on_demand_parameterized_query_is_available_without_eager_read():
    world, runtime, reads = build(None)

    class Model:
        def run_turn(self, request, execute):
            current = json.loads(request["input"])
            assert current["context"]["visible_observations"]["packages"] == {}
            assert reads == []
            tool = next(
                t for t in request["tools"] if "office.detail" in t["description"]
            )
            result = execute(
                {
                    "call_id": str(uuid4()),
                    "native_id": str(uuid4()),
                    "name": tool["name"],
                    "arguments": {"request_id": "request-7"},
                }
            )
            assert result == {"ok": True, "result": {"status": "pending"}}
            execute(
                {
                    "call_id": str(uuid4()),
                    "native_id": str(uuid4()),
                    "name": "notify_assistant",
                    "arguments": {"text": "还在处理中。"},
                }
            )
            return {
                "text": "（小结）申请还在处理。",
                "turn_id": request["turn_id"],
                "session_id": "fixture",
            }

    runtime.registry.registrations()[0].policy.model = Model()
    runtime.ask("resident", "查一下我的申请", request_id="detail")
    assert reads == [("resident", "request-7")]
    restored, _, _ = build(None)
    restored.restore(world.snapshot())


def test_on_demand_query_still_requires_publisher_authority():
    with pytest.raises(
        (ValueError, PermissionError), match="authoriz|grant|allow|caller"
    ):
        build(None, published=False)


def test_explicit_prefetch_arguments_are_validated():
    with pytest.raises(ValueError):
        build({})
    _, _, reads = build({"request_id": "request-7"})
    assert reads == []  # registration validates; a turn performs the prefetch
    row = {
        "id": "detail",
        "instance_id": "office",
        "view": "office.detail",
        "payload": [],
    }
    with pytest.raises(ValueError, match="prefetch"):
        validate_observation_declarations([deepcopy(row)])


def test_generated_roles_retain_all_publisher_queries_in_installed_packages():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "content/living-scenarios"
    for task in (root / "tasks").glob("*/task.json"):
        manifest = json.loads(task.read_text())
        for actor in manifest["actors"]["instances"]:
            observations = actor["attributes"]["package_observations"]
            actual = {(o["instance_id"], o["view"]) for o in observations}
            for package in {o["instance_id"] for o in observations}:
                source = json.loads(
                    (root / "software" / package / "worldengine.json").read_text()
                )
                for grant in source["binding"]["actor_grants"]:
                    if (
                        grant["actor_id"] == actor["actor_id"]
                        and grant["policy_id"] == "actor.llm-service"
                    ):
                        assert {(package, query) for query in grant["views"]} <= actual
