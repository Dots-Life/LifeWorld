"""Live websites wait for public data changes without clock-driven traffic."""

from copy import deepcopy
from http.client import HTTPConnection
from io import BytesIO
import json
import select
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode, urlparse

import pytest

from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from lifeworld.core.world import World
from lifeworld.gui.client_changes import AppQueryChanges
from lifeworld.gui.static_client import serve_client_api
from lifeworld.server.http_api import CoordinatedThreadingHTTPServer, PublicHandler
from tests.test_static_client_access_contract import Handler


def fixture():
    data = {"records": [{"id": "one", "status": "pending"}], "now": "Monday"}
    operation = SimpleNamespace(
        name="home", interaction_kind="query", view_model=("records", "now")
    )
    protocol = SimpleNamespace(
        manifest=SimpleNamespace(
            interaction=SimpleNamespace(operations=[operation]),
            runtime=SimpleNamespace(kind="python"),
            actions=[],
        ),
        is_query=lambda name: name == "home",
        query=Mock(side_effect=lambda *_args: deepcopy(data)),
        execute=Mock(),
    )
    service = SimpleNamespace(
        renderer_protocol=lambda app_id: protocol,
        adapter=SimpleNamespace(
            read_view=Mock(side_effect=lambda *_args: deepcopy(data))
        ),
    )
    views = [{"operation": "home", "inputs": {}, "fields": ["records"]}]
    return data, service, views


def test_clock_only_and_private_owner_changes_never_run_page_queries():
    data, service, views = fixture()
    hub = AppQueryChanges(service)
    subscription = hub.subscribe("office", views)
    try:
        assert subscription.take()[0] == "change"
        service.adapter.read_view.reset_mock()
        data["now"] = "Next Monday"
        for _ in range(1000):
            hub.publish(
                hub.prepare({"world_sec", "datetime", "native_clock", "actors"})
            )
        service.adapter.read_view.assert_not_called()
        assert subscription.take() is None
        assert not select.select([subscription.reader], [], [], 0)[0]
        # An unrelated business event may check the view but reveals nothing
        # when this page's selected public records did not change.
        hub.publish(hub.prepare({"systems"}))
        assert subscription.take() is None
        data["records"][0]["status"] = "approved"
        hub.publish(hub.prepare({"systems"}))
        event, value = subscription.take()
        assert event == "change" and set(value) == {"revision"}
        assert len(value["revision"]) == 32
    finally:
        hub.close()


def test_notifications_coalesce_and_disconnected_subscriptions_are_removed():
    data, service, views = fixture()
    hub = AppQueryChanges(service)
    subscription = hub.subscribe("office", views)
    for status in ("paid", "received", "approved"):
        data["records"][0]["status"] = status
        hub.publish(hub.prepare({"systems"}))
    assert subscription.take()[0] == "change"
    assert subscription.take() is None
    subscription.close()
    service.adapter.read_view.reset_mock()
    hub.publish(hub.prepare({"systems"}))
    service.adapter.read_view.assert_not_called()


def test_only_browser_visible_fields_affect_a_revision():
    data, service, views = fixture()
    data["records"][0].update(at_sec=1, created_sec=2, expires_sec=3, due_at="Tuesday")
    hub = AppQueryChanges(service)
    subscription = hub.subscribe("office", views)
    try:
        subscription.take()
        data["records"][0].update(at_sec=11, created_sec=12, expires_sec=13)
        hub.publish(hub.prepare({"systems"}))
        assert subscription.take() is None
        data["records"][0]["due_at"] = "Wednesday"
        hub.publish(hub.prepare({"systems"}))
        assert subscription.take()[0] == "change"
    finally:
        hub.close()


def test_declarative_list_envelope_is_a_declared_public_projection():
    data, service, views = fixture()
    manifest = service.renderer_protocol("office").manifest
    manifest.runtime.kind = "declarative"
    manifest.interaction.operations[0].view_model = ("id", "status")
    manifest.actions = [SimpleNamespace(name="home", kind="list", collection="records")]
    hub = AppQueryChanges(service)
    subscription = hub.subscribe("office", views)
    try:
        assert subscription.take()[0] == "change"
        data["records"][0]["status"] = "approved"
        hub.publish(hub.prepare({"systems"}))
        assert subscription.take()[0] == "change"
    finally:
        hub.close()


