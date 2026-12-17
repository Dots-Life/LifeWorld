"""Website assets and JSON endpoints require a browser product context."""

from types import SimpleNamespace
from unittest.mock import Mock

from lifeworld.gui.static_client import (
    product_client_identity,
    project_product_config,
    project_public_time,
    serve_client_api,
    serve_static,
)


class Handler:
    def __init__(self, headers=None):
        self.headers = headers or {}
        self.responses = []
        self.body = b""

    def _host_app(self, state):
        return "office"

    def _interface_allows_app(self, state, app_id, interface):
        return app_id == "office" and interface == "gui"

    def _json(self, value, status=200):
        self.responses.append((status, value))

    def _404(self):
        self.responses.append((404, None))

    def send_response(self, status):
        self.responses.append((status, None))

    def send_header(self, name, value):
        self.responses.append((name, value))

    def end_headers(self):
        pass

    def _write_body(self, value):
        self.body = value


def state():
    package = SimpleNamespace(
        app_id="office",
        display_name="Office",
        client=SimpleNamespace(
            assets=["assets/app.js", "assets/app.css", "assets/config.json"],
            entrypoint="index.html",
        ),
        client_file=lambda name: SimpleNamespace(read_bytes=lambda: content(name)),
    )
    return SimpleNamespace(
        world=SimpleNamespace(
            apps={"office": SimpleNamespace(_package_manifest=package)}
        ),
        svc=SimpleNamespace(renderer_protocol=lambda app_id: Mock()),
    )


def content(name):
    return {
        "assets/app.js": b'fetch("/app-api/office/call")\n',
        "assets/app.css": b"body{margin:0}",
        "assets/config.json": (
            b'{"display_name":"Office","output":{"due_at":"later"},'
            b'"operations":[{"name":"home","output_schema":{"type":"object"}}]}'
        ),
        "index.html": b"<html><head><title>Life service</title></head></html>",
    }[name]


def test_operation_catalogue_is_not_a_public_endpoint():
    handler = Handler()
    assert serve_client_api(handler, state(), "/app-api/operations", post=False)
    assert handler.responses == [(404, None)]
    handler.responses.clear()
    # The Host-bound product route reaches the catalogue rule itself.
    assert serve_client_api(handler, state(), "/app-api/office/operations", post=False)
    assert handler.responses == [(404, None)]


def test_installed_desktop_client_reads_its_own_operation_catalogue():
    from lifeworld.gui.client_sessions import ClientSessions, serve_desktop_api

    catalogue = [{"name": "home", "input_schema": {"type": "object"}}]
    protocol = Mock()
    protocol.operation_schemas.return_value = catalogue
    sessions = ClientSessions()
    token = sessions.issue("office", "desktop", "persona-a")
    selected = {"kind": "web_desktop", "variant": "desktop"}
    desktop = SimpleNamespace(
        **vars(state()),
        app_interfaces={"office": ("gui",)},
        environment_package=SimpleNamespace(
            app=lambda app_id: SimpleNamespace(gui_client=selected)
        ),
        client_sessions=sessions,
        persona_id="persona-a",
    )
    desktop.svc = SimpleNamespace(renderer_protocol=lambda app_id: protocol)

    handler = Handler({"Authorization": "Bearer " + token})
    assert serve_desktop_api(handler, desktop, "/app-client/operations")
    assert handler.responses == [(200, {"app_id": "office", "operations": catalogue})]

    # A browser-style request and a missing session stay closed.
    handler = Handler({"Authorization": "Bearer " + token, "Origin": "https://x.cn"})
    assert serve_desktop_api(handler, desktop, "/app-client/operations")
    assert handler.responses[0][0] == 403
    handler = Handler({"Authorization": "Bearer wrong"})
    assert serve_desktop_api(handler, desktop, "/app-client/operations")
    assert handler.responses[0][0] == 401
    # Catalogue reads are GET only.
    handler = Handler({"Authorization": "Bearer " + token})
    assert serve_desktop_api(handler, desktop, "/app-client/operations", post=True)
    assert handler.responses == [(404, None)]


def test_json_call_requires_exact_same_origin_browser_context():
    handler = Handler()
    assert serve_client_api(handler, state(), "/app-api/office/call", post=True)
    assert handler.responses[0][0] == 403
    handler.responses.clear()
    handler.headers = {
        "Origin": "https://other.example.cn",
        "Host": "office.example.cn",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
    }
    assert serve_client_api(handler, state(), "/app-api/office/call", post=True)
    assert handler.responses[0][0] == 403
    handler.responses.clear()
    handler.headers = {
        "Origin": "https://other.example.cn",
        "Host": "other.example.cn",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
    }
    assert serve_client_api(handler, state(), "/app-api/office/call", post=True)
    assert handler.responses[0][0] == 415


def test_product_config_requires_same_origin_fetch_context():
    handler = Handler()
    serve_static(handler, state(), "office", "assets/config.json")
    assert handler.responses[0][0] == 403
    handler.responses.clear()
    handler.headers = {
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
    }
    serve_static(handler, state(), "office", "assets/config.json")
    assert handler.responses[0] == (200, None)
    assert b'"due_at"' not in handler.body
    assert b'"estimated_completion_at":"later"' in handler.body
    assert b'"output_schema"' not in handler.body


