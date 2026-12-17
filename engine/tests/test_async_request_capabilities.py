"""Public async requests preserve principals, resource scopes and result privacy."""

from copy import deepcopy

import pytest

from lifeworld.authoring.contracts import capability
from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin, PluginError


def request(**overrides):
    payload = dict(
        ref="office:a",
        description="材料审核",
        resolve_at_sec=100,
        resolve_payload={"status": "approved", "secret": "future decision"},
        notify_on_resolve=False,
        notification_text="",
        interrupt=None,
        depends_on=[],
    )
    payload.update(overrides)
    return payload


def install(world, app="office", resources=None):
    plugin = Plugin()
    for operation in ("submit", "respond", "cancel"):

        def register(operation):
            @plugin.command("test." + operation)
            def execute(ctx, req):
                with ctx.transaction() as tx:
                    result = tx.command("async.request." + operation, req.payload)
                    return tx.finish(result)

        register(operation)

    @plugin.query("test.read")
    def read(ctx, req):
        return ctx.query("async.request.read", req.payload)

    return install_plugin(
        world,
        plugin,
        package_id="test-office",
        instance_id=app,
        binding={"app_id": app, "resources": resources or {}},
    )


def test_sdk_cannot_reassign_lifecycle_or_modify_a_foreign_apps_request():
    world = World()
    a, b = install(world), install(world, "other")
    assert a.command("test.submit", request(), actor_id="resident") == {
        "ref": "office:a",
        "status": "pending",
    }
    action = world.async_queue.get("office:a")
    assert action.app_id == "office" and action.user_ref == "resident"
    assert action.revision == 1 and action.submitted_at_sec == world.clock.seconds()
    for runtime, actor in ((b, "resident"), (a, "another-person")):
        with pytest.raises(PluginError) as exc:
            runtime.command(
                "test.cancel",
                {"ref": action.ref, "expected_revision": 1},
                actor_id=actor,
            )
        assert exc.value.code == "async_owner_mismatch"
    assert world.async_queue.get(action.ref) == action
    assert world.kernel.status == "RUNNING"


@pytest.mark.parametrize(
    "extra",
    [
        {"app_id": "other"},
        {"user_ref": "other"},
        {"revision": 5},
        {"submitted_at_sec": 50},
        {"result": {"status": "approved"}},
        {"status": "resolved"},
    ],
)
def test_owner_rejects_forged_identity_and_lifecycle_fields(extra):
    world = World()
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "async.request.submit",
                request(**extra),
                source="app:office",
                actor_ref="resident",
            ),
        )
    )
    assert not result.ok and result.error_code == "invalid_async_request"
    assert not world.async_queue.all_pending()
    assert world.kernel.status == "RUNNING"


@pytest.mark.parametrize(
    "source,actor",
    [
        ("system:organizations", "resident"),
        ("app:", "resident"),
        ("app:office", ""),
        ("app:office", "organization:office"),
    ],
)
def test_package_request_does_not_acquire_another_principal(source, actor):
    world = World()
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "async.request.submit", request(), source=source, actor_ref=actor
            ),
        )
    )
    assert not result.ok and result.error_code == "async_principal_required"
    assert world.kernel.status == "RUNNING"


def test_package_resources_are_checked_from_payload_not_only_routing_label():
    world = World()
    runtime = install(world, resources={"async.request.submit": ["async:allowed"]})
    before = world.kernel.event_store.position
    with pytest.raises(PluginError) as exc:
        runtime.command("test.submit", request(), actor_id="resident")
    assert exc.value.code == "resource_binding_mismatch"
    assert world.kernel.event_store.position == before
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "async.request.submit",
                request(),
                source="app:office",
                actor_ref="resident",
                aggregate_ref="async:allowed",
            ),
        )
    )
    assert not result.ok and result.error_code == "invalid_async_request"


