"""Real App runtime services cannot impersonate other backends or a controller."""

from types import SimpleNamespace

import pytest

from lifeworld.apps.async_port import AppAsyncPort
from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    KernelCapabilityGrant,
    CapabilityDenied,
)
from lifeworld.apps.runtime_services import AppClock, AppRandom
from lifeworld.core.async_actions import PendingAction
from lifeworld.core.world import World
from lifeworld.plugins.port import PluginPort
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin, PluginError


def test_async_adapter_filters_future_private_state_and_rejects_impersonation():
    world = World(seed=17)
    world.async_queue.submit(
        PendingAction(
            "first", "first-app", "First", 0, 100, {"future": "private"}, "resident"
        )
    )
    world.async_queue.submit(
        PendingAction(
            "second", "second-app", "Second", 0, 100, {"future": "other"}, "resident"
        )
    )
    profile = AppPermissionProfile(
        "first-app", (KernelCapabilityGrant("async.request.*"),)
    )
    port = AppAsyncPort(world.async_queue, profile, lambda: "resident")
    assert set(port.actions) == {"first"} and port.get("second") is None
    position = world.kernel.event_store.position
    with pytest.raises(CapabilityDenied):
        port.cancel("second", app_id="second-app", user_ref="resident")
    with pytest.raises(CapabilityDenied):
        port.submit(
            PendingAction("forged", "second-app", "Forged", 0, 100, {}, "resident")
        )
    assert world.kernel.event_store.position == position
    assert world.async_queue.get("second").status == "pending"
    assert not hasattr(port, "settle")


def test_clock_has_no_advance_and_randomness_is_scoped_to_the_app():
    world = World(seed=17)
    clock = AppClock(world.clock)
    assert clock.seconds() == world.clock.seconds()
    for name in ("skip", "skip_to", "rebase", "start", "resume_wall"):
        assert not hasattr(clock, name)
    rng = AppRandom(world.rng, "first-app")
    assert rng.stream("first-app") is world.rng.stream("first-app")
    with pytest.raises(CapabilityDenied):
        rng.stream("second-app")


def office():
    plugin = Plugin()
    schema = {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }

    @plugin.view(
        "office.read", source_name="Office", input_schema=schema, output_schema=schema
    )
    def read(ctx, request):
        return {}

    return plugin


def test_app_requires_both_its_grant_and_the_organization_export():
    world = World(seed=17)
    world.ctx.current_user = "resident"
    schema = {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    install_plugin(
        world,
        office(),
        package_id="office",
        binding={"app_interfaces": {"reader": {"query": ["office.read"]}}},
    )
    world.ctx._apps["reader"] = SimpleNamespace(
        _permission_profile=AppPermissionProfile("reader"),
        _organization_binding={
            "instance_refs": ["office"],
            "service_bindings": {"office.read": "office"},
        },
        _package_manifest=SimpleNamespace(
            service_requirements={
                "office.read": {
                    "operation": "office.read",
                    "kind": "query",
                    "input_schema": schema,
                    "output_schema": schema,
                }
            }
        ),
    )
    with pytest.raises(PluginError, match="installed App has no grant"):
        PluginPort(world.ctx, "reader").query("office", "office.read", {})
    world.ctx._apps["reader"]._permission_profile = AppPermissionProfile(
        "reader", (KernelCapabilityGrant("office.read", ("plugin:office",)),)
    )
    assert PluginPort(world.ctx, "reader").query("office", "office.read", {}) == {}
    world.ctx._apps["other"] = SimpleNamespace(
        _permission_profile=AppPermissionProfile(
            "other", (KernelCapabilityGrant("office.read", ("plugin:office",)),)
        ),
        _organization_binding={
            "instance_refs": ["office"],
            "service_bindings": {"office.read": "office"},
        },
        _package_manifest=SimpleNamespace(
            service_requirements={
                "office.read": {
                    "operation": "office.read",
                    "kind": "query",
                    "input_schema": schema,
                    "output_schema": schema,
                }
            }
        ),
    )
    with pytest.raises(PluginError, match="has not exported"):
        PluginPort(world.ctx, "other").query("office", "office.read", {})
