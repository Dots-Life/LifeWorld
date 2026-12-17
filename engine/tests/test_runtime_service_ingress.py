import asyncio
from contextlib import asynccontextmanager
import json

import h11
import pytest

from lifeworld.service_ingress.registry import TOKEN_HEADER, Registry, run_key
from lifeworld.service_ingress.server import AdmissionError, Destination, RuntimeServer


def request(grant, path, *, method="GET", headers=()):
    return h11.Request(
        method=method,
        target=grant["url_path"] + path,
        headers=[
            ("Host", "runtime.corp.test"),
            *grant["headers"].items(),
            *headers,
        ],
    )


def test_scope_trial_host_and_path_are_independent_boundaries(tmp_path):
    registry = Registry(tmp_path / "routes")
    product = registry.register(
        "trial-a",
        "products",
        url="http://10.0.0.1:30000",
        lifetime_sec=60,
        hosts=["mail.app"],
    )
    clock = registry.register(
        "trial-a", "time", url="http://10.0.0.1:30001", lifetime_sec=60
    )
    other = registry.register(
        "trial-b",
        "products",
        url="http://10.0.0.2:30000",
        lifetime_sec=60,
        hosts=["mail.app"],
    )
    outgoing = Destination(registry).request(
        request(
            product,
            "/mcp/mail/call?a=1&a=2",
            method="POST",
            headers=[
                ("X-LifeWorld-Product-Host", "mail.app"),
                ("Authorization", "Bearer product-user"),
                ("X-Forwarded-Host", "admin"),
            ],
        )
    )
    assert outgoing.target == b"/mcp/mail/call?a=1&a=2"
    assert dict(outgoing.headers)[b"host"] == b"mail.app"
    assert dict(outgoing.headers)[b"authorization"] == b"Bearer product-user"
    assert not any(
        key.startswith((b"x-lifeworld-", b"x-forwarded-"))
        for key, _ in outgoing.headers
    )
    attacks = [
        request(
            {**clock, "headers": product["headers"]}, "/native-time/bind", method="POST"
        ),
        request(
            {**other, "headers": product["headers"]},
            "/",
            headers=[("X-LifeWorld-Product-Host", "mail.app")],
        ),
        request(product, "/", headers=[("X-LifeWorld-Product-Host", "admin.app")]),
        request(clock, "/state", method="POST"),
        request(clock, "/native-time/settle?admin=1", method="POST"),
        request(
            product,
            "/%252e%252e/time/native-time/bind",
            headers=[("X-LifeWorld-Product-Host", "mail.app")],
        ),
    ]
    for attack in attacks:
        with pytest.raises((AdmissionError, h11.RemoteProtocolError)):
            Destination(registry).request(attack)
    accepted = Destination(registry).request(
        request(
            clock,
            "/native-time/settle",
            method="POST",
            headers=[("Authorization", "Bearer private-clock")],
        )
    )
    assert accepted.target == b"/native-time/settle"
    assert dict(accepted.headers)[b"authorization"] == b"Bearer private-clock"


def test_grants_are_immutable_private_and_recovery_revokes_them(tmp_path, monkeypatch):
    from lifeworld.service_ingress.registry import revoke_session

    registry = Registry(tmp_path / "routes")
    artifact = registry.register(
        "run", "artifacts", url="http://10.0.0.1:19182/abc.tar.zst", lifetime_sec=60
    )
    path = registry.path(run_key("run"), "artifacts")
    assert path.stat().st_mode & 0o077 == 0
    assert artifact["headers"][TOKEN_HEADER] not in path.read_text()
    with pytest.raises(FileExistsError):
        registry.register(
            "run", "artifacts", url="http://10.0.0.1:19182/other", lifetime_sec=60
        )
    assert (
        Destination(registry).request(request(artifact, "/bundle")).target
        == b"/abc.tar.zst"
    )
    with pytest.raises(AdmissionError):
        Destination(registry).request(request(artifact, "/other"))
    expired = json.loads(path.read_text())
    expired["expires_at"] = 0
    path.write_text(json.dumps(expired))
    with pytest.raises(AdmissionError):
        Destination(registry).request(request(artifact, "/bundle"))
    monkeypatch.setenv("LIFEWORLD_RUNTIME_INGRESS_STATE", str(registry.root))
    revoke_session("run")
    revoke_session("run")
    assert not path.exists()


