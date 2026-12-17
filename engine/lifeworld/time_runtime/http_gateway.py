"""A fixed HTTP/1 gateway; guest connections carry one transaction.

Idle preconnects and pooled sockets must not retain an external kernel waiter
after a response. Use ordinary HTTP connection closure, not clock exceptions:
Active requests, including arbitrary SSE, retain their real socket ownership.
The owned application change-subscription protocol alone can park between
messages; every response byte is admitted again before reaching the guest.
An explicit controller-only policy can retain its authenticated time channel.
HTTP framing is owned by h11. This gateway never retries or buffers a response.
"""

import asyncio
from contextlib import AsyncExitStack
from email.utils import formatdate
import re

import h11


def close_headers(headers, *, keep_alive=False):
    excluded = {b"connection", b"keep-alive", b"proxy-connection"}
    for name, value in headers:
        if name.lower() == b"connection":
            excluded.update(part.strip().lower() for part in value.split(b","))
    result = [(name, value) for name, value in headers if name.lower() not in excluded]
    return result if keep_alive else result + [(b"connection", b"close")]


async def next_event(connection, reader):
    while True:
        event = connection.next_event()
        if event is not h11.NEED_DATA:
            return event
        connection.receive_data(await reader.read(65536))


def is_change_subscription_request(request):
    """Recognize only the maintained product protocol, never arbitrary SSE."""
    return (
        request.method == b"GET"
        # Match the App Package identifier contract, including leading '-'/'_'.
        and re.fullmatch(rb"/app-api/[a-z0-9_-]+/changes(?:\?[^#]*)?", request.target)
        is not None
        and not any(
            key.lower() == b"transfer-encoding"
            or (key.lower() == b"content-length" and value != b"0")
            for key, value in request.headers
        )
    )


def _change_subscription_response(event):
    media = [value.split(b";", 1)[0].strip().lower() for key, value in event.headers if key.lower() == b"content-type"]
    return (
        event.status_code == 200
        and media == [b"text/event-stream"]
        and not any(key.lower() == b"content-encoding" and value.lower() != b"identity" for key, value in event.headers)
    )


async def _forward_subscription(client, reader, writer, server, response, admission):
    """Park only before ingress; actual frames retain the usual admission."""
    async def download():
        while True:
            event = await next_event(server, response)
            if not isinstance(event, (h11.Data, h11.EndOfMessage)):
                raise h11.RemoteProtocolError("incomplete application change stream")
            # operation() registers synchronously before its admission await.
            # In particular, no bytes may enter the guest's socket beforehand.
            async with admission():
                writer.write(client.send(event))
                await writer.drain()
            if isinstance(event, h11.EndOfMessage):
                return

    # Only this maintained subscription protocol treats downstream EOF as
    # cancellation. Ordinary HTTP permits a write-half-close while awaiting a
    # response, and retained time channels must not lose next-request bytes.
    async with asyncio.TaskGroup() as group:
        receiving = group.create_task(download())
        disconnected = group.create_task(reader.read(1))
        finished, pending = await asyncio.wait(
            (receiving, disconnected), return_when=asyncio.FIRST_COMPLETED
        )
        if disconnected in finished and disconnected.result():
            raise h11.RemoteProtocolError("application change subscription cannot pipeline requests")
        for task in pending:
            task.cancel()


