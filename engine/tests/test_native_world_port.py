import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import unittest
from unittest.mock import patch
from unittest.mock import Mock

from lifeworld.time_runtime.world_port import WorldPort

EXCHANGE = "lifeworld.time_runtime.world_port.WorldPort._exchange"


class WorldPortTests(unittest.IsolatedAsyncioTestCase):
    def state(self, **changes):
        return {
            "run_id": "native-test",
            "epoch_ns": 1_790_000_000_000_000_000,
            "relative_ns": 0,
            "request_sequence": 0,
            "resolution_ns": 1_000_000_000,
            "next_event_ns": 180_000_000_000,
            **changes,
        }

    def response(self, **changes):
        return self.state(**changes)

    def port(self):
        return WorldPort("http://private.invalid/native-time", {}, run_id="native-test")

    async def test_capped_world_cut_is_used_with_exact_bounds_and_sequence(self):
        port = self.port()
        with patch(
            EXCHANGE,
            side_effect=[
                self.response(),
                self.response(
                    relative_ns=180_000_000_000, request_sequence=1, next_event_ns=None
                ),
            ],
        ) as send:
            await port.bind()
            self.assertEqual(await port.settle(600_000_000_000, 0), 180_000_000_000)
            operation, body = send.call_args.args
            self.assertEqual(operation, "settle")
            self.assertEqual(
                json.loads(body),
                {
                    "run_id": "native-test",
                    "request_sequence": 1,
                    "minimum_ns": 0,
                    "relative_ns": 600_000_000_000,
                },
            )

    async def test_nonzero_bound_world_requires_matching_os_checkpoint(self):
        with patch(
            EXCHANGE,
            return_value=self.response(relative_ns=1, request_sequence=1),
        ):
            with self.assertRaisesRegex(RuntimeError, "matching OS checkpoint"):
                await self.port().bind()

    async def test_out_of_bounds_or_changed_identity_is_an_owned_failure(self):
        for bad in (
            {"relative_ns": 601_000_000_000, "request_sequence": 1},
            {"relative_ns": 180_000_000_000, "request_sequence": 1, "epoch_ns": 1},
        ):
            with self.subTest(bad=bad):
                port = self.port()
                with patch(
                    EXCHANGE,
                    side_effect=[self.response(), self.response(**bad)],
                ):
                    await port.bind()
                    with self.assertRaises(RuntimeError):
                        await port.settle(600_000_000_000, 0)

    async def test_extra_or_missing_protocol_fields_are_rejected(self):
        for state in (
            self.state(extra="unsupported"),
            {k: v for k, v in self.state().items() if k != "resolution_ns"},
        ):
            with patch(EXCHANGE, return_value=state):
                with self.assertRaisesRegex(RuntimeError, "incompatible state"):
                    await self.port().bind()

    async def test_private_rpc_ignores_ambient_proxy_and_refuses_redirect(self):
        response = self.state()
        received = []
        redirect = False

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                if redirect:
                    self.send_response(302)
                    self.send_header("Location", "/untrusted-target")
                    self.end_headers()
                else:
                    body = json.dumps(response).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_GET(self):
                received.append(self.path)
                self.send_response(500)
                self.end_headers()

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with patch.dict(
                "os.environ", {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}
            ):
                port = WorldPort(
                    f"http://127.0.0.1:{server.server_port}/native-time",
                    {"Authorization": "Bearer explicit-fixture"},
                    run_id="native-test",
                )
                self.assertEqual(await port.bind(), response)
                for _ in range(100):
                    self.assertEqual(await port.next_event(), response["next_event_ns"])
                redirect = True
                with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
                    await port.settle(100, 0)
            self.assertEqual(received, ["/native-time/bind", "/native-time/settle"])
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()

    async def settling_server(self, handler):
        """A private owner fixture that counts accepted client connections."""
        connections = []

        class Counting(ThreadingHTTPServer):
            def process_request_thread(self, request, address):
                connections.append(address)
                super().process_request_thread(request, address)

        server = Counting(("127.0.0.1", 0), handler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        port = WorldPort(
            f"http://127.0.0.1:{server.server_port}/native-time",
            {},
            run_id="native-test",
        )
        return server, worker, port, connections

    async def test_repeated_settlement_reuses_one_connection(self):
        sequence = [0]

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps(
                    {
                        "run_id": "native-test",
                        "epoch_ns": 1_790_000_000_000_000_000,
                        "relative_ns": sequence[0] * 1_000_000_000,
                        "request_sequence": sequence[0],
                        "resolution_ns": 1_000_000_000,
                        "next_event_ns": None,
                    }
                ).encode()
                sequence[0] += 1
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server, worker, port, connections = await self.settling_server(Handler)
        try:
            await port.bind()
            for step in range(1, 21):
                cut = step * 1_000_000_000
                self.assertEqual(await port.settle(cut, cut - 1_000_000_000), cut)
            # 21 settlements over one kept-alive connection, not 21 handshakes.
            self.assertEqual(len(connections), 1)
        finally:
            port.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()

    async def test_owner_dropping_a_reused_connection_replays_the_same_cut(self):
        served = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                payload = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                served.append(payload)
                if len(served) == 2:
                    # The owner drops the kept-alive connection after accepting
                    # the request and before answering: the exact race an idle
                    # keep-alive timeout creates between two committed seconds.
                    self.close_connection = True
                    return
                committed = min(payload.get("request_sequence", 0), 1)
                body = json.dumps(
                    {
                        "run_id": "native-test",
                        "epoch_ns": 1_790_000_000_000_000_000,
                        "relative_ns": committed * 1_000_000_000,
                        "request_sequence": committed,
                        "resolution_ns": 1_000_000_000,
                        "next_event_ns": None,
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server, worker, port, connections = await self.settling_server(Handler)
        try:
            await port.bind()
            self.assertEqual(await port.settle(1_000_000_000, 0), 1_000_000_000)
            # One retry on a fresh connection, and the dropped settlement is
            # replayed under its own request_sequence rather than advancing
            # native time a second time.
            self.assertEqual(len(connections), 2)
            self.assertEqual(
                [row.get("request_sequence") for row in served], [None, 1, 1]
            )
        finally:
            port.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()

    async def test_a_fresh_connection_failure_is_not_retried(self):
        served = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                served.append(self.path)
                self.close_connection = True

        server, worker, port, connections = await self.settling_server(Handler)
        try:
            with self.assertRaises(Exception):
                await port.bind()
            # Nothing is known about an unanswered request on a connection this
            # client opened, so it is surfaced instead of being sent again.
            self.assertEqual(len(connections), 1)
            self.assertEqual(len(served), 1)
        finally:
            port.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()

    async def test_settlement_reconnects_after_refusal_without_changing_request(self):
        port = self.port()
        port.state = self.state()
        unavailable = Mock()
        unavailable.request.side_effect = ConnectionRefusedError(
            "temporary route outage"
        )
        recovered = Mock()
        recovered.getresponse.return_value.status = 200
        recovered.getresponse.return_value.read.return_value = json.dumps(
            self.state(relative_ns=100, request_sequence=1)
        ).encode()
        with (
            patch.object(port, "_open", side_effect=[unavailable, recovered]),
            patch("lifeworld.time_runtime.world_port.time.sleep"),
        ):
            self.assertEqual(await port.settle(100, 0), 100)
        self.assertEqual(unavailable.request.call_args, recovered.request.call_args)
        self.assertEqual(
            json.loads(recovered.request.call_args.kwargs["body"])["request_sequence"],
            1,
        )

    async def test_persistent_settlement_outage_is_bounded_and_keeps_old_cut(self):
        port = self.port()
        port.state = self.state()
        unavailable = Mock()
        unavailable.request.side_effect = ConnectionRefusedError("still unavailable")
        with (
            patch.object(port, "_open", return_value=unavailable) as opening,
            patch("lifeworld.time_runtime.world_port.time.sleep"),
        ):
            with self.assertRaises(ConnectionRefusedError):
                await port.settle(100, 0)
        self.assertEqual(opening.call_count, 6)
        self.assertEqual(port.state, self.state())

    async def test_private_proxy_lost_committed_response_replays_exact_settlement(self):
        served, business_effects = [], []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                served.append(payload)
                status, headers = 200, {}
                if self.path.endswith("/settle") and not business_effects:
                    business_effects.append(payload["request_sequence"])
                    status = 502
                    headers["x-lifeworld-proxy-error"] = "upstream_transport_error"
                    body = b'{"detail":"runtime ingress unavailable"}'
                else:
                    sequence = 1 if business_effects else 0
                    body = json.dumps({
                        "run_id": "native-test", "epoch_ns": 1790000000000000000,
                        "relative_ns": sequence * 1000000000,
                        "request_sequence": sequence, "resolution_ns": 1000000000,
                        "next_event_ns": None,
                    }).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server, worker, port, connections = await self.settling_server(Handler)
        try:
            await port.bind()
            self.assertEqual(await port.settle(1000000000, 0), 1000000000)
            self.assertEqual(served[1], served[2])
            self.assertEqual([v.get("request_sequence") for v in served], [None, 1, 1])
            self.assertEqual(business_effects, [1])
            self.assertEqual(len(connections), 2)
        finally:
            port.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()

    async def test_unmarked_or_unrelated_http_failures_never_replay(self):
        for operation, status, marker in [
            ("settle", 502, None), ("settle", 503, "upstream_transport_error"),
            ("settle", 401, "upstream_transport_error"),
            ("settle", 502, "unknown"), ("bind", 502, "upstream_transport_error"),
        ]:
            with self.subTest(operation=operation, status=status, marker=marker):
                port = self.port()
                port.state = self.state()
                connection = Mock()
                response = connection.getresponse.return_value
                response.status = status
                response.read.return_value = b"{}"
                response.getheader.side_effect = lambda name: (
                    marker if name == "x-lifeworld-proxy-error" else None
                )
                with patch.object(port, "_open", return_value=connection) as opening:
                    with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                        await port._call(operation, {})
                self.assertEqual(opening.call_count, 1)
                self.assertEqual(connection.request.call_count, 1)
                self.assertEqual(port.state, self.state())

    async def test_persistent_marked_proxy_outage_is_bounded(self):
        port = self.port()
        port.state = self.state()
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 502
        response.read.return_value = b"{}"
        response.getheader.side_effect = lambda name: (
            "upstream_transport_error" if name == "x-lifeworld-proxy-error" else None
        )
        with (
            patch.object(port, "_open", return_value=connection) as opening,
            patch("lifeworld.time_runtime.world_port.time.sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP 502"):
                await port.settle(100, 0)
        self.assertEqual(opening.call_count, 6)
        self.assertEqual(port.state, self.state())