def test_model_scope_must_match_trial_and_agent_role(tmp_path, monkeypatch):
    from lifeworld.model_service.dump import register_identity

    model_root = tmp_path / "models"
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(model_root))
    registry = Registry(tmp_path / "routes")
    grant = registry.register(
        "run", "models", url="http://10.0.0.1:19968", lifetime_sec=60
    )
    for trial, role in [("other", "agent"), ("run", "judge"), ("run", "agent")]:
        token = register_identity(
            model_root, trial=trial, principal=role, model="test-model"
        )
        message = request(
            grant, "/v1/messages", method="POST", headers=[("x-api-key", token)]
        )
        if (trial, role) == ("run", "agent"):
            assert Destination(registry).request(message).target == b"/v1/messages"
        else:
            with pytest.raises(AdmissionError):
                Destination(registry).request(message)


def test_real_stream_is_unbuffered_and_revoke_closes_it(tmp_path):
    async def run():
        received = []
        closed = asyncio.Event()

        async def backend(reader, writer):
            received.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nfirst\r\n"
            )
            await writer.drain()
            await reader.read()
            closed.set()
            writer.close()

        upstream = await asyncio.start_server(backend, "127.0.0.1", 0)
        registry = Registry(tmp_path / "routes")
        grant = registry.register(
            "stream",
            "products",
            url=f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}",
            lifetime_sec=60,
            hosts=["mail.app"],
        )
        runtime = RuntimeServer(registry)
        server = await asyncio.start_server(runtime.handle, "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", server.sockets[0].getsockname()[1]
            )
            client = h11.Connection(h11.CLIENT)
            writer.write(
                client.send(
                    request(
                        grant,
                        "/stream",
                        headers=[("X-LifeWorld-Product-Host", "mail.app")],
                    )
                )
            )
            writer.write(client.send(h11.EndOfMessage()))
            await writer.drain()
            response = await asyncio.wait_for(reader.readuntil(b"first\r\n"), 3)
            assert b"200" in response and len(received) == 1
            registry.revoke("stream")
            assert await asyncio.wait_for(reader.read(), 3) == b""
            await asyncio.wait_for(closed.wait(), 3)
            assert len(received) == 1  # No replay after stream cancellation.
            writer.close()
            # Revoked grants are rejected before the upstream receives data.
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", server.sockets[0].getsockname()[1]
            )
            client = h11.Connection(h11.CLIENT)
            writer.write(
                client.send(
                    request(
                        grant,
                        "/stream",
                        headers=[("X-LifeWorld-Product-Host", "mail.app")],
                    )
                )
            )
            writer.write(client.send(h11.EndOfMessage()))
            await writer.drain()
            rejected = await asyncio.wait_for(reader.read(), 3)
            assert b"401" in rejected
            assert b"lifeworld" not in rejected and b"stream" not in rejected
            assert len(received) == 1
            writer.close()
        finally:
            server.close()
            upstream.close()
            await server.wait_closed()
            await upstream.wait_closed()
            await runtime.close()

    asyncio.run(run())


def test_grants_cover_execution_and_bounded_human_inspection_then_revoke(tmp_path):
    registry = Registry(tmp_path / 'routes')
    registry.register('human-review', 'time', url='http://10.0.0.1:30001', lifetime_sec=108000)
    assert registry.load(run_key('human-review'),'time')['session_id']=='human-review'
    with pytest.raises(ValueError):
        registry.register('too-long','time',url='http://10.0.0.1:30001',lifetime_sec=604801)
    registry.revoke('human-review')
    with pytest.raises(FileNotFoundError):registry.load(run_key('human-review'),'time')


def test_workspace_renewal_keeps_stream_authority_but_revocation_is_final(tmp_path):
    from lifeworld.service_ingress.registry import TOKEN_HEADER, run_key
    from lifeworld.service_ingress.server import Destination
    registry=Registry(tmp_path/'routes')
    grant=registry.register('workspace-retained','models',url='http://10.0.0.1:19968',lifetime_sec=3600)
    route=(run_key('workspace-retained'),'models')
    destination=Destination(registry);destination.route=route;destination.grant=registry.load(*route)
    with pytest.raises(ValueError):registry.renew('workspace-retained','models',token='incorrect-owner',lifetime_sec=7200)
    old=destination.grant['expires_at']
    renewed=registry.renew('workspace-retained','models',token=grant['headers'][TOKEN_HEADER],lifetime_sec=7200)
    assert renewed>old and destination.active()
    registry.revoke('workspace-retained')
    assert not destination.active()
    with pytest.raises(FileNotFoundError):registry.renew('workspace-retained','models',token=grant['headers'][TOKEN_HEADER],lifetime_sec=7200)