def test_pending_read_hides_script_answers_and_material_keys_then_reveals_result():
    world = World()
    runtime = install(world)
    runtime.command(
        "test.submit",
        request(
            interrupt={
                "kind": "evidence",
                "at_sec": 10,
                "prompt": "请提交复核材料",
                "accepts": ["private-proof-key"],
                "delay_sec": 20,
            }
        ),
        actor_id="resident",
    )

    def read(actor="resident"):
        result = runtime.query("test.read", {"ref": "office:a"}, actor_id=actor)
        capability("async.request.read").validate_output(result)
        return result["action"]

    before = deepcopy(world.async_queue.snapshot())
    position = world.kernel.event_store.position
    result = read()
    assert result["result"] is None and result["interrupt"] is None
    assert set(result) == {
        "ref",
        "description",
        "status",
        "submitted_at_sec",
        "revision",
        "result",
        "interrupt",
    }
    assert read("other") is None
    assert read("") is None
    assert world.async_queue.snapshot() == before
    assert world.kernel.event_store.position == position
    world.settle_until(10)
    result = read()
    assert result["interrupt"] == {"kind": "evidence", "prompt": "请提交复核材料"}
    with pytest.raises(PluginError) as exc:
        runtime.command(
            "test.respond",
            {
                "ref": "office:a",
                "token": "wrong",
                "expected_revision": result["revision"],
            },
            actor_id="resident",
        )
    assert exc.value.code == "async_response_not_accepted"
    runtime.command(
        "test.respond",
        {
            "ref": "office:a",
            "token": "private-proof-key",
            "expected_revision": result["revision"],
        },
        actor_id="resident",
    )
    assert read()["result"] is None
    world.settle_until(120)
    assert read()["result"] == {"status": "approved", "secret": "future decision"}
    assert read()["interrupt"] is None
    assert world.kernel.status == "RUNNING"


def test_public_response_cannot_rewrite_a_fixed_future_decision():
    world = World()
    runtime = install(world)
    runtime.command(
        "test.submit",
        request(
            interrupt={
                "kind": "evidence",
                "at_sec": 0,
                "prompt": "提交材料",
                "accepts": [],
                "delay_sec": 20,
            }
        ),
        actor_id="resident",
    )
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "async.request.respond",
                {
                    "ref": "office:a",
                    "expected_revision": 1,
                    "token": "evidence",
                    "result_updates": {"status": "approved"},
                },
                source="app:office",
                actor_ref="resident",
            ),
        )
    )
    assert not result.ok and result.error_code == "invalid_async_request"
    assert world.async_queue.get("office:a").revision == 1


def test_stale_cancellation_and_duplicate_submission_reject_without_replacing_request():
    world = World()
    runtime = install(world)
    runtime.command("test.submit", request(), actor_id="resident")
    for operation, payload, expected in [
        ("submit", request(), "async_reference_exists"),
        (
            "cancel",
            {"ref": "office:a", "expected_revision": 2},
            "async_revision_conflict",
        ),
    ]:
        with pytest.raises(PluginError) as exc:
            runtime.command("test." + operation, payload, actor_id="resident")
        assert exc.value.code == expected
    assert world.async_queue.get("office:a").revision == 1
    assert world.kernel.status == "RUNNING"


def test_native_app_read_grant_cannot_use_an_allowed_route_to_read_another_ref():
    from lifeworld.apps.kernel_protocol import (
        AppPermissionProfile,
        KernelCapabilityGrant,
        KernelPort,
    )

    world = World()
    runtime = install(world)
    runtime.command("test.submit", request(), actor_id="resident")
    port = KernelPort(
        world.kernel,
        AppPermissionProfile(
            "office",
            (
                KernelCapabilityGrant(
                    "async.request.read", resources=("async:allowed",)
                ),
            ),
        ),
        "resident",
    )
    result = port.query(
        "async.request.read", {"ref": "office:a"}, resource_ref="async:allowed"
    )
    assert not result.ok and result.error_code == "invalid_async_request"
    assert world.kernel.status == "RUNNING"
