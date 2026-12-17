"""Transport disconnects do not become Engine defects or trigger retries."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifeworld.server import http_api


def test_removed_progress_route_cannot_invoke_actor(monkeypatch):
    runtime = Mock()
    state = SimpleNamespace(
        world=SimpleNamespace(actor_runtime=runtime), sync=Mock(), _save=Mock()
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    handler = object.__new__(http_api.PrivilegedHandler)
    handler.path = "/agent-progress"
    handler._read_body = lambda: {
        "message": "The documents have been delivered.",
        "request_id": "native-turn-1",
    }
    handler._json = Mock()
    handler._do_POST()
    assert handler._json.call_args.args[1] == 404
    assert runtime.mock_calls == []
    state._save.assert_not_called()


@pytest.mark.parametrize("method", ["do_GET", "do_POST"])
@pytest.mark.parametrize("failure", [BrokenPipeError, ConnectionResetError])
def test_closed_response_is_not_an_engine_incident(monkeypatch, method, failure):
    handler = object.__new__(http_api.PublicHandler)
    handler.path = "/health" if method == "do_GET" else "/missing"
    handler.headers = {}
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    handler._404 = lambda: handler._json({"missing": True}, 404)
    handler.wfile = SimpleNamespace(write=Mock(side_effect=failure("closed")))
    state = SimpleNamespace(sync=Mock(), domain_apps={})
    handler.server = SimpleNamespace(
        engine_state=SimpleNamespace(
            world=SimpleNamespace(kernel=SimpleNamespace(faulted=False))
        )
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    incident = Mock()
    monkeypatch.setattr(http_api, "_record_incident", incident)
    with pytest.raises(http_api.ClientDisconnected):
        getattr(handler, method)()
    assert handler.wfile.write.call_count == 1
    incident.assert_not_called()


def test_engine_exception_is_still_diagnosed(monkeypatch):
    handler = object.__new__(http_api.PublicHandler)
    handler.path, handler.headers = "/notify", {}
    handler._json = Mock()
    monkeypatch.setattr(
        http_api,
        "_get_state",
        lambda: SimpleNamespace(sync=Mock(side_effect=BrokenPipeError("internal"))),
    )
    incident = Mock(return_value="internal-error")
    monkeypatch.setattr(http_api, "_record_incident", incident)
    handler.do_GET()
    incident.assert_called_once()
    assert handler._json.call_args.args[1] == 503


@pytest.mark.parametrize("business_error", [False, True])
def test_json_product_errors_preserve_business_failures_and_log_internal_faults(
    monkeypatch, business_error
):
    import io
    import json

    from lifeworld.server.service import ToolError

    error = (
        ToolError("预约时间已被占用。", code="slot_taken", status=409)
        if business_error
        else ValueError("internal schema /engine/private/state.json")
    )
    protocol = SimpleNamespace(
        execute=Mock(side_effect=error), is_query=lambda _: False
    )
    state = SimpleNamespace(
        sync=Mock(),
        _note_call=Mock(),
        _save=Mock(),
        svc=SimpleNamespace(renderer_protocol=lambda _: protocol),
    )
    handler = object.__new__(http_api.PublicHandler)
    handler.path = "/app-api/appointments/call"
    body = json.dumps({"operation": "book", "inputs": {}}).encode()
    handler.headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "Host": "appointments.example.cn",
        "Origin": "https://appointments.example.cn",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
    }
    handler.rfile = io.BytesIO(body)
    handler._json = Mock()
    handler._host_app = lambda _: "appointments"
    handler._interface_allows_app = lambda *_: True
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    incident = Mock(return_value="support-reference")
    monkeypatch.setattr(http_api, "_record_incident", incident)
    handler.do_POST()
    payload, status = handler._json.call_args.args
    if business_error:
        assert status == 409 and payload["code"] == "slot_taken"
        incident.assert_not_called()
    else:
        assert status == 503 and "support-reference" in payload["error"]
        assert "engine" not in json.dumps(payload)
        incident.assert_called_once_with(error, surface="public_post")
    state._save.assert_not_called()


def test_transport_failure_is_logged_once_without_trace_or_second_response(
    monkeypatch, capsys
):
    server = object.__new__(http_api.CoordinatedThreadingHTTPServer)
    server.coordinate_requests = True
    server.server_address = ("localhost", 8080)
    server.engine_state = SimpleNamespace(
        coordinator=SimpleNamespace(lifecycle=lambda _op: nullcontext()),
        world=SimpleNamespace(kernel=SimpleNamespace(faulted=False)),
        _durable_state=SimpleNamespace(needs_component_save=lambda _world: False),
    )
    finish = Mock(side_effect=http_api.ClientDisconnected("closed"))
    monkeypatch.setattr(http_api.ThreadingHTTPServer, "finish_request", finish)
    server.finish_request(None, ("localhost", 1))
    finish.assert_called_once()
    output = capsys.readouterr().err
    assert "lifeworld_client_disconnected" in output
    assert "programmer_fault" not in output and "Traceback" not in output


@pytest.mark.parametrize("faulted", [False, True])
def test_privileged_runtime_health_does_not_advance_or_resettle_world(
    monkeypatch, faulted
):
    from lifeworld.core.world import World

    world = World(seed=7)
    if faulted:
        world.kernel.mark_fault(
            "persistence_failure", "world_state_save", message="disk failed"
        )
    state = SimpleNamespace(world=world, sync=Mock(), coordinator=Mock())
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    handler = object.__new__(http_api.PrivilegedHandler)
    handler.path = "/runtime-health"
    handler._json = Mock()
    handler.do_GET()
    response = handler._json.call_args.args[0]
    assert response["ok"] is not faulted
    if faulted:
        assert response["incident"] == {
            "incident_id": "incident-000000",
            "code": "persistence_failure",
            "phase": "world_state_save",
            "message": "disk failed",
        }
    else:
        assert response["incident"] is None
    state.sync.assert_not_called()
    state.coordinator.lifecycle.assert_not_called()
    assert world.clock.seconds() == 0


def test_runtime_health_sees_complete_incident_before_diagnostics_finish(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from lifeworld.core.world import World

    world = World(seed=7)
    entered, release = Event(), Event()
    original = world.kernel.incidents.record

    def slow_record(**kwargs):
        entered.set()
        assert release.wait(5)
        return original(**kwargs)

    monkeypatch.setattr(world.kernel.incidents, "record", slow_record)
    monkeypatch.setattr(http_api, "_get_state", lambda: SimpleNamespace(world=world))
    handler = object.__new__(http_api.PrivilegedHandler)
    handler.path, handler._json = "/runtime-health", Mock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(
            world.kernel.mark_fault,
            "persistence_failure",
            "save",
            message="disk failed",
        )
        try:
            assert entered.wait(5)
            handler.do_GET()
            assert handler._json.call_args.args[0] == {
                "ok": False,
                "actors": None,
                "components": {"failure_count": 0, "active_count": 0, "failures": []},
                "incident": {
                    "incident_id": "incident-000000",
                    "code": "persistence_failure",
                    "phase": "save",
                    "message": "disk failed",
                },
            }
        finally:
            release.set()
        result.result(timeout=5)


def test_runtime_health_is_not_an_application_endpoint(monkeypatch):
    monkeypatch.setattr(
        http_api, "_get_state", lambda: SimpleNamespace(sync=Mock(), domain_apps={})
    )
    monkeypatch.setattr(
        "lifeworld.gui.static_client.serve_client_api", lambda *_args: False
    )
    monkeypatch.setattr(
        "lifeworld.gui.client_sessions.serve_desktop_api", lambda *_args: False
    )
    handler = object.__new__(http_api.PublicHandler)
    handler.path, handler.headers = "/runtime-health", {}
    handler._404, handler._json = Mock(), Mock()
    handler.do_GET()
    handler._404.assert_called_once()
    handler._json.assert_not_called()


def test_private_health_http_remains_available_during_busy_lifecycle(monkeypatch):
    import json
    from threading import Thread
    from urllib.request import urlopen

    from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
    from lifeworld.core.world import World

    world = World(seed=7)
    coordinator = WorldRuntimeCoordinator(world)
    state = SimpleNamespace(world=world, coordinator=coordinator)
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    server = http_api.CoordinatedThreadingHTTPServer(
        ("127.0.0.1", 0),
        http_api.PrivilegedHandler,
        state,
        coordinate_requests=False,
    )
    serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serving.start()
    try:
        with coordinator.lifecycle("busy_business_request"):
            url = f"http://127.0.0.1:{server.server_port}/runtime-health"
            with urlopen(url, timeout=2) as response:
                assert json.load(response) == {
                    "ok": True,
                    "incident": None,
                    "actors": None,
                    "components": {
                        "failure_count": 0,
                        "active_count": 0,
                        "failures": [],
                    },
                }
        assert world.clock.seconds() == 0
    finally:
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)
        assert not serving.is_alive()
