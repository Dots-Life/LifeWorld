"""SDK calls cannot invent grants or escape the owning App through another package."""

from copy import deepcopy
import pytest
import json

from lifeworld.apps.kernel_protocol import AppPermissionProfile, KernelCapabilityGrant
from lifeworld.core.world import World
from lifeworld.domain.resources import ResourceSystem
from lifeworld.plugins.runtime import install_plugin
from lifeworld.authoring.contracts import capability
from lifeworld.authoring.schema import object_schema
from worldengine_sdk import Plugin, PluginError


def resource_world():
    world = World(seed=13)
    resources = world.register_system(ResourceSystem(world.ctx))
    resources.define("device-time", "workshop", "budget", "minute")
    resources.open_account("device-time", "buyer", 100)
    return world


def merchant():
    plugin = Plugin()

    @plugin.command(
        "merchant.purchase",
        input_schema=object_schema({"amount": {"type": "integer"}}, ("amount",)),
        output_schema=capability("resource.retire").output_schema,
    )
    def purchase(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(
                tx.command(
                    "resource.retire",
                    {
                        "amount": request.payload["amount"],
                        "resource_id": "device-time",
                        "reason": "workshop use",
                    },
                )
            )

    return plugin


BINDING = {
    "resources": {"resource.retire": ["resource:device-time"]},
    "command_constraints": {"resource.retire": {"max_amount": 80}},
}


def export(plugin, operation, kind):
    spec = (plugin.commands if kind == "command" else plugin.queries)[operation]
    return dict(
        kind=kind, input_schema=spec.input_schema, output_schema=spec.output_schema
    )


def test_missing_operation_is_denied_without_business_or_world_fault():
    world = resource_world()
    runtime = install_plugin(world, merchant(), package_id="merchant")
    before = deepcopy(world.snapshot())
    with pytest.raises(PluginError) as error:
        runtime.command("merchant.purchase", {"amount": 30}, actor_id="buyer")
    assert error.value.code == "operation_not_granted"
    assert world.snapshot() == before
    assert world.kernel.status == "RUNNING"


def test_host_app_limit_and_resource_scope_cannot_be_widened_by_backend():
    world = resource_world()
    permissions = AppPermissionProfile(
        "shop-app",
        (
            KernelCapabilityGrant(
                "resource.retire", ("resource:device-time",), {"max_amount": 20}
            ),
        ),
    )
    runtime = install_plugin(
        world,
        merchant(),
        package_id="merchant",
        binding=BINDING,
        operation_permissions=permissions,
        operation_binding={"mode": "local_personal"},
    )
    with pytest.raises(PluginError) as error:
        runtime.command("merchant.purchase", {"amount": 30}, actor_id="buyer")
    assert error.value.code == "resource_limit_exceeded"
    assert world.get_system("resources").available("device-time", "buyer") == 100
    assert runtime.command("merchant.purchase", {"amount": 20}, actor_id="buyer")
    assert world.get_system("resources").available("device-time", "buyer") == 80
    snapshot = json.loads(json.dumps(runtime.snapshot()))
    runtime.restore(snapshot)
    snapshot["operation_authority"]["permissions"]["kernel"][0]["constraints"][
        "max_amount"
    ] = 100
    with pytest.raises(ValueError, match="binding mismatch"):
        runtime.restore(snapshot)


def test_caller_app_ceiling_survives_durable_service_request():
    world = resource_world()
    provider = merchant()
    contract = export(provider, "merchant.purchase", "command")
    install_plugin(
        world,
        provider,
        package_id="merchant",
        binding={
            **BINDING,
            "service_interfaces": {"facade": {"command": ["merchant.purchase"]}},
        },
        service_exports={"merchant.purchase": contract},
    )
    facade = Plugin()

    @facade.command("facade.buy")
    def buy(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(tx.request("purchase", request.payload, key="purchase"))

    permissions = AppPermissionProfile(
        "shop-app",
        (
            KernelCapabilityGrant("merchant.purchase", ("plugin:merchant",)),
            KernelCapabilityGrant(
                "resource.retire", ("resource:device-time",), {"max_amount": 10}
            ),
        ),
    )
    runtime = install_plugin(
        world,
        facade,
        package_id="facade",
        binding={
            "resources": {"merchant.purchase": ["plugin:merchant"]},
            "service_bindings": {"purchase": "merchant"},
        },
        service_requirements={
            "purchase": {"operation": "merchant.purchase", **contract}
        },
        operation_permissions=permissions,
    )
    request = runtime.command("facade.buy", {"amount": 20}, actor_id="buyer")
    world.settle_until(0)
    assert (
        runtime.state["service_outbox"][request["request_id"]]["error"]["code"]
        == "resource_limit_exceeded"
    )
    assert world.get_system("resources").available("device-time", "buyer") == 100
    assert not world.kernel.faulted


def test_global_maximum_cannot_be_overridden_and_unused_constraint_is_rejected():
    world = resource_world()
    runtime = install_plugin(
        world,
        merchant(),
        package_id="merchant",
        binding={**BINDING, "constraints": {"max_amount": 10}},
    )
    with pytest.raises(PluginError) as error:
        runtime.command("merchant.purchase", {"amount": 20}, actor_id="buyer")
    assert error.value.code == "resource_limit_exceeded"
    with pytest.raises(PluginError) as error:
        install_plugin(
            world,
            Plugin(),
            package_id="bad",
            binding={"command_constraints": {"resource.retire": {"max_amount": 30}}},
        )
    assert error.value.code == "invalid_operation_grant"


def test_nested_query_keeps_app_ceiling_and_explicit_missing_instance_does_not_fall_through():
    world = resource_world()
    supplier = Plugin()

    @supplier.query(
        "supplier.account",
        input_schema=object_schema({}, ()),
        output_schema=object_schema({"balance": {"type": "integer"}}, ("balance",)),
    )
    def account(ctx, request):
        row = ctx.query("resource.account.read", {"resource_id": "device-time"}, resource_ref="resource:device-time")
        return {"balance": row["account"]["balance"]}

    install_plugin(
        world,
        supplier,
        package_id="supplier",
        binding={
            "resources": {"resource.account.read": ["resource:device-time"]},
            "service_interfaces": {"facade": {"query": ["supplier.account"]}},
        },
        service_exports={
            "supplier.account": export(supplier, "supplier.account", "query")
        },
    )
    facade = Plugin()

    @facade.query("facade.account")
    def forward(ctx, request):
        return ctx.query("supplier.account", {}, instance_id="supplier")

    @facade.command("facade.wrong_target")
    def wrong(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(
                tx.command(
                    "resource.retire",
                    {"amount": 5, "resource_id": "device-time", "reason": "invalid target"},
                    instance_id="absent",
                )
            )

    runtime = install_plugin(
        world,
        facade,
        package_id="facade",
        binding={
            "resources": {"supplier.account": ["plugin:supplier"]},
            "service_bindings": {"account": "supplier"},
        },
        service_requirements={
            "account": {
                "operation": "supplier.account",
                **export(supplier, "supplier.account", "query"),
            }
        },
        operation_permissions=AppPermissionProfile(
            "reader-app",
            (KernelCapabilityGrant("supplier.account", ("plugin:supplier",)),),
        ),
    )
    with pytest.raises(PluginError) as error:
        runtime.query("facade.account", {}, actor_id="buyer")
    assert error.value.code == "app_operation_not_granted"
    with pytest.raises(PluginError) as error:
        runtime.command("facade.wrong_target", {}, actor_id="buyer")
    assert error.value.code == "unknown_package_operation"
    assert world.get_system("resources").available("device-time", "buyer") == 100
    assert world.kernel.status == "RUNNING"


def test_package_credential_issuance_names_real_recipient_and_preserves_issuer_check():
    from lifeworld.domain.identity import IdentitySystem

    world = resource_world()
    identity = world.register_system(IdentitySystem(world.ctx))
    identity.add_subject("patient", "Patient")
    identity.add_subject("stranger", "Stranger")
    plugin = Plugin()

    @plugin.command("clinic.record")
    def record(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(
                tx.command(
                    "identity.credential.issue",
                    {
                        "credential_id": request.payload["id"],
                        "subject_id": request.payload["recipient"],
                        "issuer_ref": "clinic",
                        "kind": "attendance",
                        "valid_from": "", "expires_at": "", "attributes": {},
                    },
                )
            )

    runtime = install_plugin(
        world,
        plugin,
        package_id="clinic",
        binding={"resources": {"identity.credential.issue": ["identity:patient"]}},
    )
    assert (
        runtime.command(
            "clinic.record", {"id": "visit", "recipient": "patient"}, actor_id="clinic"
        )["credential_id"]
        == "visit"
    )
    before = world.snapshot()
    for actor, recipient, code in [
        ("intruder", "patient", "credential_forbidden"),
        ("clinic", "stranger", "resource_binding_mismatch"),
    ]:
        with pytest.raises(PluginError) as error:
            runtime.command(
                "clinic.record",
                {"id": "forged", "recipient": recipient},
                actor_id=actor,
            )
        assert error.value.code == code
        assert world.snapshot() == before
    document = world.kernel.registry.query(
        "identity.credential.read", {"credential_id": "visit"}, "patient", "", {}
    )["credential"]
    assert document["issuer_ref"] == "clinic" and document["subject_id"] == "patient"
