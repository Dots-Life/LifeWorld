import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
import ssl
import subprocess

import pytest

from lifeworld.time_runtime.gateway import GatewayRelays
from lifeworld.time_runtime.product_tls import prepare


def test_certificates_cover_world_date_and_only_declared_sites(tmp_path):
    epoch = int(datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp())
    directory = tmp_path / "tls"
    _, certificate = prepare(directory, ["france-visacenter.app", "chengtu-visa.app"], epoch * 10**9)
    assert "PRIVATE KEY" not in certificate
    assert not (directory / "root.key").exists()
    assert (directory / "site-0.key").stat().st_mode & 0o077 == 0
    for when in (epoch, int(datetime.now(timezone.utc).timestamp())):
        subprocess.run(["openssl", "verify", "-CAfile", str(directory / "root.pem"),
                        "-attime", str(when), str(directory / "site-0.pem")], check=True, capture_output=True)
    cert = ssl._ssl._test_decode_cert(str(directory / "site-0.pem"))
    assert cert["subjectAltName"] == (("DNS", "france-visacenter.app"),)
    other = ssl._ssl._test_decode_cert(str(directory / "site-1.pem"))
    assert other["subjectAltName"] == (("DNS", "chengtu-visa.app"),)
    assert cert["serialNumber"] != other["serialNumber"]


def test_tls_forwards_real_http_and_rejects_unknown_identity(tmp_path):
    async def run():
        async def product(reader, writer):
            header = await reader.readuntil(b"\r\n\r\n")
            assert b"host: france-visacenter.app" in header.lower()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
            await writer.drain()
            writer.close()

        upstream = await asyncio.start_server(product, "127.0.0.1", 0)
        target = {"port": 443, "surface": "product", "upstream": {"url": "http://127.0.0.1:" + str(upstream.sockets[0].getsockname()[1]), "host_mode": "preserve", "headers": {}, "forward_product_host": False}, "tls_domains": ["france-visacenter.app"]}
        relay = GatewayRelays(
            "127.0.0.1", [target], product_time=lambda: 1790000000000000000,
            product_operation=nullcontext,
        )
        await relay.prepare_tls(tmp_path / "tls", 1790000000000000000)
        # An ephemeral test port avoids owning any machine-wide product port.
        server = await asyncio.start_server(lambda r, w: relay.forward(r, w, target), "127.0.0.1", 0, ssl=relay.tls_context)
        context = ssl.create_default_context(cadata=relay.product_ca)
        port = server.sockets[0].getsockname()[1]
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=context, server_hostname="france-visacenter.app")
            writer.write(b"GET / HTTP/1.1\r\nHost: france-visacenter.app\r\n\r\n")
            await writer.drain()
            assert (await asyncio.wait_for(reader.read(), 3)).endswith(b"OK")
            writer.close()
            await writer.wait_closed()
            with pytest.raises((ssl.SSLError, ConnectionError)):
                await asyncio.open_connection("127.0.0.1", port, ssl=context, server_hostname="unlisted.app")
        finally:
            server.close()
            upstream.close()
            await server.wait_closed()
            await upstream.wait_closed()
            await relay.close()
    asyncio.run(run())


@pytest.mark.parametrize("domains", [["bad\nname.app"], ["*.app"], ["a.app", "a.app"], []])
def test_gateway_rejects_unbounded_certificate_identities(domains):
    with pytest.raises(ValueError):
        GatewayRelays("127.0.0.1", [{"port": 443, "surface": "product", "upstream": {"url": "http://127.0.0.1:80", "host_mode": "preserve", "headers": {}, "forward_product_host": False}, "tls_domains": domains}])
