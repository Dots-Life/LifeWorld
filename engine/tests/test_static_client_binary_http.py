"""Declared file inputs use bounded large JSON through the real PublicHandler."""

import base64
import json
from contextlib import nullcontext
from hashlib import sha256
from http.client import HTTPConnection
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from jsonschema import validate

from lifeworld.gui.static_client import (
    BINARY_CLIENT_REQUEST_LIMIT,
    CLIENT_REQUEST_LIMIT,
)
from lifeworld.server import http_api
from lifeworld.server.service import AppRendererProtocol


def pdf_bytes():
    """A valid one-page PDF with a large, uncompressed content stream."""
    stream = (
        b"BT /F1 12 Tf 72 720 Td (Original receipt) Tj ET\n"
        + (b"% " + b"receipt transport fixture " * 36 + b"\n") * 1300
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        b"<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    result = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, value in enumerate(objects, 1):
        offsets.append(len(result))
        result.extend(str(number).encode() + b" 0 obj\n" + value + b"\nendobj\n")
    start = len(result)
    result.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        result.extend(f"{offset:010d} 00000 n \n".encode())
    result.extend(
        f"trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n{start}\n%%EOF\n".encode()
    )
    return bytes(result)


@pytest.fixture
def product_http(monkeypatch):
    binary = {"type": "string", "maxLength": 16 * 1024 * 1024}
    props = {
        "filename": {"type": "string"},
        "mime": {"type": "string"},
        "content_base64": binary,
        "note": {"type": "string"},
    }

    def schema(properties, required=()):
        return {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        }

    schemas = {
        "home": schema({}),
        "note": schema({"note": {"type": "string"}}),
        "upload_material": schema(props, ["filename", "mime", "content_base64"]),
        "submit_bundle": schema(props, ["filename", "mime", "content_base64"]),
        "send": schema(
            {
                "attachments": {
                    "type": "array",
                    "maxItems": 5,
                    "items": schema(props, ["content_base64"]),
                }
            }
        ),
        "bounded_small": schema(
            {"content_base64": {"type": "string", "maxLength": 100}}
        ),
        "unbounded": schema({"content_base64": {"type": "string"}}),
    }
    manifest = SimpleNamespace(
        interaction=SimpleNamespace(
            operations=[
                SimpleNamespace(
                    name=name,
                    input_schema=value,
                    interaction_kind="query" if name == "home" else "command",
                )
                for name, value in schemas.items()
            ]
        )
    )
    accepted = []
    received = []

    def call_tool(name, arguments, **kwargs):
        operation = name.split(".", 1)[1]
        validate(arguments, schemas[operation])
        documents = arguments.get("attachments", [arguments])
        decoded = [
            base64.b64decode(d["content_base64"], validate=True)
            for d in documents
            if "content_base64" in d
        ]
        # This fixture records accepted bytes only after all validation succeeds.
        accepted.append((name, arguments))
        received.extend(decoded)
        return {
            "status": "accepted",
            "sha256": [sha256(x).hexdigest() for x in decoded],
        }

    service = SimpleNamespace(
        adapter=SimpleNamespace(package=lambda _: manifest),
        tool_names=lambda: ["office." + name for name in schemas],
        call_tool=call_tool,
        read_view=Mock(return_value={"records": []}),
    )
    protocol = AppRendererProtocol(service, "office")
    service.renderer_protocol = lambda _: protocol
    state = SimpleNamespace(
        world=SimpleNamespace(
            apps={"office": SimpleNamespace(_snapshot_runtime=dict)},
            clock=SimpleNamespace(iso=lambda: "2026-11-02T10:00:00+08:00"),
            kernel=SimpleNamespace(faulted=False),
        ),
        domain_apps={"office.test": "office"},
        app_interfaces={"office": ("gui",)},
        allow_loopback_gui=False,
        environment_package=SimpleNamespace(
            app=lambda _: SimpleNamespace(gui_client={"kind": "website"})
        ),
        coordinator=SimpleNamespace(lifecycle=lambda *_, **__: nullcontext()),
        _durable_state=SimpleNamespace(needs_component_save=lambda _: False),
        svc=service,
        sync=Mock(),
        _save=Mock(),
        _note_call=Mock(),
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    server = http_api.CoordinatedThreadingHTTPServer(
        ("127.0.0.1", 0), http_api.PublicHandler, state
    )
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()

    def post(operation, inputs, *, path="/app-api/office/call", headers=None):
        payload = json.dumps(
            {"operation": operation, "inputs": inputs, "request_id": "upload-test"}
        ).encode()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            connection.request(
                "POST",
                path,
                body=payload,
                headers={
                    "Host": "office.test",
                    "Origin": "https://office.test",
                    "Sec-Fetch-Site": "same-origin",
                    "Sec-Fetch-Mode": "cors",
                    "Content-Type": "application/json",
                    **(headers or {}),
                },
            )
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            connection.close()

    yield SimpleNamespace(
        post=post,
        accepted=accepted,
        received=received,
        state=state,
        port=server.server_port,
    )
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    assert not thread.is_alive()


@pytest.mark.parametrize("operation", ["upload_material", "submit_bundle", "send"])
def test_large_declared_binary_round_trips_exact_pdf_bytes(product_http, operation):
    raw = pdf_bytes()
    attachment = {
        "filename": "receipt.pdf",
        "mime": "application/pdf",
        "content_base64": base64.b64encode(raw).decode(),
    }
    assert len(attachment["content_base64"]) > CLIENT_REQUEST_LIMIT
    inputs = {"attachments": [attachment]} if operation == "send" else attachment
    status, result = product_http.post(operation, inputs)
    assert status == 200 and result["sha256"] == [sha256(raw).hexdigest()]
    assert product_http.received == [raw]
    assert len(product_http.accepted) == 1


@pytest.mark.parametrize(
    "operation,inputs",
    [
        ("note", {"note": "n" * (CLIENT_REQUEST_LIMIT + 1)}),
        (
            "note",
            {"note": "", "content_base64": "AAAA" * (CLIENT_REQUEST_LIMIT // 4 + 1)},
        ),
        ("not_declared", {"content_base64": "AAAA" * (CLIENT_REQUEST_LIMIT // 4 + 1)}),
        (
            "upload_material",
            {
                "filename": "a.pdf",
                "mime": "application/pdf",
                "content_base64": "AAAA",
                "note": "n" * CLIENT_REQUEST_LIMIT,
            },
        ),
        ("bounded_small", {"content_base64": "AAAA" * (CLIENT_REQUEST_LIMIT // 4 + 1)}),
        ("unbounded", {"content_base64": "AAAA" * (CLIENT_REQUEST_LIMIT // 4 + 1)}),
        (
            "upload_material",
            {
                "filename": "a.pdf",
                "mime": "application/pdf",
                "content_base64": "!" * (CLIENT_REQUEST_LIMIT + 1),
            },
        ),
    ],
)
def test_extended_budget_rejects_nonfile_or_invalid_binary_without_effects(
    product_http, operation, inputs
):
    status, _ = product_http.post(operation, inputs)
    assert status == 400
    assert product_http.accepted == [] and product_http.received == []
    product_http.state._save.assert_not_called()
    product_http.state._note_call.assert_not_called()


def test_total_json_body_still_has_an_absolute_sixteen_mib_limit(product_http):
    status, _ = product_http.post(
        "upload_material",
        {
            "filename": "a.pdf",
            "mime": "application/pdf",
            "content_base64": "A" * BINARY_CLIENT_REQUEST_LIMIT,
        },
    )
    assert status == 400 and product_http.accepted == []
    product_http.state._save.assert_not_called()


@pytest.mark.parametrize(
    "headers,path,status",
    [
        ({"Origin": "https://other.test"}, "/app-api/office/call", 403),
        ({"Sec-Fetch-Site": "cross-site"}, "/app-api/office/call", 403),
        (
            {"Host": "other.test", "Origin": "https://other.test"},
            "/app-api/office/call",
            404,
        ),
        ({}, "/app-api/other/call", 404),
        ({}, "/gui/office/_api/call", 404),
    ],
)
def test_large_file_does_not_bypass_origin_host_or_app_binding(
    product_http, headers, path, status
):
    inputs = {
        "filename": "receipt.pdf",
        "mime": "application/pdf",
        "content_base64": base64.b64encode(pdf_bytes()).decode(),
    }
    actual, _ = product_http.post("upload_material", inputs, headers=headers, path=path)
    assert actual == status and product_http.accepted == []
    product_http.state._save.assert_not_called()


def test_gui_interface_selection_still_applies_to_binary_upload(product_http):
    product_http.state.app_interfaces["office"] = ("cli",)
    status, _ = product_http.post(
        "upload_material",
        {
            "filename": "receipt.pdf",
            "mime": "application/pdf",
            "content_base64": base64.b64encode(pdf_bytes()).decode(),
        },
    )
    assert status == 404 and product_http.accepted == []


def test_small_requests_keep_the_current_query_and_command_protocol(product_http):
    assert product_http.post("home", {}) == (200, {"records": []})
    assert product_http.post("note", {"note": "Please review the receipt."})[0] == 200
    assert [row[0] for row in product_http.accepted] == ["office.note"]
    assert (
        product_http.post(
            "upload_material",
            {
                "filename": "receipt.pdf",
                "mime": "application/pdf",
                "content_base64": "JVBERi0=",
            },
        )[0]
        == 200
    )
    assert product_http.received == [b"%PDF-"]


def test_shared_client_route_binding_calls_the_same_authorized_public_app(product_http):
    package = SimpleNamespace(
        app_id="office",
        display_name="Office",
        client=SimpleNamespace(
            mode="static", assets=("shared.js",), entrypoint="index.html"
        ),
        client_file=lambda _: SimpleNamespace(
            read_bytes=lambda: b'fetch("/app-api/call");\n'
        ),
    )
    product_http.state.world.apps["office"]._package_manifest = package
    connection = HTTPConnection("127.0.0.1", product_http.port, timeout=5)
    try:
        connection.request("GET", "/shared.js", headers={"Host": "office.test"})
        response = connection.getresponse()
        script = response.read()
        assert response.status == 200
        assert script == b'fetch("/app-api/office/call");\n'
    finally:
        connection.close()
    # The deployed script's literal target is the exact public Host-bound route.
    target = script.split(b'"')[1].decode()
    assert (
        product_http.post("note", {"note": "Shared product request"}, path=target)[0]
        == 200
    )
    assert product_http.accepted[0][0] == "office.note"
    # The documented bare route is bound by Host to the same App, never another.
    assert (
        product_http.post("note", {"note": "Host-bound bare route"}, path="/app-api/call")[0]
        == 200
    )
    assert [row[0] for row in product_http.accepted] == ["office.note", "office.note"]
    assert (
        product_http.post("note", {"note": "Must stay scoped"}, path="/app-api/other/call")[0]
        == 404
    )
    assert len(product_http.accepted) == 2
