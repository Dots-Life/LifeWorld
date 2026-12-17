"""Product composition preserves typed authority, installed features and saved state."""

from copy import deepcopy


import json


from types import SimpleNamespace


import pytest


from lifeworld.core.world import World


from lifeworld.plugins.runtime import install_plugins


from lifeworld.plugins.service_contracts import (
    bound_service_instances,
    service_contracts,
    validate_service_graph,
)


from worldengine_sdk import PluginError


from worldengine_sdk.app import BaseApp


from worldengine_sdk.product_modules import ProfiledApplication


from tests.test_component_services import descriptors, REQUIRED


from tests.test_service_graph_owners import graph


from tests.test_static_client_access_contract import Handler, state


from lifeworld.gui.static_client import serve_static


from lifeworld.server import http_api


from lifeworld.server.service import WorldMCPService, ToolError


def optional_rows():
    rows = descriptors(startup=True)
    rows[0]["service_requirements"] = {
        "absent": dict(REQUIRED, optional_group="absent"),
        "account": dict(REQUIRED, optional_group="active"),
        "receipt": dict(REQUIRED, optional_group="active"),
    }
    rows[0]["binding"]["service_bindings"]["receipt"] = "bank-east"
    return rows


def test_absent_group_cannot_shadow_an_installed_service_or_change_saved_balance():
    world = World(seed=7)
    install_plugins(world, optional_rows())
    client = world.get_system("plugins").instances["client"]
    assert client.query("statement.read", {}) == {"amount": 10}
    saved = deepcopy(world.snapshot())
    world.restore(saved)
    assert client.query("statement.read", {}) == {"amount": 10}
    assert not world.kernel.faulted


@pytest.mark.parametrize("problem", ["partial", "unknown", "provider", "caller"])
def test_optional_group_failures_leave_world_uninitialized(problem):
    rows = optional_rows()
    if problem == "partial":
        del rows[0]["binding"]["service_bindings"]["receipt"]
    elif problem == "unknown":
        rows[0]["binding"]["service_bindings"]["invented"] = "bank-east"
    elif problem == "provider":
        rows[1]["binding"]["service_interfaces"] = {}
    else:
        rows[0]["binding"]["resources"] = {}
    world = World(seed=7)
    before = world.snapshot()
    with pytest.raises(PluginError):
        install_plugins(world, rows)
    assert world.snapshot() == before


@pytest.mark.parametrize("group", ["", "*", " x", [], False])
def test_optional_group_names_are_exact(group):
    with pytest.raises(ValueError):
        service_contracts(
            {"a": dict(REQUIRED, optional_group=group)}, requirements=True
        )


def test_uninstalled_optional_group_returns_recoverable_business_error():
    with pytest.raises(PluginError) as error:
        bound_service_instances({"a": dict(REQUIRED, optional_group="a")}, {}, "a")
    assert error.value.code == "service_unavailable"


@pytest.mark.parametrize("kind,owner", [("person", "bob"), ("app", "other")])
def test_optional_group_cannot_launder_another_owner(kind, owner):
    app, provider = graph(kind, owner)
    app.package.service_requirements["home"]["optional_group"] = "installed"
    with pytest.raises(ValueError, match="belongs to another"):
        validate_service_graph([app], [provider], actor_id="alice")


class Child(BaseApp):
    def __init__(self, ctx):
        super().__init__(ctx)
        self.balance = 10


class Product(ProfiledApplication):
    MODULES = {
        "a": dict(
            services=["account"],
            operating_model="local_personal",
            title="Account",
            gui=True,
        ),
        "b": dict(
            services=[], operating_model="provider_portal", title="Portal", gui=True
        ),
    }
    FACTORIES = {"a": Child, "b": Child}


def product_context():
    original = {"service_bindings": {"account": "east"}}
    config = dict(
        enabled_modules=["a"], module_bindings_json=json.dumps({"a": original})
    )
    return SimpleNamespace(
        configuration=config, binding={"service_bindings": {"a__account": "east"}}
    )


@pytest.mark.parametrize(
    "problem",
    ["duplicate", "unknown", "missing", "redirect", "disabled", "tenant", "scope"],
)
def test_product_rejects_invalid_modules_and_service_redirection(problem):
    ctx = product_context()
    bindings = json.loads(ctx.configuration["module_bindings_json"])
    if problem == "duplicate":
        ctx.configuration["enabled_modules"] = ["a", "a"]
    elif problem == "unknown":
        ctx.configuration["enabled_modules"] = ["invented"]
    elif problem == "missing":
        ctx.binding["service_bindings"] = {}
    elif problem == "redirect":
        bindings["a"]["service_bindings"]["account"] = "west"
    elif problem == "disabled":
        ctx.binding["service_bindings"]["b__other"] = "west"
    elif problem == "tenant":
        bindings["a"]["operator_ref"] = "other-institution"
    else:
        bindings["a"]["provider_scope"] = {"institution_refs": ["other-institution"]}
    ctx.configuration["module_bindings_json"] = json.dumps(bindings)
    with pytest.raises(ValueError):
        Product(ctx)


