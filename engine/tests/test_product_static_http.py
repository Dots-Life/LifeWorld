"""Declared product assets must work through the real public HTTP dispatcher."""

from contextlib import nullcontext
from http.client import HTTPConnection
import json
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifeworld.server import http_api


@pytest.mark.parametrize("prefix", ["", "assets/", "build/ui/"])
def test_declared_website_files_use_their_manifest_paths(monkeypatch, prefix):
    files = {
        "index.html": (
            '<html><head><title>Office</title><link rel="stylesheet" href="/'
            + prefix
            + 'app.css"></head><body><main id="app"></main><script type="module" src="/'
            + prefix
            + 'app.js"></script></body></html>'
        ).encode(),
        prefix + "app.js": b'fetch("/' + prefix.encode() + b'config.json")',
        prefix + "app.css": b"body{margin:0}",
        prefix + "config.json": json.dumps(
            {
                "app_id": "office",
                "operations": [{"name": "home", "output_schema": {"type": "object"}}],
                "due_at": "tomorrow",
                "at_sec": 123,
            }
        ).encode(),
    }
    package = SimpleNamespace(
        app_id="office",
        display_name="Office",
        client=SimpleNamespace(
            mode="static",
            assets=tuple(k for k in files if k != "index.html"),
            entrypoint="index.html",
        ),
        client_file=lambda name: SimpleNamespace(read_bytes=lambda: files[name]),
    )
    selected = {"kind": "website"}
    state = SimpleNamespace(
        world=SimpleNamespace(
            apps={"office": SimpleNamespace(_package_manifest=package)},
            clock=SimpleNamespace(iso=lambda: "2026-11-02T10:00:00+08:00"),
            kernel=SimpleNamespace(faulted=False),
        ),
        domain_apps={"office.test": "office"},
        app_interfaces={"office": ("gui",)},
        allow_loopback_gui=False,
        environment_package=SimpleNamespace(
            app=lambda _: SimpleNamespace(gui_client=selected)
        ),
        coordinator=SimpleNamespace(lifecycle=lambda *_, **__: nullcontext()),
        _durable_state=SimpleNamespace(needs_component_save=lambda _: False),
        sync=Mock(),
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    server = http_api.CoordinatedThreadingHTTPServer(
        ("127.0.0.1", 0), http_api.PublicHandler, state
    )
    serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serving.start()

    def get(path, *, host="office.test", headers=None):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        try:
            connection.request("GET", path, headers={"Host": host, **(headers or {})})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    try:
        assert get("/")[0] == 200
        assert get("/index.html")[0] == 200
        for name, media in [("app.js", "text/javascript"), ("app.css", "text/css")]:
            status, headers, body = get("/" + prefix + name + "?cache=1")
            assert status == 200 and headers["Content-Type"] == media
            assert headers["Cache-Control"] == "no-store" and body.startswith(
                files[prefix + name]
            )
        assert get("/" + prefix + "config.json")[0] == 403
        context = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}
        status, _, body = get("/" + prefix + "config.json", headers=context)
        assert status == 200
        value = json.loads(body)
        assert value["estimated_completion_at"] == "tomorrow" and "at_sec" not in value
        assert "output_schema" not in value["operations"][0]
        assert (
            get(
                "/" + prefix + "config.json",
                headers={**context, "Sec-Fetch-Site": "cross-site"},
            )[0]
            == 403
        )
        assert get("/" + prefix + "app.js", host="other.test")[0] == 404
        for path in [
            "/private.json",
            "/other/app.js",
            "/%2e%2e/config.json",
            "/app.py",
        ]:
            assert get(path)[0] == 404
        selected["kind"] = "native"
        assert get("/" + prefix + "app.js")[0] == 404
    finally:
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)
        assert not serving.is_alive()
