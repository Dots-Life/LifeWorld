"""Real WorldPort -> authenticated ingress -> Engine time HTTP connection."""

import asyncio
import json
from contextlib import asynccontextmanager
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import h11
import pytest

from lifeworld.core.native_time import NS
from lifeworld.server import http_api
from lifeworld.service_ingress import server as ingress_server
from lifeworld.service_ingress.registry import TOKEN_HEADER, Registry, run_key
from lifeworld.service_ingress.server import RuntimeServer
from lifeworld.service_ingress.admission import Admission, Limits
from lifeworld.time_runtime.world_port import WorldPort
from tests.test_native_world_time import mail, scene


@asynccontextmanager
async def time_chain(tmp_path, monkeypatch):
    world, coordinator, _ = scene()
    mail(world, delay=5)
    state = SimpleNamespace(world=world, coordinator=coordinator, _save=Mock())
    monkeypatch.setattr(http_api, "_get_state", lambda: state)

    class Engine(http_api.CoordinatedThreadingHTTPServer):
        connections = 0

        def get_request(self):
            request = super().get_request()
            self.connections += 1
            return request

    engine = Engine(
        ("127.0.0.1", 0), http_api.PrivilegedHandler, state, coordinate_requests=False
    )
    thread = Thread(target=engine.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    registry = Registry(tmp_path / "routes")
    grant = registry.register(
        "clock-session",
        "time",
        url=f"http://127.0.0.1:{engine.server_port}",
        lifetime_sec=60,
    )
    runtime = RuntimeServer(registry)
    connections = []

    async def accepted(reader, writer):
        connections.append(writer.get_extra_info("peername"))
        await runtime.handle(reader, writer)

    ingress = await asyncio.start_server(accepted, "127.0.0.1", 0)
    address = f"http://127.0.0.1:{ingress.sockets[0].getsockname()[1]}"
    try:
        yield SimpleNamespace(
            world=world,
            engine=engine,
            registry=registry,
            grant=grant,
            runtime=runtime,
            ingress=ingress,
            address=address,
            connections=connections,
        )
    finally:
        ingress.close()
        await runtime.close()
        await ingress.wait_closed()
        await asyncio.to_thread(engine.shutdown)
        engine.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()


async def exchange(
    reader, writer, client, grant, *, path="/native-time/bind", headers=()
):
    body = json.dumps({"run_id": "clock-run"}).encode()
    writer.write(
        client.send(
            h11.Request(
                method="POST",
                target=grant["url_path"] + path,
                headers=[
                    ("Host", "runtime.test"),
                    *grant["headers"].items(),
                    ("Content-Length", str(len(body))),
                    *headers,
                ],
            )
        )
    )
    writer.write(client.send(h11.Data(data=body)))
    writer.write(client.send(h11.EndOfMessage()))
    await writer.drain()
    response, data = None, bytearray()
    async with asyncio.timeout(3):
        while True:
            event = client.next_event()
            if event is h11.NEED_DATA:
                client.receive_data(await reader.read(65536))
            elif isinstance(event, h11.Response):
                response = event
            elif isinstance(event, h11.Data):
                data.extend(event.data)
            elif isinstance(event, h11.EndOfMessage):
                return response, json.loads(data)
            else:
                raise AssertionError(event)


@pytest.mark.asyncio
async def test_more_than_512_product_streams_do_not_reject_world_cuts(
    tmp_path, monkeypatch
):
    streams = set()

    async def streaming(reader, writer):
        streams.add(writer)
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
            )
            await writer.drain()
            await reader.read()
        finally:
            writer.close()
            streams.discard(writer)

    backend = await asyncio.start_server(streaming, "127.0.0.1", 0)
    clients = []
    try:
        async with time_chain(tmp_path, monkeypatch) as chain:
            product_address = f"http://127.0.0.1:{backend.sockets[0].getsockname()[1]}"
            port_number = chain.ingress.sockets[0].getsockname()[1]

            async def product_stream(grant):
                reader, writer = await asyncio.open_connection("127.0.0.1", port_number)
                clients.append(writer)
                headers = "".join(f"{k}: {v}\r\n" for k, v in grant["headers"].items())
                writer.write(
                    (
                        f"GET {grant['url_path']}/stream HTTP/1.1\r\nHost: runtime.test\r\nX-LifeWorld-Product-Host: mail.app\r\n{headers}\r\n"
                    ).encode()
                )
                await writer.drain()
                response = await reader.readuntil(b"\r\n\r\n")
                assert response.startswith(b"HTTP/1.1 200 "), response

            # Six open product streams per Trial, 100 Trials. This exercised
            # the former process-wide cap, while staying within each run's quota.
            async with asyncio.timeout(30):
                for batch in range(10):
                    grants = [
                        chain.registry.register(
                            f"trial-{batch}-{i}",
                            "products",
                            url=product_address,
                            lifetime_sec=120,
                            hosts=["mail.app"],
                        )
                        for i in range(10)
                    ]
                    await asyncio.gather(
                        *(product_stream(grant) for grant in grants for _ in range(6))
                    )
                assert len(streams) == 600
                port = WorldPort(
                    chain.address + chain.grant["url_path"] + "/native-time",
                    chain.grant["headers"],
                    run_id="clock-run",
                )
                try:
                    await port.bind()
                    for second in range(1, 11):
                        assert (
                            await port.settle(second * NS, (second - 1) * NS)
                            == second * NS
                        )
                    assert chain.world.native_clock["request_sequence"] == 10
                    assert (
                        chain.world.get_system("communication").messages["mail-1"][
                            "status"
                        ]
                        == "delivered"
                    )
                    assert chain.runtime.admission.connections["products"] == 600
                finally:
                    await asyncio.to_thread(port.close)
    finally:
        for writer in clients:
            writer.close()
        backend.close()
        await backend.wait_closed()
        for writer in tuple(streams):
            writer.close()


