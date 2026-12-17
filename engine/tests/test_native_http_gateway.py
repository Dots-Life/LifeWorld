import asyncio
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace

import h11
import pytest

from lifeworld.time_runtime.http_gateway import forward_http
from lifeworld.time_runtime.upstream import FixedUpstream


def destination(port, prefix=""):
    return FixedUpstream(f"http://127.0.0.1:{port}{prefix}", host_mode="preserve", headers={}, forward_product_host=False)


@pytest.mark.asyncio
async def test_product_http_requires_admission_before_transport():
    with pytest.raises(RuntimeError, match="World admission"):
        await forward_http(None, None, None, product_time=lambda: 0)


@pytest.mark.parametrize(
    "response",
    [
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nOK\r\n0\r\n\r\n",
        b"HTTP/1.0 200 OK\r\n\r\nOK",
    ],
)
@pytest.mark.parametrize("product_time", [None, lambda: 1790000000000000000])
def test_framing_releases_pooled_connection(response, product_time):
    async def run():
        finished = asyncio.Event()

        async def product(reader, writer):
            header = await reader.readuntil(b"\r\n\r\n")
            assert b"connection: close" in header.lower()
            writer.write(response)
            await writer.drain()
            if response.startswith(b"HTTP/1.0"):
                writer.close()
            else:
                assert await reader.read() == b""
                writer.close()
            finished.set()

        upstream = await asyncio.start_server(product, "127.0.0.1", 0)

        async def relay(reader, writer):
            try:
                await forward_http(
                    reader, writer, destination(upstream.sockets[0].getsockname()[1]),
                    product_time=product_time,
                    admission=nullcontext if product_time is not None else None,
                )
            finally:
                writer.close()

        proxy = await asyncio.start_server(relay, "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", proxy.sockets[0].getsockname()[1]
            )
            writer.write(b"GET / HTTP/1.1\r\nHost: fixture.app\r\n\r\n")
            wire = await asyncio.wait_for(reader.read(), 2)
            conn = h11.Connection(h11.CLIENT)
            conn.send(
                h11.Request(method="GET", target="/", headers=[("Host", "fixture.app")])
            )
            conn.send(h11.EndOfMessage())
            conn.receive_data(wire)
            result = conn.next_event()
            assert isinstance(result, h11.Response) and result.status_code == 200
            assert (b"connection", b"close") in result.headers
            dates = [v for k, v in result.headers if k.lower() == b"date"]
            assert dates == ([b"Mon, 21 Sep 2026 14:13:20 GMT"] if product_time else [])
            body = bytearray()
            while not isinstance(event := conn.next_event(), h11.EndOfMessage):
                assert isinstance(event, h11.Data)
                body.extend(event.data)
            assert body == b"OK"
            writer.close()
            await asyncio.wait_for(finished.wait(), 2)
        finally:
            proxy.close()
            upstream.close()
            await proxy.wait_closed()
            await upstream.wait_closed()

    asyncio.run(run())


def test_streaming_upload_continue_and_response_are_not_buffered_or_timed_out():
    async def run():
        release = asyncio.Event()

        async def product(reader, writer):
            header = await reader.readuntil(b"\r\n\r\n")
            assert b"expect: 100-continue" in header.lower()
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await writer.drain()
            assert await reader.readexactly(4) == b"body"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n3\r\none\r\n"
            )
            await writer.drain()
            await release.wait()
            writer.write(b"3\r\ntwo\r\n0\r\n\r\n")
            await writer.drain()
            writer.close()

        upstream = await asyncio.start_server(product, "127.0.0.1", 0)

        async def relay(reader, writer):
            try:
                await forward_http(
                    reader,
                    writer,
                    destination(upstream.sockets[0].getsockname()[1]),
                    header_timeout=0.05,
                )
            finally:
                writer.close()

        proxy = await asyncio.start_server(relay, "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", proxy.sockets[0].getsockname()[1]
            )
            writer.write(
                b"POST / HTTP/1.1\r\nHost: fixture.app\r\nContent-Length: 4\r\nExpect: 100-continue\r\n\r\n"
            )
            assert b"100" in await reader.readuntil(b"\r\n\r\n")
            await asyncio.sleep(0.1)
            writer.write(b"body")
            await writer.drain()
            assert b"200" in await reader.readuntil(b"\r\n\r\n")
            assert await reader.readexactly(8) == b"3\r\none\r\n"
            await asyncio.sleep(0.1)
            release.set()
            assert (await reader.read()).startswith(b"3\r\ntwo\r\n")
            writer.close()
        finally:
            proxy.close()
            upstream.close()
            await proxy.wait_closed()
            await upstream.wait_closed()

    asyncio.run(run())


