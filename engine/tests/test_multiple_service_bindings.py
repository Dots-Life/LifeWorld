"""One contract can bind several providers without inferring or widening access."""

from copy import deepcopy
import inspect
from types import SimpleNamespace

import pytest

from lifeworld.apps.kernel_protocol import AppPermissionProfile, KernelCapabilityGrant
from lifeworld.apps.package_schema import AppRuntimeContext
from lifeworld.core.base_app import BaseApp
from lifeworld.core.world import World
from lifeworld.kernel.incidents import WorldFaultedError
from lifeworld.package_runtime.plugin import load_plugin
from lifeworld.plugins.port import PluginPort
from lifeworld.plugins.runtime import install_plugins
from lifeworld.plugins.service_contracts import (
    service_bindings, service_contracts, validate_component_graph, validate_service_graph,
)
from lifeworld.plugins.service_requests import receive
from worldengine_sdk import Plugin, PluginError


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


S = dict(type="string")
EMPTY = obj()
VALUE = obj(value=dict(type="integer"))
EXPORTS = {"counter.read": dict(kind="query", input_schema=EMPTY, output_schema=VALUE),
           "counter.add": dict(kind="command", input_schema=VALUE, output_schema=VALUE)}
REQUIRES = {name: dict(operation=name, multiple=True, **spec) for name, spec in EXPORTS.items()}


def provider():
    plugin = Plugin().record("counter", VALUE)

    @plugin.initialize()
    def initialize(ctx):
        with ctx.transaction() as tx:
            tx.records.insert("counter", "value", dict(value=ctx.binding["initial"]))
            return tx.finish()

    @plugin.view("counter.read", source_name="计数服务", input_schema=EMPTY, output_schema=VALUE)
    def read(ctx, request):
        return ctx.records.get("counter", "value").data

    @plugin.command("counter.add", input_schema=VALUE, output_schema=VALUE)
    def add(ctx, request):
        with ctx.transaction() as tx:
            row = ctx.records.get("counter", "value")
            value = dict(value=row.data["value"] + request.payload["value"])
            tx.records.update("counter", "value", value, expected_revision=row.revision)
            return tx.finish(value)

    return plugin