@pytest.mark.asyncio
async def test_time_capacity_is_distinct_from_owner_rejection_and_never_replayed(
    tmp_path, monkeypatch
):
    async with time_chain(tmp_path, monkeypatch) as chain:
        chain.runtime.admission = Admission(limits={"time": Limits(1, 1, 1, 1)})
        route = (run_key("clock-session"), "time")
        lease = chain.runtime.admission.attach(route, "request")
        reserved = True
        port = WorldPort(
            chain.address + chain.grant["url_path"] + "/native-time",
            chain.grant["headers"],
            run_id="clock-run",
        )
        try:
            with pytest.raises(
                RuntimeError,
                match="time ingress rejected request: scope_connections_exhausted",
            ):
                await port.bind()
            assert chain.engine.connections == 0
            assert len(chain.connections) == 1
            chain.runtime.admission.detach(lease)
            reserved = False
            # An explicit new request can proceed. The rejected bind was
            # neither sent upstream nor automatically replayed.
            await port.bind()
            assert chain.engine.connections == 1
        finally:
            if reserved:
                chain.runtime.admission.detach(lease)
            await asyncio.to_thread(port.close)


@pytest.mark.asyncio
@pytest.mark.parametrize("settlements", [10, 250])
async def test_world_port_reuses_carrier_connection_across_real_business_timer(
    tmp_path, monkeypatch, settlements
):
    async with time_chain(tmp_path, monkeypatch) as chain:
        port = WorldPort(
            chain.address + chain.grant["url_path"] + "/native-time",
            chain.grant["headers"],
            run_id="clock-run",
        )
        try:
            await port.bind()
            # Immediately issue the next request after each response; no idle
            # sleep can hide a competing EOF observer stealing its first byte.
            for second in range(1, settlements + 1):
                assert await port.settle(second * NS, (second - 1) * NS) == second * NS
            assert len(chain.connections) == 1
            assert chain.world.clock.seconds() == settlements
            assert (
                chain.world.get_system("communication").messages["mail-1"]["status"]
                == "delivered"
            )
            # Backend lifetimes remain independent and no operation was replayed.
            assert chain.engine.connections == settlements + 1
            assert chain.world.native_clock["request_sequence"] == settlements
        finally:
            await asyncio.to_thread(port.close)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["token", "expired", "revoked", "scope", "run", "authority"]
)
async def test_reused_time_connection_revalidates_authority_before_forwarding(
    tmp_path, monkeypatch, change
):
    async with time_chain(tmp_path, monkeypatch) as chain:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", chain.ingress.sockets[0].getsockname()[1]
        )
        client = h11.Connection(h11.CLIENT)
        try:
            response, _ = await exchange(reader, writer, client, chain.grant)
            assert response.status_code == 200
            assert client.our_state is h11.DONE and client.their_state is h11.DONE
            client.start_next_cycle()
            grant = chain.grant
            expected = 401
            route = chain.registry.path(run_key("clock-session"), "time")
            if change == "token":
                grant = {**grant, "headers": {TOKEN_HEADER: "wrong-token"}}
            elif change == "revoked":
                chain.registry.revoke("clock-session")
            elif change in {"expired", "authority"}:
                saved = json.loads(route.read_text())
                saved["expires_at" if change == "expired" else "url"] = (
                    0 if change == "expired" else "http://127.0.0.1:1"
                )
                route.write_text(json.dumps(saved))
            else:
                grant = chain.registry.register(
                    "clock-session" if change == "scope" else "other-session",
                    "products" if change == "scope" else "time",
                    url=f"http://127.0.0.1:{chain.engine.server_port}",
                    lifetime_sec=60,
                    hosts=["mail.app"] if change == "scope" else [],
                )
                expected = 403
            response, body = await exchange(reader, writer, client, grant)
            assert response.status_code == expected
            assert body == {"error": "request rejected"}
            assert chain.engine.connections == 1
            assert len(chain.connections) == 1
            assert await asyncio.wait_for(reader.read(), 2) == b""
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_time_connection_honors_explicit_close(tmp_path, monkeypatch):
    async with time_chain(tmp_path, monkeypatch) as chain:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", chain.ingress.sockets[0].getsockname()[1]
        )
        try:
            response, _ = await exchange(
                reader,
                writer,
                h11.Connection(h11.CLIENT),
                chain.grant,
                headers=[("Connection", "keep-alive, close")],
            )
            assert response.status_code == 200
            assert (b"connection", b"close") in response.headers
            assert await asyncio.wait_for(reader.read(), 2) == b""
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_retention_renewal_preserves_same_time_connection(tmp_path, monkeypatch):
    async with time_chain(tmp_path, monkeypatch) as chain:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", chain.ingress.sockets[0].getsockname()[1]
        )
        client = h11.Connection(h11.CLIENT)
        try:
            response, _ = await exchange(reader, writer, client, chain.grant)
            assert response.status_code == 200
            chain.registry.renew(
                "clock-session",
                "time",
                token=chain.grant["headers"][TOKEN_HEADER],
                lifetime_sec=120,
            )
            client.start_next_cycle()
            response, _ = await exchange(reader, writer, client, chain.grant)
            assert response.status_code == 200
            assert client.their_state is h11.DONE
            assert len(chain.connections) == 1
            assert chain.engine.connections == 2
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_service_shutdown_closes_active_time_connection_before_waiting(
    tmp_path, monkeypatch
):
    async with time_chain(tmp_path, monkeypatch) as chain:
        ready = asyncio.get_running_loop().create_future()
        start_server = asyncio.start_server

        async def capture_server(*args, **kwargs):
            server = await start_server(*args, **kwargs)
            ready.set_result(server)
            return server

        monkeypatch.setattr(ingress_server.asyncio, "start_server", capture_server)
        serving = asyncio.create_task(
            ingress_server.serve(
                SimpleNamespace(
                    state=tmp_path / "routes",
                    host="127.0.0.1",
                    port=0,
                )
            )
        )
        writer = None
        try:
            server = await asyncio.wait_for(ready, 2)
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", server.sockets[0].getsockname()[1]
            )
            client = h11.Connection(h11.CLIENT)
            response, _ = await exchange(reader, writer, client, chain.grant)
            assert response.status_code == 200
            assert client.their_state is h11.DONE
            serving.cancel()
            done, _ = await asyncio.wait({serving}, timeout=1)
            assert serving in done, "shutdown waited for the client to close first"
            with pytest.raises(asyncio.CancelledError):
                await serving
            assert await asyncio.wait_for(reader.read(), 1) == b""
        finally:
            # Closing the test's client also releases the old deadlocking server
            # path, so a regression reports an assertion rather than hanging.
            if writer is not None:
                writer.close()
                await writer.wait_closed()
            serving.cancel()
            try:
                await asyncio.wait_for(serving, 2)
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["products", "models"])
async def test_guest_service_connections_close_after_one_response(
    tmp_path, monkeypatch, scope
):
    requests = []

    async def backend(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            requests.append(headers)
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            await reader.readexactly(length)
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n{"ok": true}')
            await writer.drain()
        finally:
            writer.close()

    upstream = await asyncio.start_server(backend, "127.0.0.1", 0)
    registry = Registry(tmp_path / "routes")
    grant = registry.register(
        "guest-session",
        scope,
        url=f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}",
        lifetime_sec=60,
        hosts=["mail.app"] if scope == "products" else [],
    )
    headers = [("Connection", "keep-alive")]
    if scope == "products":
        headers.append(("X-LifeWorld-Product-Host", "mail.app"))
    else:
        from lifeworld.model_service.dump import register_identity

        model_root = tmp_path / "models"
        monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(model_root))
        token = register_identity(
            model_root, trial="guest-session", principal="agent", model="fixture"
        )
        headers.append(("x-api-key", token))
    runtime = RuntimeServer(registry)
    server = await asyncio.start_server(runtime.handle, "127.0.0.1", 0)
    writer = None
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.sockets[0].getsockname()[1]
        )
        response, body = await exchange(
            reader,
            writer,
            h11.Connection(h11.CLIENT),
            grant,
            path="/v1/messages",
            headers=headers,
        )
        assert response.status_code == 200 and body == {"ok": True}
        assert (b"connection", b"close") in response.headers
        assert await asyncio.wait_for(reader.read(), 2) == b""
        assert len(requests) == 1
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
        server.close()
        upstream.close()
        await runtime.close()
        await server.wait_closed()
        await upstream.wait_closed()