def test_workspace_model_scope_admits_only_its_current_run_and_revokes_stream(tmp_path, monkeypatch):
    from uuid import uuid4

    from lifeworld.model_service.dump import register_identity
    state=tmp_path/'models';state.mkdir(mode=0o700)
    monkeypatch.setenv('LIFEWORLD_MODEL_GATEWAY_STATE',str(state))
    registry=Registry(tmp_path/'routes')
    grant=registry.register('workspace-test','models',url='http://10.0.0.1:19968',lifetime_sec=3600)
    first,second='run-'+uuid4().hex,'run-'+uuid4().hex
    token=register_identity(state,trial=first,principal='agent',model='model')
    other=register_identity(state,trial=second,principal='agent',model='model')
    def call(value):return request(grant,'/v1/responses',method='POST',headers=[('Authorization','Bearer '+value)])
    with pytest.raises(AdmissionError):Destination(registry).request(call(token))
    registry.bind_execution('workspace-test',first,token=token,lifetime_sec=60)
    destination=Destination(registry);destination.request(call(token));assert destination.active()
    with pytest.raises(AdmissionError):Destination(registry).request(call(other))
    with pytest.raises(FileExistsError):registry.bind_execution('workspace-test',second,token=other,lifetime_sec=60)
    with pytest.raises(ValueError):registry.release_execution('workspace-test',second)
    execution_path=registry.root/(run_key('workspace-test')+'.execution.json')
    before=json.loads(execution_path.read_text())['expires_at']
    renewed=registry.renew_execution('workspace-test',first,lifetime_sec=120)
    assert renewed>before
    with pytest.raises(ValueError):registry.renew_execution('workspace-test',second,lifetime_sec=120)
    registry.release_execution('workspace-test',first);assert not destination.active()
    assert registry.renew_execution('workspace-test',first,lifetime_sec=120) is None
    registry.bind_execution('workspace-test',second,token=other,lifetime_sec=60)
    with pytest.raises(AdmissionError):Destination(registry).request(call(token))
    Destination(registry).request(call(other))


def test_retention_cannot_shorten_or_rewrite_a_longer_grant(tmp_path):
    from lifeworld.service_ingress.registry import TOKEN_HEADER, run_key
    registry = Registry(tmp_path / 'routes')
    grant = registry.register('retained', 'time', url='http://127.0.0.1:1', lifetime_sec=7200)
    path = registry.path(run_key('retained'), 'time')
    original = path.read_bytes()
    expiry = registry.renew('retained', 'time', token=grant['headers'][TOKEN_HEADER], lifetime_sec=3600)
    assert path.read_bytes() == original
    assert expiry == json.loads(original)['expires_at']


