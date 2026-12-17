"""Product transport waits never retain the native World's lifecycle lock."""

import asyncio
from contextlib import asynccontextmanager
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifeworld.core.native_time import NS
from lifeworld.server import http_api
from lifeworld.time_runtime.calendar import Op
from lifeworld.time_runtime.gateway import GatewayRelays
from tests.test_native_world_calendar import engine_calendar
from tests.test_native_world_time import mail


@asynccontextmanager
async def product_server(world, coordinator, handler, *, save=None):
    state = SimpleNamespace(
        world=world,
        coordinator=coordinator,
        _save=save or Mock(),
        _durable_state=SimpleNamespace(needs_component_save=lambda _: True),
    )
    server = http_api.CoordinatedThreadingHTTPServer(("127.0.0.1", 0), handler, state)
    serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serving.start()
    try:
        yield server, state
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        serving.join(timeout=2)
        assert not serving.is_alive()


@asynccontextmanager
async def product_relay(calendar, server):
    target = {
        "port": 18080,
        "surface": "product",
        "upstream": {
            "url": f"http://127.0.0.1:{server.server_port}",
            "host_mode": "preserve",
            "headers": {},
            "forward_product_host": False,
        },
    }
    relay = GatewayRelays(
        "127.0.0.1",
        [target],
        product_time=lambda: calendar.epoch_ns + calendar.now_ns,
        product_operation=lambda: calendar.operation("product:streamed-request"),
    )
    proxy = await asyncio.start_server(
        lambda reader, writer: relay.forward(reader, writer, target), "127.0.0.1", 0
    )
    try:
        yield proxy.sockets[0].getsockname()[1]
    finally:
        proxy.close()
        await proxy.wait_closed()
        await relay.close()


async def wait_for_owner(calendar):
    async with asyncio.timeout(2):
        while "product:streamed-request" not in calendar._world_operations:
            await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [b"", b"GET /mail HTTP/1.1\r\nHost:"])
async def test_idle_or_partial_request_does_not_own_world_lock(monkeypatch, prefix):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, _, calendar, _ = values
        connected = Event()

        class Product(http_api.PublicHandler):
            def setup(self):
                super().setup()
                connected.set()

        async with product_server(world, coordinator, Product) as (server, state):
            _, writer = await asyncio.open_connection("127.0.0.1", server.server_port)
            try:
                writer.write(prefix)
                await writer.drain()
                assert await asyncio.to_thread(connected.wait, 2)
                async with asyncio.timeout(2):
                    async with calendar.operation("product:independent-read"):
                        assert calendar._world_cut_ns == calendar.now_ns
                state._save.assert_not_called()
            finally:
                writer.close()
                await writer.wait_closed()