@pytest.mark.asyncio
async def test_lost_committed_world_cut_recovers_through_real_ingress_and_proxy(
    tmp_path, monkeypatch, caplog
):
    # The body was committed, but the engine connection closes before headers.
    # Exercise the actual HTTP proxy and ingress, not a fake proxy error header.
    proxy = pytest.importorskip("harbor.human_ops.runtime_proxy")
    uvicorn = pytest.importorskip("uvicorn")
    from contextlib import contextmanager
    from copy import deepcopy
    import socket
    from fastapi import FastAPI
    from lifeworld.core.native_time import NativeWorldTime
    from lifeworld.server import long_response

    submitted, delivered, committed = [], [], []
    original_settle = NativeWorldTime.settle
    original_response = long_response.stream_json_response

    def observe_settle(self, **body):
        submitted.append(dict(body))
        return original_settle(self, **body)

    def lose_first_settle_reply(handler, operation):
        if handler.path == "/native-time/settle" and not committed:
            result = operation()
            committed.append((result, deepcopy(chain.world.snapshot())))
            handler.close_connection = True
            return
        return original_response(handler, operation)

    class Server(uvicorn.Server):
        @contextmanager
        def capture_signals(self):
            yield

    monkeypatch.setattr(NativeWorldTime, "settle", observe_settle)
    monkeypatch.setattr(long_response, "stream_json_response", lose_first_settle_reply)
    async with time_chain(tmp_path, monkeypatch) as chain:
        chain.world.bus.subscribe(
            "CommunicationMessageDelivered", lambda event: delivered.append(event.at_sec),
            subscriber_name="recovery-proof",
        )
        app = FastAPI()
        proxy.install_runtime_proxy(app, chain.address)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        server = Server(uvicorn.Config(app, log_level="warning", access_log=False))
        running = asyncio.create_task(server.serve(sockets=[sock]))
        async with asyncio.timeout(10):
            while not server.started:
                if running.done():
                    await running
                await asyncio.sleep(0.01)
        port = WorldPort(
            f"http://127.0.0.1:{sock.getsockname()[1]}/runtime"
            + chain.grant["url_path"] + "/native-time",
            chain.grant["headers"], run_id="clock-run",
        )
        try:
            await port.bind()
            assert await port.settle(10 * NS, 0) == 5 * NS
            assert len(submitted) == 2 and submitted[0] == submitted[1]
            assert delivered == [5]
            assert chain.world.native_clock["request_sequence"] == 1
            assert chain.world.snapshot() == committed[0][1]
            assert "runtime proxy upstream failure" in caplog.text
            assert "RemoteProtocolError" in caplog.text
            assert "Native World settlement reconnect 1" in caplog.text
        finally:
            await asyncio.to_thread(port.close)
            server.should_exit = True
            await running
            sock.close()