def consumer():
    plugin = Plugin().record("opening", VALUE)

    @plugin.initialize()
    def initialize(ctx):
        total = sum(ctx.query("counter.read", {}, instance_id=identity)["value"]
                    for identity in ctx.service_instances("counter.read"))
        with ctx.transaction() as tx:
            tx.records.insert("opening", "sum", dict(value=total))
            return tx.finish()

    @plugin.query("client.read")
    def read(ctx, request):
        identity = ctx.service_instance("counter.read", instance_id=request.payload.get("provider"))
        return ctx.query("counter.read", {}, instance_id=identity)

    @plugin.command("client.add")
    def add(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(tx.request("counter.add", dict(value=1), key=request.payload["key"],
                                        provider_instance_id=request.payload.get("provider")))

    return plugin


def descriptors(*, factories=(consumer, provider)):
    client, counter = factories
    return [dict(plugin=client(), instance_id="client", package_id="client", service_requirements=REQUIRES,
        initialize_after=["counter.read"], binding=dict(
            service_bindings={name: ["east", "west"] for name in EXPORTS},
            resources={name: ["plugin:east", "plugin:west"] for name in EXPORTS})),
        *[dict(plugin=counter(), instance_id=identity, package_id="counter", service_exports=EXPORTS,
            binding=dict(initial=value, operator_ref=identity + ":org", app_interfaces=dict(portal={
                "query": ["counter.read"], "command": ["counter.add"]}),
                service_interfaces=dict(client={"query": ["counter.read"], "command": ["counter.add"]})),
            scope_owners=[identity + ":org"]) for identity, value in (("east", 10), ("west", 20))]]


def install(world, rows, **kwargs):
    return install_plugins(world, [{key: value for key, value in row.items() if key != "scope_owners"}
                                   for row in rows], **kwargs)


@pytest.mark.parametrize("isolated", [False, True])
def test_explicit_selection_startup_and_lost_reply_keep_the_selected_provider(tmp_path, isolated):
    factories = (consumer, provider)
    if isolated:
        source = tmp_path / "source"
        (source / "src").mkdir(parents=True)
        code = "from worldengine_sdk import Plugin\n"
        code += "EMPTY=" + repr(EMPTY) + "\nVALUE=" + repr(VALUE) + "\n"
        code += inspect.getsource(consumer) + "\n" + inspect.getsource(provider)
        (source / "src/services.py").write_text(code)
        factories = (lambda: load_plugin(source, "services:consumer"), lambda: load_plugin(source, "services:provider"))
    world = World(seed=26)
    install(world, descriptors(factories=factories))
    instances = world.get_system("plugins").instances
    client = instances["client"]
    assert client.state["records"]["opening"]["sum"]["data"] == dict(value=30)
    assert client.query("client.read", dict(provider="west")) == dict(value=20)
    for arguments, code in (({}, "service_instance_required"), ({"provider": "absent"}, "service_not_bound")):
        with pytest.raises(PluginError) as denied:
            client.query("client.read", arguments)
        assert denied.value.code == code
        assert "available choices: east, west" in str(denied.value)
        assert "initial" not in str(denied.value)
    before = world.snapshot()
    with pytest.raises(PluginError, match="select an exact"):
        client.command("client.add", dict(key="missing"), actor_id="user")
    assert world.snapshot() == before
    pending = client.command("client.add", dict(provider="west", key="one"), actor_id="user")
    row = client.state["service_outbox"][pending["request_id"]]
    assert row["provider_instance_id"] == "west"
    assert receive(client, deepcopy(row))["result"] == dict(value=21)
    saved = world.snapshot()
    restored = World(seed=26)
    install(restored, descriptors(factories=factories), initialize=False)
    restored.restore(saved)
    restored.settle_until(1)
    resumed = restored.get_system("plugins").instances
    assert resumed["west"].query("counter.read", {}) == dict(value=21)
    assert resumed["east"].query("counter.read", {}) == dict(value=10)
    replay = resumed["client"].command("client.add", dict(provider="west", key="one"), actor_id="user")
    assert replay["request_id"] == pending["request_id"] and replay["status"] == "accepted"
    with pytest.raises(PluginError) as changed:
        resumed["client"].command("client.add", dict(provider="east", key="one"), actor_id="user")
    assert changed.value.code == "idempotency_conflict"
    forged = deepcopy(saved)
    forged["systems"]["plugins"]["client"]["state"]["service_outbox"][pending["request_id"]]["provider_instance_id"] = "east"
    with pytest.raises(WorldFaultedError):
        restored.restore(forged)


@pytest.mark.parametrize("targets", [[], ["east", "east"], ["east", "*"], "east", ["east", None]])
def test_multiple_binding_rejects_empty_ambiguous_or_nonexact_values(targets):
    with pytest.raises(ValueError, match="multiple service bindings"):
        service_bindings({name: targets for name in EXPORTS}, REQUIRES, label="client")


def test_binding_cardinality_is_part_of_the_declared_contract():
    single = {"one": dict(operation="counter.read", **EXPORTS["counter.read"])}
    with pytest.raises(ValueError, match="single service bindings"):
        service_bindings(dict(one=["east"]), single, label="client")
    with pytest.raises(ValueError, match="multiple must be a boolean"):
        service_contracts(dict(one={**single["one"], "multiple": "true"}), requirements=True)
    with pytest.raises(ValueError):
        service_contracts(dict(one={**EXPORTS["counter.read"], "multiple": True}))
    rows = descriptors()
    rows[2]["binding"]["service_interfaces"] = {}
    with pytest.raises(ValueError, match="provider has not authorized"):
        validate_component_graph(rows)
    rows = descriptors()
    rows[0]["binding"]["resources"]["counter.read"] = ["plugin:east"]
    with pytest.raises(ValueError, match="caller has no service grant"):
        validate_component_graph(rows)


def test_inherited_symbolic_authority_is_unchanged_and_cannot_be_replaced():
    from lifeworld.apps.package_schema import AppPackageError
    from lifeworld.composition.templates import _validate_derivation_authority

    parent = dict(binding=dict(app_interfaces={"$param": "channels"},
                               service_interfaces=dict(store={"command": {"$param": "operations"}})))
    _validate_derivation_authority(parent, deepcopy(parent))
    for field, value in (("app_interfaces", {"$param": "more_channels"}),
                         ("service_interfaces", dict(store={"command": ["extra.command"]}))):
        changed = deepcopy(parent)
        changed["binding"][field] = value
        with pytest.raises(AppPackageError, match="peer interface"):
            _validate_derivation_authority(parent, changed)


def app_graph(world):
    permissions = AppPermissionProfile("portal", tuple(
        KernelCapabilityGrant(name, ("plugin:east", "plugin:west")) for name in EXPORTS))
    binding = dict(instance_refs=["east", "west"], provider_scope=dict(organization_refs=["east:org", "west:org"]),
                   service_bindings={name: ["east", "west"] for name in EXPORTS})
    package = SimpleNamespace(app_id="portal", service_requirements=deepcopy(REQUIRES),
                              product_contract=SimpleNamespace(presentation_bindings=()))
    app = BaseApp(world.ctx)
    app.app_id, app._permission_profile, app._organization_binding, app._package_manifest = "portal", permissions, binding, package
    world.register_app(app)
    return SimpleNamespace(package=package, permissions=permissions, binding=binding), app


def test_app_selection_checks_both_owners_and_runtime_cannot_bypass_dependencies():
    world = World(seed=26)
    world.ctx.current_user = "user"
    graph, app = app_graph(world)
    rows = descriptors()
    validate_service_graph([graph], rows, actor_id="user")
    install(world, rows)
    ctx = AppRuntimeContext(world.ctx, graph.permissions, graph.binding, service_requirements=graph.package.service_requirements)
    assert ctx.service_instances("counter.read") == ("east", "west")
    assert ctx.service_instance("counter.read", instance_id="west") == "west"
    with pytest.raises(PluginError, match="select an exact"):
        ctx.service_instance("counter.read")
    port = PluginPort(world.ctx, "portal")
    assert port.query("west", "counter.read", {}) == dict(value=20)
    # Existing scope and provider grants cannot replace an App dependency.
    app._organization_binding["service_bindings"]["counter.read"] = ["east"]
    with pytest.raises(PluginError) as denied:
        port.query("west", "counter.read", {})
    assert denied.value.code == "service_not_bound"
    assert port.query("east", "counter.read", {}) == dict(value=10)
    graph.binding["service_bindings"]["counter.read"] = ["east", "west"]
    for damage, message in (("scope", "outside the App organization scope"), ("owner", "actual organization owner"),
                            ("provider", "has not authorized"), ("caller", "App has no grant")):
        altered, providers = deepcopy(graph), deepcopy(rows)
        if damage == "scope":
            altered.binding["provider_scope"]["organization_refs"] = ["east:org"]
        elif damage == "owner":
            providers[2]["binding"]["operator_ref"] = "east:org"
        elif damage == "provider":
            providers[2]["binding"]["app_interfaces"] = {}
        else:
            altered.permissions = AppPermissionProfile("portal", tuple(
                KernelCapabilityGrant(name, ("plugin:east",)) for name in EXPORTS))
        with pytest.raises(ValueError, match=message):
            validate_service_graph([altered], providers, actor_id="user")