@pytest.mark.asyncio
async def test_guest_timer_can_finish_product_upload_before_world_lock(monkeypatch):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, _, calendar, pace = values
        observed = []

        class Product(http_api.PublicHandler):
            def do_POST(self):
                observed.append((self._read_body(), world.clock.seconds()))
                mail(world, delay=2)
                self._json({"sent": True})

        async with (
            product_server(world, coordinator, Product) as (server, state),
            product_relay(calendar, server) as port,
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(
                    b"POST /mail HTTP/1.1\r\nHost: mail.app\r\n"
                    b"Content-Length: 2\r\n\r\n{"
                )
                await writer.drain()
                await wait_for_owner(calendar)
                # The evaluated process sleeps before writing the final
                # body byte. Its actual native RUN must remain possible.
                peer = next(iter(calendar._participants))
                calendar.handle(peer, Op.REQUEST, 20, 2 * NS)
                await pace(2)
                run = next(
                    row for row in reversed(peer.writer.messages) if row[0] == Op.RUN
                )
                assert run[2] == 2 * NS
                calendar.handle(peer, Op.ACK, run[1], 0)
                assert observed == []
                state._save.assert_not_called()
                writer.write(b"}")
                await writer.drain()
                response = await asyncio.wait_for(reader.read(), 2)
                assert b'"sent": true' in response
                assert observed == [({}, 2)]
                state._save.assert_called_once()
                assert calendar._failure is None
            finally:
                # Also release the old broken implementation's lock so a
                # regression fails its timer assertion without hanging teardown.
                writer.close()
                await writer.wait_closed()


@pytest.mark.asyncio
async def test_response_backpressure_holds_no_world_lock(monkeypatch):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, _, calendar, pace = values
        writing, release = Event(), Event()
        saved = []

        class Product(http_api.PublicHandler):
            def setup(self):
                super().setup()
                self.network_output = self.wfile

            def do_GET(self):
                mail(world, delay=2)
                self._json({"sent": True})

            def _write_body(self, body):
                if self.wfile is self.network_output:
                    writing.set()
                    assert release.wait(5)
                super()._write_body(body)

        async with (
            product_server(
                world,
                coordinator,
                Product,
                save=lambda: saved.append(world.clock.seconds()),
            ) as (server, _),
            product_relay(calendar, server) as port,
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(b"GET /mail HTTP/1.1\r\nHost: mail.app\r\n\r\n")
                await writer.drain()
                assert await asyncio.to_thread(writing.wait, 2)
                assert saved == [0]  # Commit/save precedes the network write.
                peer = next(iter(calendar._participants))
                calendar.handle(peer, Op.REQUEST, 20, 2 * NS)
                await pace(2)
                assert (
                    world.get_system("communication").messages["mail-1"]["status"]
                    == "delivered"
                )
                assert any(
                    row[0] == Op.RUN and row[2] == 2 * NS
                    for row in peer.writer.messages
                )
                release.set()
                assert b'"sent": true' in await asyncio.wait_for(reader.read(), 2)
                assert calendar._failure is None
            finally:
                release.set()
                writer.close()
                await writer.wait_closed()


@pytest.mark.asyncio
async def test_product_business_and_save_remain_one_serial_lifecycle(monkeypatch):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, _, _, _ = values
        entered, second_entered, release = Event(), Event(), Event()
        order = []

        class Product(http_api.PublicHandler):
            def do_GET(self):
                order.append(self.path + ":begin")
                if self.path == "/first":
                    entered.set()
                    assert release.wait(5)
                else:
                    second_entered.set()
                order.append(self.path + ":end")
                self._json({"ok": True})

        async with product_server(
            world, coordinator, Product, save=lambda: order.append("save")
        ) as (server, _):
            clients = []
            try:
                for path in ("first", "second"):
                    reader, writer = await asyncio.open_connection(
                        "127.0.0.1", server.server_port
                    )
                    clients.append((reader, writer))
                    writer.write(
                        f"GET /{path} HTTP/1.1\r\nHost: mail.app\r\n\r\n".encode()
                    )
                    await writer.drain()
                    if path == "first":
                        assert await asyncio.to_thread(entered.wait, 2)
                assert not await asyncio.to_thread(second_entered.wait, 0.1)
                assert order == ["/first:begin"]
                release.set()
                for reader, _ in clients:
                    assert b'"ok": true' in await asyncio.wait_for(reader.read(), 2)
                assert order == [
                    "/first:begin",
                    "/first:end",
                    "save",
                    "/second:begin",
                    "/second:end",
                    "save",
                ]
            finally:
                release.set()
                for _, writer in clients:
                    writer.close()
                    await writer.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler", [http_api.PublicHandler, http_api.PrivilegedHandler]
)
async def test_health_responds_while_native_cut_owns_world_lock(monkeypatch, handler):
    import json

    async with engine_calendar(monkeypatch) as values:
        world, coordinator, _, _, _ = values
        async with product_server(world, coordinator, handler) as (server, state):
            with coordinator.lifecycle("native_cut_waiting_for_actor"):
                for faulted in (False, True):
                    world.kernel._fault = (
                        {"incident_id": "test-fault"} if faulted else None
                    )
                    reader, writer = await asyncio.open_connection(
                        "127.0.0.1", server.server_port
                    )
                    try:
                        writer.write(
                            b"GET /health HTTP/1.1\r\nHost: localhost\r\n"
                            b"Connection: close\r\n\r\n"
                        )
                        await writer.drain()
                        response = await asyncio.wait_for(reader.read(), 1)
                        headers, body = response.split(b"\r\n\r\n", 1)
                        assert (b" 503 " if faulted else b" 200 ") in headers
                        assert json.loads(body) == {"ok": not faulted}
                    finally:
                        writer.close()
                        await writer.wait_closed()
                world.kernel._fault = None
                state._save.assert_not_called()


@pytest.mark.asyncio
async def test_disconnected_queued_requests_retire_before_world_lock_is_released(
    monkeypatch,
):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, _, _, _ = values
        accepted, finished, called = [], [], []

        class Product(http_api.PublicHandler):
            def setup(self):
                super().setup()
                accepted.append(self)

            def finish(self):
                try:
                    super().finish()
                finally:
                    finished.append(self)

            def do_POST(self):
                called.append(self.path)
                self._json({"ok": True})

        async with product_server(world, coordinator, Product) as (server, state):
            clients = []
            try:
                with coordinator.lifecycle("native_cut_waiting_for_actor"):
                    for _ in range(24):
                        _, writer = await asyncio.open_connection(
                            "127.0.0.1", server.server_port
                        )
                        clients.append(writer)
                        writer.write(
                            b"POST /mail HTTP/1.1\r\nHost: mail.app\r\n"
                            b"Content-Length: 2\r\n\r\n{}"
                        )
                        await writer.drain()
                    async with asyncio.timeout(2):
                        while len(accepted) != len(clients):
                            await asyncio.sleep(0.01)
                    for writer in clients:
                        writer.close()
                        await writer.wait_closed()
                    async with asyncio.timeout(2):
                        while len(finished) != len(clients):
                            await asyncio.sleep(0.01)
                    assert not called
                    state._save.assert_not_called()
                assert not called
            finally:
                for writer in clients:
                    writer.close()
                    await writer.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "framing",
    [
        b"Content-Length: -1\r\n",
        b"Content-Length: 1\r\nContent-Length: 2\r\n",
        b"Transfer-Encoding: chunked\r\n",
    ],
)
async def test_invalid_product_framing_never_enters_business(monkeypatch, framing):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, _, _, _ = values
        called = Mock()

        class Product(http_api.PublicHandler):
            def do_POST(self):
                called()

        async with product_server(world, coordinator, Product) as (server, state):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", server.server_port
            )
            try:
                writer.write(
                    b"POST / HTTP/1.1\r\nHost: mail.app\r\n" + framing + b"\r\n"
                )
                await writer.drain()
                assert b" 400 " in await asyncio.wait_for(reader.read(), 2)
                called.assert_not_called()
                state._save.assert_not_called()
            finally:
                writer.close()
                await writer.wait_closed()