def test_module_state_is_serializable_restorable_and_not_public():
    product = Product(product_context())
    product.set_user("alice")
    child = product._module("a")
    child.balance = 27
    saved = json.loads(json.dumps(product._snapshot_runtime()))
    # The isolation transport only preserves standard BaseApp envelope keys.
    assert set(saved) == {
        "schema_id",
        "current_user",
        "owned",
        "client_state",
        "receipts",
    }
    replacement = Product(product_context())
    replacement._restore_runtime(saved)
    assert replacement._module("a").balance == 27
    assert replacement._module("a").current_user == "alice"
    assert replacement.product_modules() == {
        "modules": [{"id": "a", "title": "Account", "url": "modules/a/index.html"}]
    }
    with pytest.raises(PluginError) as error:
        replacement._module("b")
    assert error.value.code == "feature_unavailable"
    saved["owned"]["module_states"]["b"] = saved["owned"]["module_states"]["a"]
    with pytest.raises(ValueError):
        replacement._restore_runtime(saved)


def test_nested_config_cannot_bypass_origin_or_output_projection():
    app_state = state()
    package = app_state.world.apps["office"]._package_manifest
    path = "modules/a/assets/config.json"
    package.client.assets.append(path)
    package.client_file = lambda name: SimpleNamespace(
        read_bytes=lambda: (
            b'{"operations":[{"name":"home","output_schema":{"secret":"never"}}]}'
        )
    )
    handler = Handler()
    serve_static(handler, app_state, "office", path)
    assert handler.responses[0][0] == 403
    handler.responses.clear()
    handler.headers = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}
    serve_static(handler, app_state, "office", path)
    assert handler.responses[0][0] == 200
    assert b"secret" not in handler.body
    assert b"output_schema" not in handler.body


@pytest.mark.parametrize(
    "path,status",
    [
        ("/modules/a/index.html", 200),
        ("/modules/a/assets/app.js", 200),
        ("/modules/a/private.py", 404),
        ("/modules/another/index.html", 404),
        ("/modules/a/../../private.py", 404),
    ],
)
def test_public_http_route_serves_only_declared_product_module_files(
    monkeypatch, path, status
):
    app_state = state()
    app_state.sync = lambda: None
    package = app_state.world.apps["office"]._package_manifest
    package.client.mode = "static"
    package.client.assets.extend(["modules/a/index.html", "modules/a/assets/app.js"])
    package.client_file = lambda name: SimpleNamespace(
        read_bytes=lambda: b"declared module content"
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: app_state)
    handler = Handler()
    handler.path = path
    http_api.PublicHandler.do_GET(handler)
    assert handler.responses[0][0] == status
    if status == 200:
        assert handler.body.startswith(b"declared module content")


def test_module_http_route_does_not_give_a_connector_a_gui(monkeypatch):
    app_state = state()
    app_state.sync = lambda: None
    app_state.world.apps["office"]._package_manifest.client.mode = "static"
    app_state.world.apps["office"]._package_manifest.client.assets.append(
        "modules/a/index.html"
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: app_state)
    handler = Handler()
    handler.path = "/modules/a/index.html"
    handler._interface_allows_app = lambda *args: False
    http_api.PublicHandler.do_GET(handler)
    assert handler.responses[0][0] == 404


def test_inactive_module_files_are_not_public_even_if_bundled():
    app_state = state()
    app = app_state.world.apps["office"]
    app._organization_binding = {
        "configuration": {"enabled_modules": ["a"], "module_bindings_json": "{}"}
    }
    app._package_manifest.client.assets.extend(
        ["modules/a/index.html", "modules/b/index.html"]
    )
    app._package_manifest.client_file = lambda name: SimpleNamespace(
        read_bytes=lambda: b"module code"
    )
    handler = Handler()
    serve_static(handler, app_state, "office", "modules/b/index.html")
    assert handler.responses == [(404, None)]
    assert handler.body == b""
    handler.responses.clear()
    serve_static(handler, app_state, "office", "modules/a/index.html")
    assert handler.responses[0][0] == 200


def test_mcp_lists_only_installed_features_and_rejects_guessed_inactive_calls():
    app = SimpleNamespace(
        _organization_binding={
            "configuration": {"enabled_modules": ["a"], "module_bindings_json": "{}"}
        }
    )
    service = object.__new__(WorldMCPService)
    service._tools = {
        name: dict(app=app, schema={"name": name})
        for name in ("office.product_modules", "office.a__read", "office.b__read")
    }
    assert {r["name"] for r in service.list_tools()} == {
        "office.product_modules",
        "office.a__read",
    }
    with pytest.raises(ToolError) as error:
        service.call_tool("office.b__read", {})
    assert error.value.code == "feature_unavailable"
    assert service.tool_names() == [
        "office.a__read",
        "office.b__read",
        "office.product_modules",
    ]