def test_grant_reader_waits_for_the_renewal_publication(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import lifeworld.service_ingress.registry as module
    from lifeworld.service_ingress.registry import TOKEN_HEADER, run_key
    registry = Registry(tmp_path / 'routes')
    grant = registry.register('retained', 'time', url='http://127.0.0.1:1', lifetime_sec=3600)
    publishing, release, reading = threading.Event(), threading.Event(), threading.Event()
    original_replace = module.os.replace

    def replace(source, target):
        publishing.set()
        assert release.wait(5)
        return original_replace(source, target)

    def read():
        reading.set()
        return registry.load(run_key('retained'), 'time')

    monkeypatch.setattr(module.os, 'replace', replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(registry.renew, 'retained', 'time', token=grant['headers'][TOKEN_HEADER], lifetime_sec=7200)
        try:
            assert publishing.wait(5)
            reader = pool.submit(read)
            assert reading.wait(5)
            assert not reader.done()
        finally:
            release.set()
        expiry = writer.result(timeout=5)
        assert reader.result(timeout=5)['expires_at'] == expiry


@pytest.mark.parametrize("through_guest_gateway", [False, True])
@pytest.mark.parametrize("engine_prefix", ["", "/engine/test/lw-trial-app/8080"])
def test_idle_product_change_streams_do_not_hold_run_admission(tmp_path, through_guest_gateway, engine_prefix):
    """R139: open product pages keep /app-api/<app>/changes event streams.

    Each held its per-run product slot for its whole life, so a desktop with
    as many open product pages as the per-run limit made every further
    product request wait 60 s and fail with run_capacity_timeout. An idle
    change stream must park outside admission; its frames still pass it.
    """
    from lifeworld.service_ingress.admission import Admission, Limits
    from lifeworld.time_runtime.http_gateway import forward_http
    from lifeworld.time_runtime.upstream import FixedUpstream

    async def run():
        async def backend(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            assert head.startswith(b"GET " + engine_prefix.encode() + b"/app-api/mail/")
            if b"/changes" in head:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n6\r\nready\n\r\n"
                )
                await writer.drain()
                await reader.read()  # open until the browser closes
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
            writer.close()

        upstream = await asyncio.start_server(backend, "127.0.0.1", 0)
        registry = Registry(tmp_path / "routes")
        grant = registry.register(
            "pages",
            "products",
            url=f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}{engine_prefix}",
            lifetime_sec=60,
            hosts=["mail.app"],
        )
        limits = {
            "time": Limits(8, 1, 64, 4),
            "models": Limits(8, 4, 64, 12),
            "products": Limits(2, 2, 64, 48),  # global and per-run active budget
            "artifacts": Limits(8, 1, 64, 2),
        }
        runtime = RuntimeServer(registry, admission=Admission(limits=limits, wait_seconds=1))
        server = await asyncio.start_server(runtime.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        world_owners = set()
        guest_tasks = set()
        guest_server = None

        @asynccontextmanager
        async def world_operation():
            owner = object()
            world_owners.add(owner)
            try:
                yield
            finally:
                world_owners.remove(owner)

        destination = FixedUpstream(
            f"http://127.0.0.1:{port}" + grant["url_path"],
            host_mode="upstream", headers=grant["headers"], forward_product_host=True,
        )

        async def guest_gateway(reader, writer):
            task = asyncio.current_task()
            guest_tasks.add(task)

            class OwnedWriter:
                def write(self, value):
                    assert world_owners, "guest-visible frames require World admission"
                    writer.write(value)

                async def drain(self):
                    await writer.drain()

            try:
                await forward_http(
                    reader, OwnedWriter(), destination,
                    product_time=lambda: 1790000000000000000,
                    admission=world_operation,
                )
            finally:
                writer.close()
                guest_tasks.discard(task)

        if through_guest_gateway:
            guest_server = await asyncio.start_server(guest_gateway, "127.0.0.1", 0)
            port = guest_server.sockets[0].getsockname()[1]

        async def send(path):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            client = h11.Connection(h11.CLIENT)
            outgoing = (
                h11.Request(method="GET", target=path, headers=[("Host", "mail.app")])
                if through_guest_gateway
                else request(grant, path, headers=[("X-LifeWorld-Product-Host", "mail.app")])
            )
            writer.write(client.send(outgoing))
            writer.write(client.send(h11.EndOfMessage()))
            await writer.drain()
            return reader, writer

        streams = []
        try:
            # More open pages than the per-run limit, each with its event stream.
            for _ in range(3):
                reader, writer = await send("/app-api/mail/changes?views=%5B%5D")
                assert b"ready" in await asyncio.wait_for(reader.readuntil(b"ready\n"), 3)
                streams.append(writer)
                assert not world_owners, "idle page streams must permit native time to jump"
            reader, writer = await send("/app-api/mail/query")
            reply = await asyncio.wait_for(reader.read(), 5)
            assert b"200 OK" in reply and reply.endswith(b"ok"), reply
            writer.close()
        finally:
            for writer in streams:
                writer.close()
            if guest_server is not None:
                guest_server.close()
            for task in tuple(guest_tasks):
                task.cancel()
            if guest_tasks:
                await asyncio.wait(tuple(guest_tasks))
            await runtime.close()
            server.close()
            upstream.close()
            if guest_server is not None:
                await guest_server.wait_closed()
            await server.wait_closed()
            await upstream.wait_closed()

    asyncio.run(run())