async def forward_http(
    reader, writer, destination, *, header_timeout=5, product_time=None, admission=None,
    keep_alive=None, product_surface=None, application_request=None,
    cancel_on_client_eof=None,
):
    """``cancel_on_client_eof`` says whether a routed request is model traffic:
    once its body is complete, client EOF abandons the upstream request so the
    model service cancels the provider call and its capacity is released.
``product_surface`` says whether a routed request is product traffic,
    whose idle change subscription may park outside ``admission``. Default: the
    guest gateway's rule, product traffic is the one carrying ``product_time``.
    A router that strips a transport prefix supplies ``application_request``
    after authorization. A fixed upstream preserves the incoming application
    request; its outgoing target may contain another transport prefix.
    """
    if product_surface is None:
        product_surface = lambda: product_time is not None  # noqa: E731
    if product_time is not None and admission is None:
        raise RuntimeError("product HTTP requires a World admission owner")
    client = h11.Connection(h11.SERVER, max_incomplete_event_size=65536)
    while True:
        # This timeout applies only before a request is complete. Never apply it
        # to a model response or upload body, whose lifetime belongs to its caller.
        async with asyncio.timeout(header_timeout):
            request = await next_event(client, reader)
        if isinstance(request, h11.ConnectionClosed):
            return
        if not isinstance(request, h11.Request):
            raise h11.RemoteProtocolError("expected HTTP request")
        # Authenticate and route every request before consulting the retention
        # policy. An already accepted connection confers no further authority.
        outgoing = await destination.prepare(request)
        retain = (
            keep_alive is not None
            and keep_alive()
            and request.http_version == b"1.1"
            and not any(
                any(token.strip() == b"close" for token in value.lower().split(b","))
                for key, value in request.headers if key.lower() == b"connection"
            )
        )
        # Own the complete product request, not just its transport callback.
        # Idle preconnects acquire no World ownership.
        async with AsyncExitStack() as ownership:
            if admission is not None:
                await ownership.enter_async_context(admission())
            await _forward_request(
                client, reader, writer, destination, outgoing, product_time,
                keep_alive=retain,
                # Classify the authorized application path before any next-hop
                # prefix is added. Both native and Engine ingress routes may
                # add prefixes that are not part of the product protocol.
                subscription_admission=(
                    admission
                    if product_surface() and is_change_subscription_request(
                        application_request() if application_request else request
                    )
                    else None
                ),
                release_request=ownership.aclose,
                cancel_on_client_eof=bool(cancel_on_client_eof and cancel_on_client_eof()),
            )
        if not retain or client.our_state is not h11.DONE or client.their_state is not h11.DONE:
            return
        client.start_next_cycle()


async def _forward_request(
    client, reader, writer, destination, outgoing, product_time, *, keep_alive=False,
    subscription_admission=None, release_request=None, cancel_on_client_eof=False,
):
    async with asyncio.timeout(15):
        response, upstream = await destination.connect()
    server = h11.Connection(h11.CLIENT, max_incomplete_event_size=65536)
    try:
        upstream.write(server.send(outgoing))
        await upstream.drain()

        async def upload():
            while True:
                event = await next_event(client, reader)
                if not isinstance(event, (h11.Data, h11.EndOfMessage)):
                    raise h11.RemoteProtocolError("incomplete HTTP request body")
                upstream.write(server.send(event))
                await upstream.drain()
                if isinstance(event, h11.EndOfMessage):
                    return

        async def download():
            while True:
                event = await next_event(server, response)
                if isinstance(event, h11.Response):
                    subscription = (
                        subscription_admission is not None
                        and _change_subscription_response(event)
                    )
                    headers = close_headers(event.headers, keep_alive=keep_alive)
                    if product_time is not None:
                        # The final product boundary covers proxy-generated
                        # errors too. Model/audit traffic retains its host date.
                        headers = [(key, value) for key, value in headers if key.lower() != b"date"]
                        headers.append((b"date", formatdate(product_time() / 1e9, usegmt=True).encode("ascii")))
                    event = h11.Response(
                        status_code=event.status_code, reason=event.reason,
                        headers=headers,
                    )
                    if subscription:
                        # A response header alone cannot retire an unfinished
                        # upload. Only a complete body-free request may park.
                        await sending
                        writer.write(client.send(event))
                        await writer.drain()
                        await release_request()
                        await _forward_subscription(
                            client, reader, writer, server, response, subscription_admission
                        )
                        return
                elif not isinstance(event, (h11.InformationalResponse, h11.Data, h11.EndOfMessage)):
                    raise h11.RemoteProtocolError("incomplete HTTP response")
                writer.write(client.send(event))
                await writer.drain()
                if isinstance(event, h11.EndOfMessage):
                    return

        async def abandoned():
            # A model client that timed out closes its socket while the
            # provider is still thinking; nothing is written back until the
            # first byte, so only a read notices. Without this the upstream
            # call (and every ingress/model slot behind it) stays occupied
            # until the provider finishes, and the client's resend is refused.
            await sending
            if await reader.read(1):
                raise h11.RemoteProtocolError("model client pipelined another request")
            raise ConnectionResetError("model client disconnected before the response completed")

        async with asyncio.TaskGroup() as group:
            sending = group.create_task(upload())
            watcher = group.create_task(abandoned()) if cancel_on_client_eof else None
            await download()
            if watcher is not None:
                watcher.cancel()
            # A server may reject an upload before consuming its complete body.
            # Its complete response is authoritative; do not await more input.
            sending.cancel()
    finally:
        upstream.close()
        await upstream.wait_closed()
