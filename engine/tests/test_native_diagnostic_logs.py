import asyncio
import base64
from functools import wraps
import hashlib
import json
from unittest.mock import AsyncMock

import pytest

from lifeworld.time_runtime.daemon import NativeGuestDaemon, NativeGuestService
from lifeworld.time_runtime.diagnostic_logs import MAX_LOG_CHUNK, RuntimeLogSource


def request(name="kernel", offset=0, length=MAX_LOG_CHUNK, identity=None, seal=False):
    return dict(name=name, offset=offset, length=length, identity=identity, seal=seal)


def test_ranges_and_final_seal_preserve_binary_log_beyond_old_tail(tmp_path):
    directory = tmp_path / "run"
    (directory / "guest").mkdir(parents=True)
    path = directory / "guest/kernel.log"
    original = b"first boot\r\n" + bytes(range(256)) * 2200
    path.write_bytes(original)
    reader = RuntimeLogSource(directory)
    identity, output = None, bytearray()
    while len(output) < len(original):
        receipt = reader.read(request(offset=len(output), identity=identity))
        block = base64.b64decode(receipt["content_b64"])
        assert hashlib.sha256(block).hexdigest() == receipt["sha256"]
        identity = receipt["identity"]
        output.extend(block)
    late = b"LWTTDIAG host_ns=90000000000000 event=held pid=42\n\xff\x00"
    with path.open("ab") as stream:
        stream.write(late)
    tail = reader.read(request(offset=len(output), identity=identity))
    output.extend(base64.b64decode(tail["content_b64"]))
    seal = reader.read(
        request(offset=len(output), length=0, identity=identity, seal=True)
    )
    assert bytes(output) == original + late
    assert seal["sealed"] is True
    assert seal["complete_sha256"] == hashlib.sha256(output).hexdigest()


def test_late_append_requires_another_drain_before_seal(tmp_path):
    (tmp_path / "guest").mkdir()
    path = tmp_path / "guest/kernel.log"
    path.write_bytes(b"early")
    reader = RuntimeLogSource(tmp_path)
    initial = reader.read(request())
    with path.open("ab") as stream:
        stream.write(b"later")
    result = reader.read(
        request(offset=5, length=0, identity=initial["identity"], seal=True)
    )
    assert result["size"] == 10
    assert result["sealed"] is False
    assert result["complete_sha256"] is None


def test_truncation_replacement_and_symlink_cannot_be_read_as_same_log(tmp_path):
    (tmp_path / "guest").mkdir()
    path = tmp_path / "guest/kernel.log"
    path.write_bytes(b"before")
    reader = RuntimeLogSource(tmp_path)
    initial = reader.read(request())
    path.write_bytes(b"x")
    with pytest.raises(ValueError, match="truncated"):
        reader.read(request(offset=6, identity=initial["identity"]))
    path.rename(tmp_path / "old-log")
    path.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="replaced"):
        reader.read(request(identity=initial["identity"]))
    path.unlink()
    (tmp_path / "connection.json").write_text("private token")
    path.symlink_to(tmp_path / "connection.json")
    with pytest.raises(OSError):
        reader.read(request())


@pytest.mark.parametrize(
    "change",
    [
        {"name": "../connection.json"},
        {"name": "/etc/passwd"},
        {"length": MAX_LOG_CHUNK + 1},
        {"offset": True},
        {"offset": -1},
        {"identity": [0, True]},
        {"seal": 1},
        {"seal": True, "length": 1},
    ],
)
def test_reader_rejects_unbounded_or_noncanonical_request(tmp_path, change):
    with pytest.raises(ValueError):
        RuntimeLogSource(tmp_path).read(request() | change)


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return run


@async_test
async def test_private_diagnostic_route_works_without_start_or_world_admission(
    tmp_path,
):
    directory = tmp_path / "host"
    (directory / "guest").mkdir(parents=True)
    (directory / "guest/kernel.log").write_bytes(b"private diagnostic\xff")
    factory = AsyncMock(side_effect=AssertionError("must not start a guest"))
    service = NativeGuestService(
        factory,
        run_id="fixture",
        evidence_root=tmp_path / "evidence",
        diagnostic_root=directory,
    )
    daemon = NativeGuestDaemon(service, token="p" * 32, cua_token="c" * 32)
    addresses = await daemon.listen(private_port=0, cua_port=0)

    async def read(surface, token, body):
        reader, writer = await asyncio.open_connection(*addresses[surface])
        payload = json.dumps(body).encode()
        writer.write(
            b"POST /diagnostics/read HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer "
            + token.encode()
            + b"\r\nContent-Length: "
            + str(len(payload)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + payload
        )
        await writer.drain()
        header = await reader.readuntil(b"\r\n\r\n")
        data = await reader.read()
        writer.close()
        await writer.wait_closed()
        return int(header.split()[1]), json.loads(data)

    try:
        status, data = await read("private", "p" * 32, request())
        assert status == 200
        assert base64.b64decode(data["content_b64"]) == b"private diagnostic\xff"
        assert service.state == "prepared"
        assert service.operations == service.requests == {}
        assert (await read("private", "c" * 32, request()))[0] == 401
        status, data = await read("cua", "c" * 32, request())
        assert status == 404 and "content_b64" not in data
        await service.close()
        assert (await read("private", "p" * 32, request()))[0] == 200
        factory.assert_not_called()
    finally:
        await daemon.close()