def test_product_owns_its_api_route_and_script_bytes():
    handler = Handler()
    serve_static(handler, state(), "office", "assets/app.js")
    assert handler.body == content("assets/app.js")
    assert b"document.documentElement.dataset.product" not in handler.body


def test_shared_route_binding_retains_current_host_protocol_without_dom_changes():
    handler = Handler()
    selected = state()
    selected.world.apps["office"]._package_manifest.client_file = lambda _: (
        SimpleNamespace(read_bytes=lambda: b'fetch("/app-api/call");\n')
    )
    serve_static(handler, selected, "office", "assets/app.js")
    assert handler.body == b'fetch("/app-api/office/call");\n'
    assert b"document" not in handler.body


def test_product_html_has_a_product_specific_title():
    handler = Handler()
    serve_static(handler, state(), "office", "index.html")
    assert b"<title>Office</title>" in handler.body
    assert b"<title>Life service</title>" not in handler.body


def test_product_styles_are_delivered_without_host_decoration():
    handler = Handler()
    serve_static(handler, state(), "office", "assets/app.css")
    assert handler.body == content("assets/app.css")


def test_package_assets_are_not_disguised_as_different_products():
    first = SimpleNamespace(app_id="office", display_name="澄川办公")
    second = SimpleNamespace(app_id="daybook", display_name="日序")
    for name, raw in [
        ("assets/app.js", b"code\n"),
        ("worker.mjs", b"self.postMessage('ready');\n"),
        ("assets/app.css", b"body{margin:0}\n"),
    ]:
        assert product_client_identity(first, name, raw) == raw
        assert product_client_identity(second, name, raw) == raw


def test_shared_or_cross_product_api_paths_are_rejected():
    # The Host names exactly one App, so the documented bare /app-api/call is
    # that App's route (see the test below); another product's route is not.
    handler = Handler()
    assert serve_client_api(handler, state(), "/app-api/other/call", post=True)
    assert handler.responses == [(404, None)]


def test_scheduler_time_fields_are_projected_to_product_language():
    assert project_public_time(
        {
            "due_at": "2026-10-08T14:04:00+08:00",
            "at_sec": 100,
            "nested": [{"expires_sec": 200, "due_at": "2026-10-09T10:00:00+08:00"}],
        }
    ) == {
        "estimated_completion_at": "2026-10-08T14:04:00+08:00",
        "nested": [{"estimated_completion_at": "2026-10-09T10:00:00+08:00"}],
    }


def test_product_schema_uses_public_completion_name_and_closed_required_list():
    assert project_public_time(
        {
            "output_schema": {
                "type": "object",
                "properties": {
                    "at_sec": {"type": "integer"},
                    "created_sec": {"type": "integer"},
                    "expires_sec": {"type": "integer"},
                    "due_at": {"type": "string"},
                    "status": {"type": "string"},
                },
                "required": [
                    "at_sec",
                    "created_sec",
                    "expires_sec",
                    "due_at",
                    "status",
                ],
                "additionalProperties": False,
            },
            "labels": {"due_at": "预计完成"},
        }
    ) == {
        "output_schema": {
            "type": "object",
            "properties": {
                "estimated_completion_at": {"type": "string"},
                "status": {"type": "string"},
            },
            "required": ["estimated_completion_at", "status"],
            "additionalProperties": False,
        },
        "labels": {"estimated_completion_at": "预计完成"},
    }


def test_public_product_config_drops_backend_output_schemas():
    assert project_product_config(
        {
            "display_name": "Office",
            "operations": [
                {
                    "name": "home",
                    "input_schema": {"type": "object"},
                    "output_schema": {"type": "object"},
                }
            ],
        }
    ) == {
        "display_name": "Office",
        "operations": [{"name": "home", "input_schema": {"type": "object"}}],
    }


def test_documented_bare_app_api_route_is_the_host_bound_app_route():
    browser = {
        "Origin": "https://office.example.cn",
        "Host": "office.example.cn",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
    }
    outcomes = {}
    for path in ("/app-api/call", "/app-api/office/call"):
        handler = Handler(dict(browser))
        assert serve_client_api(handler, state(), path, post=True)
        outcomes[path] = handler.responses[0][0]
    # Both reach the product API and stop at the JSON content check, not 404.
    assert outcomes == {"/app-api/call": 415, "/app-api/office/call": 415}
    for path in ("/app-api/other/call", "/app-api/office/call/extra", "/app-api/", "/app-api//call"):
        handler = Handler(dict(browser))
        assert serve_client_api(handler, state(), path, post=True)
        assert handler.responses == [(404, None)], path
    # The bare route keeps the same browser-context guard as the explicit one.
    handler = Handler({"Host": "office.example.cn"})
    assert serve_client_api(handler, state(), "/app-api/call", post=True)
    assert handler.responses[0][0] == 403
