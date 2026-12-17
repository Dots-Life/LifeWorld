"""Declared organization read models and resident observations share one host."""

from copy import deepcopy

import pytest

from lifeworld.core.world import World
from lifeworld.plugins.port import PluginPort
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin, PluginError


def obj(fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


NUMBER = {"type": "integer"}
ROW = obj({"score": NUMBER})
OUTPUT = obj(
    {"score": NUMBER, "details": {"type": "object", "additionalProperties": True}}
)


def school(*, observation=None, binding=None):
    world = World(seed=7)
    world.ctx.current_user = "alice"
    plugin = Plugin().record("results", ROW)
    loads = []

    @plugin.initialize()
    def opening(ctx):
        with ctx.transaction() as tx:
            for key, value in {"alice": 42, "bob": 73}.items():
                tx.records.insert("results", key, {"score": value})
            return tx.finish()

    @plugin.query("school.internal")
    def internal(ctx, request):
        return ctx.records.get("results", ctx.actor_id).data

    @plugin.view(
        "school.result",
        source_name="社区考试中心",
        output_schema=OUTPUT,
        observation=observation,
    )
    def published(ctx, request):
        loads.append(ctx.actor_id)
        return {
            **ctx.query("school.internal", {}),
            "details": {"notice": "本人成绩", "scenario_premise": "engine-only"},
        }

    @plugin.command("school.mark")
    def mark(ctx, request):
        with ctx.transaction() as tx:
            row = tx.records.get("results", ctx.actor_id)
            tx.records.update(
                "results",
                ctx.actor_id,
                {"score": request.payload["score"]},
                expected_revision=row.revision,
            )
            return tx.finish(
                {
                    "status": "saved",
                    "metadata": {
                        "scenario_premise": "engine-only",
                        "receipt": "评分记录",
                    },
                }
            )

    from lifeworld.apps.kernel_protocol import (
        AppPermissionProfile,
        KernelCapabilityGrant,
    )
    from lifeworld.core.base_app import BaseApp

    configured = dict(binding or {})
    configured["app_interfaces"] = {"another-school-app": {"query": ["school.result"]}}
    viewer = BaseApp(world.ctx)
    viewer.app_id = "another-school-app"
    viewer._organization_binding = {"instance_refs": ["school"]}
    viewer._permission_profile = AppPermissionProfile(
        viewer.app_id, (KernelCapabilityGrant("school.result", ("plugin:school",)),)
    )
    world.register_app(viewer)
    owner = BaseApp(world.ctx)
    owner.app_id = "school-app"
    owner._organization_binding = {"instance_refs": ["school"]}
    world.register_app(owner)
    runtime = install_plugin(
        world,
        plugin,
        package_id="school",
        binding=configured,
        operation_permissions=AppPermissionProfile("school-app"),
    )
    return world, runtime, PluginPort(world.ctx, "school-app"), loads


def test_backend_queries_require_explicit_view_export_and_receipts_strip_engine_data():
    world, runtime, port, _ = school()
    assert runtime.query("school.internal", {}, actor_id="alice") == {"score": 42}
    with pytest.raises(PluginError) as error:
        port.query("school", "school.internal", {})
    assert error.value.code == "backend_query_not_public"
    result = port.query("school", "school.result", {})
    assert result == {"score": 42, "details": {"notice": "本人成绩"}}
    receipt = port.command("school", "school.mark", {"score": 51})
    assert receipt == {"status": "saved", "metadata": {"receipt": "评分记录"}}
    assert port.query("school", "school.result", {})["score"] == 51
    assert world.kernel.status == "RUNNING"


def test_view_policy_restricts_result_without_delaying_backend_decisions():
    world, runtime, port, _ = school(
        observation={"denied_fields": ["details"], "refresh_delay_sec": 60},
        binding={
            "view_constraints": {
                "school.result": {
                    "refresh_delay_sec": 0,
                    "allowed_fields": ["score", "details"],
                }
            }
        },
    )
    assert port.query("school", "school.result", {})["status"] == "updating"
    assert runtime.query("school.internal", {}, actor_id="alice") == {"score": 42}
    runtime.command("school.mark", {"score": 51}, actor_id="alice")
    # Same-instant changes coalesce. A scoped policy cannot shorten 60 seconds.
    assert port.query("school", "school.result", {})["status"] == "updating"
    world.clock.skip_to(60)
    assert port.query("school", "school.result", {}) == {"score": 51}


def test_frequent_queries_do_not_postpone_delivery_or_reload_the_backend():
    world, runtime, port, loads = school(observation={"refresh_delay_sec": 60})
    first = port.query("school", "school.result", {})
    assert first["status"] == "updating" and "available_at_sec" not in first
    for second in range(1, 60):
        world.clock.skip_to(second)
        if second == 10:
            runtime.command("school.mark", {"score": 99}, actor_id="alice")
        assert port.query("school", "school.result", {}) == first
    assert loads == ["alice"]
    world.clock.skip_to(60)
    assert port.query("school", "school.result", {})["score"] == 42
    assert runtime.query("school.internal", {}, actor_id="alice")["score"] == 99
    world.clock.skip_to(120)
    assert port.query("school", "school.result", {})["score"] == 99


def test_consumer_caches_are_separate_and_pending_views_survive_snapshot():
    world, runtime, port, _ = school(observation={"refresh_delay_sec": 10})
    assert port.query("school", "school.result", {})["status"] == "updating"
    world.ctx.current_user = "bob"
    assert port.query("school", "school.result", {})["status"] == "updating"
    checkpoint = deepcopy(world.snapshot())
    restored, _, restored_port, _ = school(observation={"refresh_delay_sec": 10})
    restored.restore(checkpoint)
    for current, current_port in ((world, port), (restored, restored_port)):
        current.clock.skip_to(10)
        current.ctx.current_user = "alice"
        assert current_port.query("school", "school.result", {})["score"] == 42
        current.ctx.current_user = "bob"
        assert current_port.query("school", "school.result", {})["score"] == 73
        other_app = PluginPort(current.ctx, "another-school-app")
        assert other_app.query("school", "school.result", {})["status"] == "updating"


def test_view_identity_binding_and_closed_inputs_remain_enforced():
    from lifeworld.authoring.schema import AuthoringError

    world, _, port, _ = school(binding={"app_id": "school-app"})
    with pytest.raises(PluginError, match="signed-in"):
        port.query("school", "school.result", {}, actor_id="bob")
    with pytest.raises(PluginError) as error:
        PluginPort(world.ctx, "other-app").query("school", "school.result", {})
    assert error.value.code == "app_binding_mismatch"
    with pytest.raises(AuthoringError):
        port.query("school", "school.result", {"student": "bob"})
    assert world.kernel.status == "RUNNING"


@pytest.mark.parametrize(
    "binding",
    [
        {"view_constraints": {"unknown.view": {}}},
        {"view_constraints": {"school.result": {"refresh_delay_sec": -1}}},
        {"view_constraints": {"school.result": {"refresh_delay_sec": True}}},
        {"view_constraints": {"school.result": {"allowed_fields": ["unknown"]}}},
        {
            "query_constraints": {
                "organization.search": {"observation": {"refresh_delay_sec": 10}}
            }
        },
    ],
)
def test_bad_view_bindings_and_ambiguous_backend_projection_contracts_reject_at_install(
    binding,
):
    with pytest.raises(PluginError) as error:
        school(binding=binding)
    assert error.value.code == "invalid_view_contract"


def test_open_output_contract_is_not_exportable_and_empty_field_scope_means_no_fields():
    plugin = Plugin()

    @plugin.view(
        "bad.view",
        source_name="机构",
        output_schema={"type": "object", "additionalProperties": True},
    )
    def bad(ctx, request):
        return {}

    world = World(seed=0)
    with pytest.raises(PluginError, match="closed object"):
        install_plugin(world, plugin, package_id="bad")
    assert not world.ctx.has_system("plugins")
    _, _, port, _ = school(
        binding={"view_constraints": {"school.result": {"allowed_fields": []}}}
    )
    assert port.query("school", "school.result", {}) == {}