@pytest.mark.parametrize(
    "views",
    [
        [],
        [{"operation": "home", "inputs": {}, "fields": ["private"]}],
        [{"operation": "pay", "inputs": {}, "fields": ["records"]}],
        [{"operation": "home", "inputs": [], "fields": ["records"]}],
        [{"operation": "home", "inputs": {}, "fields": ["records"], "internal": True}],
    ],
)
def test_subscription_accepts_only_declared_query_inputs_and_fields(views):
    _, service, _ = fixture()
    with pytest.raises(ValueError):
        AppQueryChanges(service).subscribe("office", views)
    service.adapter.read_view.assert_not_called()


def test_query_http_uses_read_view_and_skips_unchanged_world_save():
    _, service, _ = fixture()
    body = json.dumps(
        {"operation": "home", "inputs": {}, "request_id": "read-1"}
    ).encode()
    handler = Handler(
        {
            "Origin": "https://office.test",
            "Host": "office.test",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
    )
    handler.rfile = BytesIO(body)
    app = SimpleNamespace(
        _snapshot_runtime=lambda: {"client_state": {"recent_searches": []}}
    )
    state = SimpleNamespace(
        world=SimpleNamespace(apps={"office": app}),
        svc=service,
        _save=Mock(),
        _note_call=Mock(),
    )
    assert serve_client_api(handler, state, "/app-api/office/call", post=True)
    service.renderer_protocol("office").query.assert_called_once_with("home", {})
    service.renderer_protocol("office").execute.assert_not_called()
    state._save.assert_called_once_with(skip_clock_only=True)
    state._note_call.assert_called_once_with("gui.json:office.home")


def test_subscription_failure_before_durability_never_starts_a_success_stream():
    _, service, views = fixture()
    stream = Mock()
    app = SimpleNamespace(
        _snapshot_runtime=Mock(side_effect=[{}, {"materialized": True}])
    )
    state = SimpleNamespace(
        world=SimpleNamespace(apps={"office": app}),
        svc=service,
        client_changes=SimpleNamespace(subscribe=Mock(return_value=stream)),
        _save=Mock(side_effect=RuntimeError("storage unavailable")),
    )
    handler = Handler(
        {
            "Host": "office.test",
            "Origin": "https://office.test",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
        }
    )
    handler.path = "/app-api/office/changes?" + urlencode({"views": json.dumps(views)})
    handler.defer_product_response = Mock()
    with pytest.raises(RuntimeError, match="storage unavailable"):
        serve_client_api(handler, state, "/app-api/office/changes")
    stream.close.assert_called_once()
    handler.defer_product_response.assert_not_called()


def test_sse_waits_outside_world_lock_and_streams_real_changes(monkeypatch):
    data, service, views = fixture()
    world = World(seed=17)
    world.ctx._apps["office"] = SimpleNamespace(_snapshot_runtime=lambda: {})
    hub = AppQueryChanges(service)
    state = SimpleNamespace(
        world=world,
        coordinator=WorldRuntimeCoordinator(world),
        svc=service,
        client_changes=hub,
        _save=Mock(),
        _durable_state=SimpleNamespace(needs_component_save=lambda _: False),
    )
    monkeypatch.setattr("lifeworld.server.http_api._get_state", lambda: state)

    class Product(PublicHandler):
        def _host_app(self, _state):
            return "office"

        def _interface_allows_app(self, _state, app_id, interface):
            return app_id == "office" and interface == "gui"

        def do_GET(self):
            serve_client_api(self, state, urlparse(self.path).path)

    server = CoordinatedThreadingHTTPServer(("127.0.0.1", 0), Product, state)
    serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serving.start()
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
    response = None
    try:
        connection.request(
            "GET",
            "/app-api/office/changes?" + urlencode({"views": json.dumps(views)}),
            headers={
                "Host": "office.test",
                "Origin": "http://office.test",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
            },
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/event-stream")
        assert response.readline() == b"event: change\n"
        assert set(json.loads(response.readline().removeprefix(b"data: "))) == {
            "revision"
        }
        assert response.readline() == b"\n"
        # The next independent operation can acquire the World while the
        # subscription has no output. This would deadlock under the old finite
        # response transaction wrapper.
        assert state.coordinator._lock.acquire(timeout=0.5)
        try:
            world.clock.skip_to(7 * 86400)
            hub.publish(hub.prepare({"world_sec", "datetime"}))
            assert not select.select([response.fp.raw._sock], [], [], 0.02)[0]
            data["records"][0]["status"] = "received"
            hub.publish(hub.prepare({"systems"}))
        finally:
            state.coordinator._lock.release()
        assert response.readline() == b"event: change\n"
        assert "revision" in json.loads(response.readline().removeprefix(b"data: "))
        assert response.readline() == b"\n"
        state._save.assert_not_called()
    finally:
        if response is not None:
            response.close()
        connection.close()
        hub.close()
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)
