"""Service dependencies are checked before startup and retain caller authority."""

from copy import deepcopy

import pytest

from lifeworld.apps.kernel_protocol import AppPermissionProfile, KernelCapabilityGrant
from lifeworld.authoring.schema import object_schema
from lifeworld.core.world import World
from lifeworld.plugins.runtime import install_plugins
from lifeworld.plugins.service_contracts import validate_component_graph
from worldengine_sdk import Plugin, PluginError

EMPTY = object_schema({}, ())
BALANCE = object_schema({"amount": {"type": "integer"}}, ("amount",))
EXPORT = dict(kind="query", input_schema=EMPTY, output_schema=BALANCE)
REQUIRED = dict(operation="account.read", **EXPORT)


def provider():
    plugin = Plugin().record("accounts", BALANCE)

    @plugin.initialize()
    def initialize(ctx):
        with ctx.transaction() as tx:
            tx.records.insert(
                "accounts", "customer", {"amount": ctx.binding["opening_amount"]}
            )
            return tx.finish()

    @plugin.query("account.read", input_schema=EMPTY, output_schema=BALANCE)
    def read(ctx, request):
        return ctx.records.get("accounts", "customer").data

    return plugin


def consumer(*, startup=False, explicit=True):
    plugin = Plugin().record("opening", BALANCE)

    @plugin.query("statement.read", input_schema=EMPTY, output_schema=BALANCE)
    def read(ctx, request):
        if explicit:
            return ctx.query(
                "account.read", {}, instance_id=ctx.service_instance("account")
            )
        return ctx.query("account.read", {})

    if startup:

        @plugin.initialize()
        def initialize(ctx):
            value = read(ctx, None)
            with ctx.transaction() as tx:
                tx.records.insert("opening", "balance", value)
                return tx.finish()

    return plugin


def descriptors(*, startup=False, explicit=True):
    return [
        dict(
            plugin=consumer(startup=startup, explicit=explicit),
            package_id="client",
            instance_id="client",
            service_requirements={"account": REQUIRED},
            initialize_after=["account"] if startup else [],
            binding={
                "service_bindings": {"account": "bank-east"},
                "resources": {"account.read": ["plugin:bank-east"]},
            },
        ),
        dict(
            plugin=provider(),
            package_id="bank",
            instance_id="bank-east",
            service_exports={"account.read": EXPORT},
            binding={
                "opening_amount": 10,
                "service_interfaces": {"client": {"query": ["account.read"]}},
            },
        ),
        dict(
            plugin=provider(),
            package_id="bank",
            instance_id="bank-west",
            service_exports={"account.read": EXPORT},
            binding={"opening_amount": 20},
        ),
    ]


def test_dependency_initializes_before_consumer_and_same_package_instances_are_independent():
    world = World(seed=7)
    installed = install_plugins(world, descriptors(startup=True))
    by_id = {runtime.instance_id: runtime for runtime in installed}
    assert by_id["client"].state["records"]["opening"]["balance"]["data"] == {
        "amount": 10
    }
    assert by_id["bank-west"].query("account.read", {}) == {"amount": 20}
    saved = world.snapshot()
    restored = World(seed=7)
    install_plugins(restored, descriptors(startup=True), initialize=False)
    restored.restore(saved)
    assert restored.snapshot() == saved
    assert restored.get_system("plugins").instances["client"].query(
        "statement.read", {}
    ) == {"amount": 10}


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "unbound",
        "provider_grant",
        "caller_grant",
        "schema",
        "unknown_alias",
        "duplicate",
    ],
)
def test_invalid_graph_has_no_initialization_effect(problem):
    rows = descriptors(startup=True)
    if problem == "missing":
        del rows[1]
    elif problem == "unbound":
        rows[0]["binding"]["service_bindings"] = {}
    elif problem == "provider_grant":
        rows[1]["binding"]["service_interfaces"] = {}
    elif problem == "caller_grant":
        rows[0]["binding"]["resources"] = {}
    elif problem == "schema":
        rows[0]["service_requirements"] = deepcopy(rows[0]["service_requirements"])
        rows[0]["service_requirements"]["account"]["output_schema"] = EMPTY
    elif problem == "unknown_alias":
        rows[0]["initialize_after"] = ["another"]
    elif problem == "duplicate":
        rows.append(rows[0])
    world = World(seed=7)
    before = world.snapshot()
    with pytest.raises(PluginError):
        install_plugins(world, rows)
    assert world.snapshot() == before


def test_business_cycle_is_allowed_but_startup_cycle_is_rejected():
    rows = []
    for identity, other in (("a", "b"), ("b", "a")):
        rows.append(
            dict(
                instance_id=identity,
                service_exports={"account.read": EXPORT},
                service_requirements={"account": REQUIRED},
                binding={
                    "service_bindings": {"account": other},
                    "resources": {"account.read": ["plugin:" + other]},
                    "service_interfaces": {other: {"query": ["account.read"]}},
                },
            )
        )
    assert validate_component_graph(rows) == ("a", "b")
    for row in rows:
        row["initialize_after"] = ["account"]
    with pytest.raises(ValueError, match="cyclic service initialization"):
        validate_component_graph(rows)


def test_service_query_requires_explicit_target_even_with_one_provider():
    world = World(seed=7)
    installed = install_plugins(world, descriptors(explicit=False)[:2])
    client = next(runtime for runtime in installed if runtime.instance_id == "client")
    with pytest.raises(PluginError) as error:
        client.query("statement.read", {})
    assert error.value.code == "service_instance_required"


def test_revoked_provider_grant_denies_new_reads():
    world = World(seed=7)
    install_plugins(world, descriptors())
    instances = world.get_system("plugins").instances
    assert instances["client"].query("statement.read", {}) == {"amount": 10}
    instances["bank-east"].binding["service_interfaces"] = {}
    with pytest.raises(PluginError) as error:
        instances["client"].query("statement.read", {})
    assert error.value.code == "service_call_not_authorized"
    assert not world.kernel.faulted


def test_caller_app_cannot_use_an_ungranted_service_through_its_backend():
    world = World(seed=7)
    rows = descriptors()
    rows[0]["operation_permissions"] = AppPermissionProfile("app", ())
    install_plugins(world, rows)
    client = world.get_system("plugins").instances["client"]
    with pytest.raises(PluginError) as error:
        client.query("statement.read", {}, actor_id="user")
    assert error.value.code == "app_operation_not_granted"
    client.operation_permissions = AppPermissionProfile(
        "app", (KernelCapabilityGrant("account.read", ("plugin:bank-east",)),)
    )
    assert client.query("statement.read", {}, actor_id="user") == {"amount": 10}


def test_shared_resource_cannot_have_two_authoritative_instances():
    rows = descriptors()
    banks = [row for row in rows if row["instance_id"].startswith("bank-")]
    for row in banks:
        row["binding"]["managed_resources"] = ["vault:shared"]
    world = World(seed=7)
    before = world.snapshot()
    with pytest.raises(PluginError, match="conflicting resource authorities"):
        install_plugins(world, rows)
    assert world.snapshot() == before
    banks[1]["binding"]["managed_resources"] = ["vault:second"]
    installed = install_plugins(world, rows)
    assert len(installed) == len(rows)


@pytest.mark.parametrize("claims", [["room:*"], ["room:one", "room:one"], "room:one"])
def test_resource_authority_requires_explicit_unique_references(claims):
    rows = descriptors()
    rows[0]["binding"]["managed_resources"] = claims
    with pytest.raises(ValueError, match="managed_resources"):
        validate_component_graph(rows)
