"""Real Engine streaming responses must reuse the private World TCP session."""

import asyncio
import http.client
import json
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifeworld.core.native_time import NS
from lifeworld.server import http_api
from lifeworld.time_runtime.world_port import WorldPort
from tests.test_native_world_time import mail, scene


@pytest.fixture
def private_server(monkeypatch):
    world, coordinator, _ = scene()
    mail(world, delay=5)
    state = SimpleNamespace(world=world, coordinator=coordinator, _save=Mock())
    monkeypatch.setattr(http_api, "_get_state", lambda: state)

    class Server(http_api.CoordinatedThreadingHTTPServer):
        connections = 0

        def get_request(self):
            request = super().get_request()
            self.connections += 1
            return request

    server = Server(
        ("127.0.0.1", 0),
        http_api.PrivilegedHandler,
        state,
        coordinate_requests=False,
    )
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield world, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()


@pytest.mark.asyncio
async def test_real_world_port_keeps_one_connection_across_business_deadline(
    private_server,
):
    world, server = private_server
    port = WorldPort(
        f"http://127.0.0.1:{server.server_port}/native-time",
        {},
        run_id="transport-test",
    )
    try:
        await port.bind()
        for second in range(1, 21):
            assert await port.settle(second * NS, (second - 1) * NS) == second * NS
        assert server.connections == 1  # bind + 20 real settlements, one TCP session
        assert world.clock.seconds() == 20
        assert (
            world.get_system("communication").messages["mail-1"]["status"]
            == "delivered"
        )
    finally:
        await asyncio.to_thread(port.close)


def test_streamed_response_is_framed_and_honors_explicit_close(private_server):
    _, server = private_server
    client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
    try:
        client.request(
            "POST", "/native-time/bind", json.dumps({"run_id": "framing-test"})
        )
        response = client.getresponse()
        assert response.version == 11
        assert response.getheader("Transfer-Encoding") == "chunked"
        assert not response.will_close
        assert json.loads(response.read())["relative_ns"] == 0
        assert client.sock is not None

        # A non-streaming error must also leave the next response unambiguous.
        client.request("POST", "/native-time/state", "{}")
        response = client.getresponse()
        assert response.status == 400
        assert json.loads(response.read())["code"] == "native_time_invalid"
        client.request(
            "POST",
            "/native-time/settle",
            json.dumps(
                {
                    "run_id": "framing-test",
                    "request_sequence": 1,
                    "minimum_ns": 0,
                    "relative_ns": NS,
                }
            ),
            {"Connection": "close"},
        )
        response = client.getresponse()
        assert json.loads(response.read())["run_id"] == "framing-test"
        assert response.will_close
        assert client.sock is None
        assert server.connections == 1
    finally:
        client.close()
