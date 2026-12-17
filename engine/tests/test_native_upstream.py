import asyncio
import ssl
import time

import h11
import pytest

from lifeworld.time_runtime.upstream import FixedUpstream, origin_target
from lifeworld.time_runtime.product_tls import prepare
from lifeworld.time_runtime.http_gateway import forward_http


def upstream(url, **options):
    return FixedUpstream(
        url,
        **{
            "host_mode": "upstream",
            "headers": {},
            "forward_product_host": True,
            **options,
        },
    )


def test_transport_host_path_credentials_and_product_host_have_separate_owners():
    target = upstream(
        "https://runtime.corp.test/run/r1/products",
        headers={"X-LifeWorld-Route-Token": "trusted"},
    )
    request = h11.Request(
        method="POST",
        target=b"/gui/chat?message=a%2Fb&n=1&n=2",
        headers=[
            ("Host", "messages.app"),
            ("Authorization", "Bearer user-role"),
            ("X-LifeWorld-Route-Token", "forged"),
            ("X-LifeWorld-Product-Host", "admin.app"),
            ("X-Forwarded-Host", "forged"),
            ("Forwarded", "host=forged"),
            ("Content-Length", "0"),
            ("Connection", "x-another"),
            ("X-Another", "hop"),
        ],
    )
    result = target.request(request)
    headers = dict(result.headers)
    assert result.target == b"/run/r1/products/gui/chat?message=a%2Fb&n=1&n=2"
    assert headers[b"host"] == b"runtime.corp.test"
    assert headers[b"x-lifeworld-product-host"] == b"messages.app"
    assert headers[b"x-lifeworld-route-token"] == b"trusted"
    assert headers[b"authorization"] == b"Bearer user-role"
    assert not {b"x-forwarded-host", b"forwarded", b"x-another"} & headers.keys()


@pytest.mark.parametrize(
    "url",
    [
        "http://runtime.corp.test/path",
        "http://8.8.8.8",
        "https://user:secret@runtime.corp.test",
        "https://runtime.corp.test/path?x=1",
        "https://runtime.corp.test/#x",
        "https://runtime.corp.test:0/",
        "https://runtime.corp.test/../admin",
        "https://runtime.corp.test/%2e%2e/admin",
        "https://runtime.corp.test/\npath",
    ],
)
def test_ambiguous_or_insecure_destinations_are_rejected(url):
    with pytest.raises((ValueError, h11.RemoteProtocolError)):
        upstream(url)


@pytest.mark.parametrize(
    "path",
    [
        b"https://other.test/admin",
        b"//other.test/admin",
        b"/../admin",
        b"/%2e%2e/admin",
        b"/%252e%252e/admin",
        b"/x/%2f../admin",
        b"/x\\..\\admin",
        b"/%00admin",
        b"/x#fragment",
        b"/%ff",
    ],
)
def test_guest_target_cannot_escape_a_fixed_path_prefix(path):
    with pytest.raises(h11.RemoteProtocolError):
        origin_target(path)


@pytest.mark.parametrize(
    "headers",
    [{"Host": "other"}, {"X-Test": "line\nbreak"}, {"X-Test": "a", "x-test": "b"}],
)
def test_invalid_controller_headers_fail_closed(headers):
    with pytest.raises(ValueError):
        upstream("https://runtime.corp.test", headers=headers)


def test_direct_product_host_is_retained_without_forwarding_internal_headers():
    target = upstream(
        "http://10.0.0.1:8082", host_mode="preserve", forward_product_host=False
    )
    result = target.request(
        h11.Request(
            method="GET",
            target="/",
            headers=[
                ("Host", "visa.app"),
                ("X-LifeWorld-Route-Token", "guest-value"),
            ],
        )
    )
    assert dict(result.headers)[b"host"] == b"visa.app"
    assert b"x-lifeworld-route-token" not in dict(result.headers)


@pytest.mark.parametrize("trusted", [True, False])
def test_real_tls_sni_verification_and_unbuffered_sse(tmp_path, monkeypatch, trusted):
    async def run():
        context, ca = prepare(tmp_path / "tls", ["runtime.corp.test"], time.time_ns())
        release = asyncio.Event()
        requests = []

        async def service(reader, writer):
            request = await reader.readuntil(b"\r\n\r\n")
            requests.append(request)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n3\r\none\r\n"
            )
            await writer.drain()
            await release.wait()
            writer.write(b"3\r\ntwo\r\n0\r\n\r\n")
            await writer.drain()
            writer.close()

        backend = await asyncio.start_server(service, "127.0.0.1", 0, ssl=context)
        port = backend.sockets[0].getsockname()[1]
        target = upstream(
            f"https://runtime.corp.test:{port}/models", forward_product_host=False
        )
        if trusted:
            target.ssl_context.load_verify_locations(cadata=ca)
        assert target.ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert target.ssl_context.check_hostname
        connect = asyncio.open_connection

        async def resolve(host, port, **kwargs):
            if host == "runtime.corp.test":
                assert kwargs["server_hostname"] == "runtime.corp.test"
                return await connect("127.0.0.1", port, **kwargs)
            return await connect(host, port, **kwargs)

        monkeypatch.setattr(asyncio, "open_connection", resolve)
        errors = []

        async def relay(reader, writer):
            try:
                await forward_http(reader, writer, target)
            except ssl.SSLCertVerificationError as error:
                errors.append(type(error).__name__)
            finally:
                writer.close()

        proxy = await asyncio.start_server(relay, "127.0.0.1", 0)
        try:
            reader, writer = await connect(
                "127.0.0.1", proxy.sockets[0].getsockname()[1]
            )
            writer.write(b"GET /v1/messages HTTP/1.1\r\nHost: models.local\r\n\r\n")
            await writer.drain()
            if trusted:
                assert b"200" in await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"), 2
                )
                assert (
                    await asyncio.wait_for(reader.readexactly(8), 2) == b"3\r\none\r\n"
                )
                assert requests[0].startswith(b"GET /models/v1/messages HTTP/1.1")
                release.set()
                assert (await reader.read()).startswith(b"3\r\ntwo")
            else:
                assert await asyncio.wait_for(reader.read(), 2) == b""
                assert errors == ["SSLCertVerificationError"]
                assert requests == []
            writer.close()
        finally:
            release.set()
            proxy.close()
            backend.close()
            await proxy.wait_closed()
            await backend.wait_closed()

    asyncio.run(run())
