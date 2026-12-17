"""Streaming data plane. Fixed destinations, independent scope authentication.

No proxy replay, redirects, management routes, employee login or request/body
logging. Route records are private controller inputs, not HTTP inputs.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
from urllib.parse import urlsplit

import h11

from lifeworld.time_runtime.http_gateway import forward_http, is_change_subscription_request
from lifeworld.time_runtime.upstream import (
    FixedUpstream,
    clean_request_headers,
    origin_target,
)
from .registry import Registry, TOKEN_HEADER
from .admission import Admission, AdmissionError

_ROUTE = re.compile(rb"/runs/([a-f0-9]{64})/(artifacts|models|products|time)(/.*)")
_MODEL_PATHS = {
    b"/v1/messages",
    b"/v1/chat/completions",
    b"/v1/responses",
    b"/responses",
    b"/v1/messages/count_tokens",
    b"/v1/models",
    b"/models",
}


def one_header(request, name):
    values = [value for key, value in request.headers if key.lower() == name]
    if len(values) != 1:
        raise AdmissionError(401)
    return values[0]


def authority(grant):
    return {key: value for key, value in grant.items() if key != "expires_at"}


class Destination:
    def __init__(self, registry, authenticated=None):
        self.registry = registry
        self.grant = None
        self.route = None
        self.upstream = None
        self.application_request = None
        self.model_execution = None
        self.authenticated = authenticated

    def request(self, request):
        if request.method == b"CONNECT" or any(
            k.lower() == b"upgrade" for k, _ in request.headers
        ):
            raise AdmissionError(403, "tunnel_forbidden")
        origin_target(request.target)
        if request.target == b"/healthz" and request.method == b"GET":
            if self.route is not None:
                raise AdmissionError(403, "connection_route_changed")
            raise AdmissionError(200)
        match = _ROUTE.fullmatch(request.target)
        if not match:
            raise AdmissionError(404, "route_unknown")
        run, scope, target = match.groups()
        route = (run.decode(), scope.decode())
        if self.route is not None and route != self.route:
            raise AdmissionError(403, "connection_route_changed")
        try:
            grant = self.registry.load(*route)
        except (OSError, ValueError, KeyError, TypeError):
            raise AdmissionError(401, "route_unavailable") from None
        token = one_header(request, TOKEN_HEADER.lower().encode())
        if not hmac.compare_digest(
            hashlib.sha256(token).hexdigest(), grant["token_digest"]
        ):
            raise AdmissionError(401, "route_credential_invalid")
        if self.grant is not None and authority(grant) != authority(self.grant):
            raise AdmissionError(401, "connection_grant_changed")
        self.route = route
        self.grant = grant
        headers = clean_request_headers(request.headers)
        parts = urlsplit(grant["url"])
        host = parts.netloc.encode()
        mode = "upstream"
        path = target.split(b"?", 1)[0]
        if scope == b"products":
            host = one_header(request, b"x-lifeworld-product-host")
            if host.decode("ascii").lower() not in grant["hosts"]:
                raise AdmissionError(403, "product_host_forbidden")
            mode = "preserve"
        elif scope == b"time":
            if (
                target not in {b"/native-time/bind", b"/native-time/settle"}
                or request.method != b"POST"
            ):
                raise AdmissionError(403, "time_endpoint_forbidden")
        elif scope == b"artifacts":
            if target != b"/bundle" or request.method not in {b"GET", b"HEAD"}:
                raise AdmissionError(403, "artifact_endpoint_forbidden")
            # The grant pins one exact archive, not an artifact directory.
            target = parts.path.encode()
            grant = {**grant, "url": f"{parts.scheme}://{parts.netloc}"}
        elif path not in _MODEL_PATHS or request.method not in {b"GET", b"POST"}:
            raise AdmissionError(403, "model_endpoint_forbidden")
        if scope == b"models":
            from pathlib import Path
            from lifeworld.model_service.dump import identity_for_token

            credentials = [
                v
                for k, v in request.headers
                if k.lower() in {b"authorization", b"x-api-key"}
            ]
            if (
                not credentials
                or len(set(v.removeprefix(b"Bearer ") for v in credentials)) != 1
            ):
                raise AdmissionError(401, "model_credentials_conflict")
            try:
                identity = identity_for_token(
                    Path(os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"]),
                    credentials[0].removeprefix(b"Bearer ").decode("ascii"),
                )
            except (OSError, ValueError, KeyError):
                raise AdmissionError(401, "model_identity_invalid") from None
            if identity["principal"] != "agent":
                raise AdmissionError(403, "model_principal_forbidden")
            if identity["trial"] != grant["session_id"]:
                token_digest = hashlib.sha256(credentials[0].removeprefix(b"Bearer ")).hexdigest()
                self.model_execution = (grant["session_id"], identity["trial"], token_digest)
                if not self.registry.execution_allows(*self.model_execution):
                    raise AdmissionError(403, "model_execution_unbound")
        headers = [(k, v) for k, v in headers if k.lower() != b"host"] + [
            (b"host", host)
        ]
        self.upstream = FixedUpstream(
            grant["url"], host_mode=mode, headers={}, forward_product_host=False
        )
        # This is the authorized product path, before the Engine gateway's
        # /engine/<namespace>/<service>/<port> transport prefix is added.
        # Protocol ownership must never be inferred from that prefixed target.
        self.application_request = h11.Request(
            method=request.method, target=target, headers=headers
        )
        outgoing = self.upstream.request(self.application_request)
        return outgoing

    async def prepare(self, request):
        # Route locks and identity files may block even on a local filesystem.
        # Keep admission counters on the event loop; only this connection's
        # authorization/routing work runs in the bounded default executor.
        outgoing = await asyncio.to_thread(self.request, request)
        if self.authenticated is not None:
            self.authenticated(self.route, self.application_request)
        return outgoing

    async def connect(self):
        return await self.upstream.connect()

    def keep_alive(self):
        # The private controller clock never belongs to a guest socket waiter.
        # Products, models and artifacts retain their single-request lifecycle.
        return self.grant is not None and self.route[1] == "time"

    def active(self):
        if self.grant is None:
            return True
        try:
            if self.model_execution is not None and not self.registry.execution_allows(*self.model_execution):
                return False
            current = self.registry.load(*self.route)
            # A proven owner may extend retention while an SSE stream is in
            # flight. Every authority/routing field must still be identical.
            return authority(current) == authority(self.grant)
        except (OSError, ValueError, KeyError, TypeError):
            return False


class RuntimeServer:
    def __init__(self, registry, *, maximum_unclassified_connections=1024, admission=None):
        self.registry = registry
        self.maximum_unclassified_connections = maximum_unclassified_connections
        self.tasks = set()
        self.unclassified = 0
        self.admission = admission or Admission()

    async def handle(self, reader, writer):
        owner = asyncio.current_task()
        self.tasks.add(owner)
        transfer = None
        attached = None
        classifying = False
        destination = None

        def authenticated(route, application_request):
            nonlocal attached, classifying
            if attached is None:
                kind = (
                    "subscription"
                    if route[1] == "products" and is_change_subscription_request(application_request)
                    else "request"
                )
                attached = self.admission.attach(route, kind)
                self.unclassified -= 1
                classifying = False

        try:
            # Only unclassified headers share this small pool. Authenticated
            # streams and idle private time channels have scope-owned capacity.
            if self.unclassified >= self.maximum_unclassified_connections:
                raise AdmissionError(503, "unclassified_connections_exhausted")
            self.unclassified += 1
            classifying = True
            destination = Destination(self.registry, authenticated)
            transfer = asyncio.create_task(
                forward_http(
                    reader, writer, destination, header_timeout=15,
                    keep_alive=destination.keep_alive,
                    admission=lambda: self.admission.request(attached),
                    product_surface=lambda: destination.route[1] == "products",
                    application_request=lambda: destination.application_request,
                    cancel_on_client_eof=lambda: destination.route[1] == "models",
                )
            )
            # Revocation/expiry also terminates existing SSE and download streams.
            # This owns no resources or renewals: the trial lifecycle owns them.
            while True:
                done, _ = await asyncio.wait({transfer}, timeout=1)
                if done:
                    await transfer
                    break
                if not await asyncio.to_thread(destination.active):
                    break
        except AdmissionError as error:
            if error.status != 200 and not error.diagnosed:
                # Fixed diagnostic codes only; never log credentials, arbitrary
                # request URLs, product payloads or model prompts.
                logging.getLogger(__name__).warning(
                    "runtime ingress rejected request: status=%s reason=%s run=%s scope=%s",
                    error.status, error.reason,
                    *((destination.route if destination else None) or (None, None)),
                )
            body = json.dumps(
                {"ok": True, "service": "lifeworld-runtime-ingress"}
                if error.status == 200
                else {"error": "request rejected"}
            ).encode()
            response = h11.Connection(h11.SERVER)
            headers = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"connection", b"close"),
            ]
            if destination is not None and destination.route is not None and destination.route[1] == "time":
                # This header belongs only to the private clock transport.
                # An upstream owner's 503 never receives this marker.
                headers.append((b"x-lifeworld-ingress-error", error.reason.encode()))
            writer.write(
                response.send(
                    h11.Response(
                        status_code=error.status,
                        headers=headers,
                    )
                )
            )
            writer.write(response.send(h11.Data(data=body)))
            writer.write(response.send(h11.EndOfMessage()))
            await writer.drain()
        except (OSError, TimeoutError, h11.ProtocolError, ExceptionGroup, UnicodeError) as error:
            # Keep private payloads and exception text out of shared logs.
            # A transport disconnect after submission can hide a committed cut.
            logging.getLogger(__name__).warning(
                "runtime ingress transport failure: error_type=%s errno=%s run=%s scope=%s",
                type(error).__name__, getattr(error, "errno", None),
                *((destination.route if destination else None) or (None, None)),
            )
            # Never invent success after a partially delivered upstream response.
        finally:
            if transfer is not None:
                transfer.cancel()
                try:
                    await transfer
                except (asyncio.CancelledError, Exception):
                    pass
            writer.close()
            if attached is not None:
                self.admission.detach(attached)
            if classifying:
                self.unclassified -= 1
            self.tasks.discard(owner)

    async def close(self):
        pending = tuple(self.tasks)
        for task in pending:
            task.cancel()
        for task in pending:
            try:
                await task
            except asyncio.CancelledError:
                pass


async def serve(args):
    runtime = RuntimeServer(Registry(args.state))
    server = await asyncio.start_server(runtime.handle, args.host, args.port)
    try:
        # start_server already accepts connections. serve_forever's cancellation
        # waits for open clients before returning on Python 3.13, so ownership
        # must close the handlers before waiting for their transports below.
        await asyncio.Future()
    finally:
        server.close()
        await runtime.close()
        await server.wait_closed()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    asyncio.run(serve(parser.parse_args()))
