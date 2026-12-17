"""Provider teardown must not report its own device EOF as a runtime fault."""

import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.channel import DeviceChannel, FRAME, Kind
from lifeworld.time_runtime.guest import NativeGuest
from lifeworld.time_runtime.gateway import GatewayRelays


class NativeGuestLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_clock_rejects_buffered_product_request_before_upstream(self):
        calendar = Calendar(0, AsyncMock(), AsyncMock(),
                            participant_roles={1: "kernel", 2: "device", 3: "device"})
        await calendar.close()
        target = {"port": 8080, "surface": "product", "upstream": {
            "url": "http://127.0.0.1:1", "host_mode": "preserve",
            "headers": {}, "forward_product_host": False,
        }}
        gateway = GatewayRelays("127.0.0.1", [target], product_time=lambda: 0,
                                product_operation=lambda: calendar.operation("product:late-request"))
        gateway.upstreams[8080].connect = AsyncMock()
        reader = asyncio.StreamReader()
        reader.feed_data(b"GET /application HTTP/1.1\r\nHost: fixture.app\r\n\r\n")
        reader.feed_eof()
        writer = SimpleNamespace(close=Mock())
        await gateway.forward(reader, writer, target)
        gateway.upstreams[8080].connect.assert_not_awaited()
        writer.close.assert_called_once()
        self.assertEqual(gateway.tasks, set())
        self.assertEqual(calendar._operations, {})

    async def test_close_retires_active_product_request_after_clock_stops(self):
        with tempfile.TemporaryDirectory() as temporary:
            settle, next_event = AsyncMock(), AsyncMock()
            calendar = Calendar(0, settle, next_event,
                                participant_roles={1: "kernel", 2: "device", 3: "device"})
            guest = NativeGuest(SimpleNamespace(directory=Path(temporary)), calendar)
            entered, drained = asyncio.Event(), asyncio.Event()

            async def product(reader, writer):
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    entered.set()
                    await reader.read()
                finally:
                    writer.close()
                    await writer.wait_closed()
                    drained.set()

            upstream = await asyncio.start_server(product, "127.0.0.1", 0)
            target = {"port": 8080, "surface": "product", "upstream": {
                "url": f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}",
                "host_mode": "preserve", "headers": {}, "forward_product_host": False,
            }}
            gateway = GatewayRelays("127.0.0.1", [target], product_time=lambda: 0,
                                    product_operation=lambda: calendar.operation("product:pending-response"))
            guest.gateways = gateway
            proxy = await asyncio.start_server(
                lambda reader, writer: gateway.forward(reader, writer, target),
                "127.0.0.1", 0,
            )
            gateway.servers.append(proxy)
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
            closing = None
            try:
                writer.write(b"GET /application HTTP/1.1\r\nHost: fixture.app\r\n\r\n")
                await writer.drain()
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual(len(calendar._operations), 1)
                closing = asyncio.create_task(guest.close())
                done, _ = await asyncio.wait({closing}, timeout=2)
                self.assertIn(closing, done, "guest close waited for connections before cancelling them")
                await closing
                await asyncio.wait_for(drained.wait(), 2)
                self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
                self.assertEqual(gateway.tasks, set())
                self.assertEqual(calendar._operations, {})
                self.assertEqual(calendar.now_ns, 0)
                settle.assert_not_awaited()
                self.assertIsNone(calendar._failure)
            finally:
                pending = tuple(gateway.tasks)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                writer.close()
                await writer.wait_closed()
                proxy.close()
                upstream.close()
                await proxy.wait_closed()
                await upstream.wait_closed()
                if closing is not None:
                    await asyncio.gather(closing, return_exceptions=True)

    async def test_boot_timeout_captures_stage_and_clock_before_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            calendar = Calendar(
                0,
                AsyncMock(),
                AsyncMock(),
                participant_roles={1: "kernel", 2: "device", 3: "device"},
            )
            prepared = SimpleNamespace(
                directory=directory,
                network_device=SimpleNamespace(path="network"),
                process_device=SimpleNamespace(path="process"),
            )
            guest = NativeGuest(prepared, calendar)
            cleanup_evidence = []
            close = guest.close

            async def cleanup():
                cleanup_evidence.append(
                    json.loads((directory / "startup-failure.json").read_text())
                )
                await close()

            guest.close = cleanup
            # The launched devices never publish their readiness sockets.
            guest._spawn = AsyncMock()
            with self.assertRaisesRegex(TimeoutError, "at device_start"):
                await guest.start(bootstrap_timeout=0.02)
            self.assertEqual(len(cleanup_evidence), 1)
            evidence = cleanup_evidence[0]
            self.assertEqual(evidence["stage"], "device_start")
            self.assertEqual(evidence["host_budget_sec"], 0.02)
            self.assertFalse(evidence["clock"]["closed"])
            self.assertIn("meminfo", evidence["host"])
            self.assertTrue(calendar._closed)

    async def test_teardown_device_eof_is_owned_before_child_reaping(self):
        faults = []

        async def abort(error):
            faults.append(error)

        async def settle(cut, minimum):
            return cut

        async def next_event():
            return None

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            calendar = Calendar(
                0,
                settle,
                next_event,
                participant_roles={1: "kernel", 2: "device", 3: "device"},
            )
            guest = NativeGuest(SimpleNamespace(directory=directory), calendar)
            connected = asyncio.get_running_loop().create_future()

            async def serve(reader, writer):
                writer.write(FRAME.pack(Kind.CONNECTED, 0, 0, 0))
                await writer.drain()
                connected.set_result(writer)

            server = await asyncio.start_unix_server(serve, path=directory / "device")
            guest.device = await DeviceChannel.connect(
                directory / "device", clock=SimpleNamespace(abort=abort, epoch_ns=0)
            )
            writer = await connected
            killed = asyncio.Event()
            child = SimpleNamespace(pid=12345, returncode=None)
            guest.children.append(child)
            receipt = directory / "process-owner.json"
            guest._owner_receipts[child.pid] = receipt

            def kill(pid, sig):
                self.assertEqual(pid, child.pid)
                child.returncode = -sig
                receipt.write_text(json.dumps({"complete": True}))
                writer.close()
                killed.set()

            async def reaped():
                await killed.wait()
                await writer.wait_closed()
                # Give an unretired device reader time to observe EOF.
                await asyncio.sleep(0.01)

            guest.watchers.append(asyncio.create_task(reaped()))
            try:
                with patch("lifeworld.time_runtime.guest.os.kill", side_effect=kill):
                    await guest.close()
                self.assertTrue(killed.is_set())
                self.assertEqual(faults, [])
                self.assertIsNone(calendar._failure)
            finally:
                writer.close()
                await writer.wait_closed()
                server.close()
                await server.wait_closed()

    async def test_dependency_timeout_is_not_reported_as_the_whole_bootstrap_budget(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            calendar = Calendar(0, AsyncMock(), AsyncMock(),
                                participant_roles={1: "kernel", 2: "device", 3: "device"})
            prepared = SimpleNamespace(directory=directory,
                                       network_device=SimpleNamespace(path="network"))
            guest = NativeGuest(prepared, calendar)
            guest._spawn = AsyncMock(side_effect=TimeoutError("specific dependency cutoff"))
            close = guest.close

            async def delayed_close():
                # Cleanup can cross the outer deadline; diagnostics must still
                # describe when and why the initial failure actually occurred.
                await asyncio.sleep(.04)
                await close()

            guest.close = delayed_close
            with self.assertRaisesRegex(TimeoutError, "dependency timed out.*specific dependency cutoff") as caught:
                await guest.start(bootstrap_timeout=.02)
            self.assertNotIn("exceeded", str(caught.exception))
            self.assertLess(json.loads((directory / "startup-failure.json").read_text())["host_elapsed_ns"], 20_000_000)