def test_preconnect_expires_without_opening_upstream():
    async def run():
        accepted = []

        async def relay(reader, writer):
            try:
                with pytest.raises(TimeoutError):
                    await forward_http(
                        reader, writer, destination(1), header_timeout=0.03
                    )
                accepted.append(True)
            finally:
                writer.close()

        server = await asyncio.start_server(relay, "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", server.sockets[0].getsockname()[1]
            )
            assert await asyncio.wait_for(reader.read(), 1) == b""
            assert accepted == [True]
            writer.close()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(run())


class _Admission:
    """Register synchronously, as Calendar.operation does, before any await."""

    def __init__(self):
        self.active = 0
        self.count = 0
        self.registered = asyncio.Queue()
        self.allowed = asyncio.Event()
        self.allowed.set()

    def __call__(self):
        self.active += 1
        self.count += 1
        self.registered.put_nowait(self.count)
        owner = self

        class Permit:
            async def __aenter__(self):
                try:
                    await owner.allowed.wait()
                except BaseException:
                    owner.active -= 1
                    raise

            async def __aexit__(self, *_):
                owner.active -= 1

        return Permit()


@asynccontextmanager
async def _change_gateway(
    *, request=b"GET /app-api/mail/changes?views=%5B%5D HTTP/1.1\r\nHost: mail.app\r\n\r\n",
    status=b"200 OK", content_type=b"text/event-stream; charset=utf-8", product=True,
    prefix="",
):
    owner = _Admission()
    frames = asyncio.Queue()
    errors = []
    tasks = set()
    upstream_closed = asyncio.Event()
    relay_done = asyncio.Event()

    async def product_server(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: " + content_type
                         + b"\r\nTransfer-Encoding: chunked\r\n\r\n")
            await writer.drain()

            async def send():
                while True:
                    frame = await frames.get()
                    if frame is None:
                        return
                    writer.write(frame)
                    await writer.drain()

            async with asyncio.TaskGroup() as group:
                sending = group.create_task(send())
                closed = group.create_task(reader.read())
                _, pending = await asyncio.wait((sending, closed), return_when=asyncio.FIRST_COMPLETED)
                for pending_task in pending:
                    pending_task.cancel()
        finally:
            writer.close()
            upstream_closed.set()
            tasks.discard(task)

    upstream = await asyncio.start_server(product_server, "127.0.0.1", 0)

    async def relay(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)

        class OwnedWriter:
            def write(self, value):
                assert owner.active > 0, "guest-visible bytes require admission"
                writer.write(value)

            async def drain(self):
                await writer.drain()

        try:
            await forward_http(
                reader, OwnedWriter(), destination(upstream.sockets[0].getsockname()[1], prefix),
                product_time=(lambda: 1790000000000000000) if product else None,
                admission=owner,
            )
        except BaseException as error:
            errors.append(error)
        finally:
            writer.close()
            tasks.discard(task)
            relay_done.set()

    proxy = await asyncio.start_server(relay, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
    writer.write(request)
    await writer.drain()
    try:
        headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
        yield SimpleNamespace(
            reader=reader, writer=writer, owner=owner, frames=frames, errors=errors,
            headers=headers, upstream_closed=upstream_closed, relay_done=relay_done,
            tasks=tasks,
        )
    finally:
        writer.close()
        await writer.wait_closed()
        proxy.close()
        upstream.close()
        for task in tuple(tasks):
            task.cancel()
        if tasks:
            await asyncio.wait(tuple(tasks))
        await proxy.wait_closed()
        await upstream.wait_closed()


def _chunk(body):
    return f"{len(body):x}\r\n".encode() + body + b"\r\n"


@pytest.mark.parametrize("app_id", ["mail", "_mail", "-mail", "2nd-app"])
@pytest.mark.parametrize("prefix", ["", "/runs/" + "a" * 64 + "/products"])
@pytest.mark.asyncio
async def test_application_subscription_parks_then_admits_every_visible_frame(app_id, prefix):
    request = f"GET /app-api/{app_id}/changes?views=%5B%5D HTTP/1.1\r\nHost: mail.app\r\n\r\n".encode()
    async with _change_gateway(request=request, prefix=prefix) as stream:
        assert stream.owner.active == 0
        assert await stream.owner.registered.get() == 1
        # Delay admission after the upstream has queued an actual notification.
        # The gateway must register RUN immediately and expose no guest bytes.
        stream.owner.allowed.clear()
        body = b'event: change\ndata: {"revision":"opaque"}\n\n'
        stream.frames.put_nowait(_chunk(body))
        assert await asyncio.wait_for(stream.owner.registered.get(), 2) == 2
        assert stream.owner.active == 1
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(stream.reader.read(1), 0.03)
        stream.owner.allowed.set()
        assert await stream.reader.readexactly(len(_chunk(body))) == _chunk(body)
        assert stream.owner.active == 0
        stream.frames.put_nowait(b"0\r\n\r\n")
        assert await asyncio.wait_for(stream.reader.read(), 2) == b"0\r\n\r\n"
        await asyncio.wait_for(stream.relay_done.wait(), 2)
        assert stream.owner.active == 0 and stream.owner.count == 3
        assert not stream.errors


@pytest.mark.parametrize(
    "options",
    [
        {"request": b"GET /model/events HTTP/1.1\r\nHost: mail.app\r\n\r\n"},
        {"request": b"GET /app-api/mail.app/changes HTTP/1.1\r\nHost: mail.app\r\n\r\n"},
        {"request": b"POST /app-api/mail/changes HTTP/1.1\r\nHost: mail.app\r\nContent-Length: 0\r\n\r\n"},
        {"request": b"GET /app-api/mail/changes HTTP/1.1\r\nHost: mail.app\r\nContent-Length: 1\r\n\r\nx"},
        {"request": b"GET /app-api/mail/changes HTTP/1.1\r\nHost: mail.app\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"},
        {"status": b"403 Forbidden"},
        {"content_type": b"application/json"},
        {"product": False},
    ],
)
@pytest.mark.parametrize("prefix", ["", "/runs/" + "a" * 64 + "/products"])
@pytest.mark.asyncio
async def test_other_streams_never_park_product_ownership(options, prefix):
    async with _change_gateway(**options, prefix=prefix) as stream:
        assert stream.owner.active == stream.owner.count == 1
        stream.frames.put_nowait(_chunk(b"body") + b"0\r\n\r\n")
        assert b"body" in await asyncio.wait_for(stream.reader.read(), 2)
        await asyncio.wait_for(stream.relay_done.wait(), 2)
        assert stream.owner.active == 0 and stream.owner.count == 1
        assert not stream.errors


@pytest.mark.parametrize("prefix", ["", "/runs/" + "a" * 64 + "/products"])
@pytest.mark.asyncio
async def test_idle_subscription_client_disconnect_closes_upstream(prefix):
    async with _change_gateway(prefix=prefix) as stream:
        assert stream.owner.active == 0
        stream.writer.close()
        await asyncio.wait_for(stream.upstream_closed.wait(), 2)
        await asyncio.wait_for(stream.relay_done.wait(), 2)
        assert stream.owner.active == 0
        assert not stream.errors


@pytest.mark.parametrize("frame", [b"invalid chunk\r\n", None])
@pytest.mark.parametrize("prefix", ["", "/runs/" + "a" * 64 + "/products"])
@pytest.mark.asyncio
async def test_subscription_transport_failure_closes_without_leaked_owner(frame, prefix):
    async with _change_gateway(prefix=prefix) as stream:
        stream.frames.put_nowait(frame)
        assert await asyncio.wait_for(stream.reader.read(), 2) == b""
        await asyncio.wait_for(stream.relay_done.wait(), 2)
        assert stream.errors and stream.owner.active == 0


@pytest.mark.parametrize("prefix", ["", "/runs/" + "a" * 64 + "/products"])
@pytest.mark.asyncio
async def test_subscription_cancel_during_pending_admission_retires_owner(prefix):
    async with _change_gateway(prefix=prefix) as stream:
        assert await stream.owner.registered.get() == 1
        stream.owner.allowed.clear()
        stream.frames.put_nowait(_chunk(b"event: change\n\n"))
        assert await asyncio.wait_for(stream.owner.registered.get(), 2) == 2
        assert stream.owner.active == 1
        stream.writer.close()
        await asyncio.wait_for(stream.relay_done.wait(), 2)
        await asyncio.wait_for(stream.upstream_closed.wait(), 2)
        assert stream.owner.active == 0


@pytest.mark.parametrize("model", [True, False])
@pytest.mark.asyncio
async def test_model_client_disconnect_abandons_pending_upstream(model):
    """R191 I-33: a timed-out model client must release the upstream at once."""
    upstream_closed = asyncio.Event()
    request_seen = asyncio.Event()

    async def provider(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        await reader.readexactly(2)
        request_seen.set()
        # Still "thinking": never answers. Only gateway EOF ends this read.
        assert await reader.read() == b""
        upstream_closed.set()
        writer.close()

    upstream = await asyncio.start_server(provider, "127.0.0.1", 0)
    relay_done = asyncio.Event()

    async def relay(reader, writer):
        try:
            await forward_http(
                reader, writer, destination(upstream.sockets[0].getsockname()[1]),
                cancel_on_client_eof=lambda: model,
            )
        except (OSError, ExceptionGroup, h11.ProtocolError):
            pass
        finally:
            writer.close()
            relay_done.set()

    proxy = await asyncio.start_server(relay, "127.0.0.1", 0)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
        writer.write(b"POST /v1/messages HTTP/1.1\r\nHost: model\r\nContent-Length: 2\r\n\r\n{}")
        await writer.drain()
        await asyncio.wait_for(request_seen.wait(), 2)
        writer.close()
        await writer.wait_closed()
        if model:
            await asyncio.wait_for(upstream_closed.wait(), 2)
            await asyncio.wait_for(relay_done.wait(), 2)
        else:
            # Ordinary HTTP permits half-close while awaiting a response.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(upstream_closed.wait(), 0.3)
    finally:
        proxy.close()
        upstream.close()


@pytest.mark.asyncio
async def test_model_response_still_completes_with_disconnect_watch():
    async def provider(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        await reader.readexactly(2)
        await asyncio.sleep(0.05)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
        await writer.drain()
        writer.close()

    upstream = await asyncio.start_server(provider, "127.0.0.1", 0)

    async def relay(reader, writer):
        try:
            await forward_http(
                reader, writer, destination(upstream.sockets[0].getsockname()[1]),
                cancel_on_client_eof=lambda: True,
            )
        finally:
            writer.close()

    proxy = await asyncio.start_server(relay, "127.0.0.1", 0)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
        writer.write(b"POST /v1/messages HTTP/1.1\r\nHost: model\r\nContent-Length: 2\r\n\r\n{}")
        wire = await asyncio.wait_for(reader.read(), 2)
        assert wire.startswith(b"HTTP/1.1 200") and wire.endswith(b"OK")
        writer.close()
    finally:
        proxy.close()
        upstream.close()
