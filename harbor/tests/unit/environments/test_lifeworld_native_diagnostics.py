import asyncio
import base64
import hashlib
import json
from types import SimpleNamespace
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from harbor.environments.lifeworld import native_diagnostics as module
from harbor.environments.lifeworld.native_diagnostics import (
    CHUNK_BYTES,
    DiagnosticArchiveError,
    LOG_NAMES,
    NativeDiagnosticArchive,
)


ENABLED = b"LWTTDIAG seq=1 host_ns=100 world_ns=0 event=enabled long_run=1\n"


class Source:
    def __init__(self):
        self.data = {name: b"" for name in LOG_NAMES}
        self.data["kernel"] = ENABLED
        self.identities = {name: [1, n] for n, name in enumerate(LOG_NAMES, 1)}
        self.corrupt = None
        self.calls = []
        self.closed = False

    async def status(self):
        return {"capabilities": ["native_diagnostic_logs"]}

    async def read_diagnostic_log(self, name, offset, length, identity, *, seal=False):
        self.calls.append((name, offset, length, seal, self.closed))
        data = self.data.get(name)
        block = data[offset : offset + length] if data is not None else b""
        sealed = data is not None and seal and offset == len(data)
        value = {
            "name": name,
            "present": data is not None,
            "identity": self.identities[name] if data is not None else None,
            "offset": offset,
            "size": len(data) if data is not None else 0,
            "content_b64": base64.b64encode(block).decode(),
            "sha256": hashlib.sha256(block).hexdigest(),
            "sealed": sealed,
            "complete_sha256": hashlib.sha256(data).hexdigest() if sealed else None,
        }
        if self.corrupt:
            self.corrupt(value)
        return value


def archive(tmp_path, source=None):
    source = source or Source()
    return NativeDiagnosticArchive(
        source, tmp_path / "logs", run_id="fixture", logger=Mock()
    ), source


@pytest.mark.asyncio
async def test_late_25_hour_bytes_survive_boot_volume_and_final_source_seals(
    tmp_path, monkeypatch
):
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    current, source = archive(tmp_path)
    source.data["kernel"] += bytes(range(256)) * 3000
    await current.start()
    await current.capture(require_kernel=True)
    for hour in range(1, 26):
        clock.value = hour * 3600
        source.data["kernel"] += (
            f"LWTTDIAG host_ns={hour * 3600 * 10**9} event=held pid={hour}\n".encode()
            + b"\xff\x00\r\n"
        )
        await current.capture()
    source.data["kernel"] += b"final shutdown byte\xfe"
    source.closed = True
    result = await current.finish(source_closed=True)
    assert result["complete"] and result["finalized"]
    assert result["host_elapsed_seconds"] == 90000
    assert result["kernel_diagnostics_enabled"] is True
    for name, data in source.data.items():
        path = current.directory / (name + ".log")
        assert path.read_bytes() == data
        assert result["logs"][name]["sha256"] == hashlib.sha256(data).hexdigest()
        assert result["logs"][name]["bytes"] == len(data)
        assert result["logs"][name]["sealed"]
        assert path.stat().st_mode & 0o077 == 0
    assert current.directory.stat().st_mode & 0o077 == 0
    assert (current.directory / "manifest.json").stat().st_mode & 0o077 == 0
    assert all(length <= CHUNK_BYTES for _, _, length, _, _ in source.calls)
    assert all(closed for _, _, _, sealed, closed in source.calls if sealed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "offset",
        "chunk_digest",
        "identity",
        "disappear",
        "truncate",
        "encoding",
        "oversize",
        "seal_digest",
    ],
)
async def test_invalid_or_lost_source_never_produces_complete_receipt(tmp_path, damage):
    current, source = archive(tmp_path)
    await current.start()
    source.data["kernel"] += b"late retained data"
    if damage == "disappear":
        del source.data["kernel"]
    elif damage == "truncate":
        source.data["kernel"] = b"x"
    elif damage == "identity":
        source.identities["kernel"] = [1, 99]
    else:

        def corrupt(value):
            if value["name"] != "kernel":
                return
            if damage == "offset":
                value["offset"] += 1
            elif damage == "chunk_digest":
                value["sha256"] = "0" * 64
            elif damage == "encoding":
                value["content_b64"] = "not valid base64!"
            elif damage == "oversize":
                block = b"a" * (CHUNK_BYTES + 1)
                value.update(
                    content_b64=base64.b64encode(block).decode(),
                    sha256=hashlib.sha256(block).hexdigest(),
                )
            elif damage == "seal_digest" and value["sealed"]:
                value["complete_sha256"] = "0" * 64

        source.corrupt = corrupt
    if damage != "seal_digest":
        with pytest.raises(DiagnosticArchiveError):
            await current.capture()
    source.closed = True
    result = await current.finish(source_closed=True)
    assert result["complete"] is False and result["finalized"] is True
    assert result["last_error"] is not None
    assert (current.directory / "kernel.log").read_bytes().startswith(ENABLED)
    assert (
        json.loads((current.directory / "manifest.json").read_text())["complete"]
        is False
    )


@pytest.mark.asyncio
async def test_transient_transport_failure_retains_cursor_and_recovers_missing_interval(
    tmp_path,
):
    current, source = archive(tmp_path)
    await current.start()
    original = source.read_diagnostic_log
    source.read_diagnostic_log = AsyncMock(side_effect=TimeoutError())
    source.data["kernel"] += (
        b"still written while controller temporarily disconnected\n"
    )
    with pytest.raises(TimeoutError):
        await current.capture()
    source.read_diagnostic_log = original
    await current.capture()
    source.closed = True
    result = await current.finish(source_closed=True)
    assert result["complete"] is True
    assert result["poll_failures"] == 1 and result["last_error"] is None
    assert (current.directory / "errors.jsonl").is_file()
    assert (current.directory / "kernel.log").read_bytes() == source.data["kernel"]


@pytest.mark.asyncio
async def test_error_and_success_capture_serialize_manifest_writes(tmp_path):
    current, source = archive(tmp_path)
    await current.start()
    original_read, original_save = source.read_diagnostic_log, current._save
    failed_read, release_read = asyncio.Event(), asyncio.Event()
    save_entered, release_save = threading.Event(), threading.Event()
    guard = threading.Lock()
    running, peak, calls = 0, 0, 0

    async def read(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            failed_read.set()
            await release_read.wait()
            raise TimeoutError("one delayed failed read")
        return await original_read(*args, **kwargs)

    def save():
        nonlocal running, peak
        with guard:
            running += 1
            peak = max(peak, running)
        save_entered.set()
        try:
            assert release_save.wait(5), "test did not release manifest writer"
            original_save()
        finally:
            with guard:
                running -= 1

    source.read_diagnostic_log = read
    current._save = save
    failed = asyncio.create_task(current.capture())
    await failed_read.wait()
    successful = asyncio.create_task(current.capture())
    await asyncio.sleep(0)
    release_read.set()
    assert await asyncio.to_thread(save_entered.wait, 5)
    await asyncio.sleep(0.05)
    assert peak == 1
    release_save.set()
    with pytest.raises(TimeoutError):
        await failed
    await successful
    assert peak == 1
    assert current.receipt["poll_failures"] == 1
    assert current.receipt["last_error"] is None
    assert (await current.finish(source_closed=True))["complete"]


@pytest.mark.asyncio
async def test_missing_enabled_marker_fails_before_agent_runs(tmp_path):
    current, source = archive(tmp_path)
    source.data["kernel"] = b"old kernel ignored ttdiag=1\n"
    await current.start()
    with pytest.raises(DiagnosticArchiveError, match="did not enable"):
        await current.capture(require_kernel=True)
    assert (await current.finish(source_closed=True))["complete"] is False


@pytest.mark.asyncio
async def test_source_files_may_appear_after_archive_start_before_kernel_ready(
    tmp_path,
):
    current, source = archive(tmp_path)
    files = source.data
    source.data = {}
    await current.start()
    assert not current.kernel_enabled
    assert not any(c.present for c in current.cursors.values())
    source.data = files
    await current.capture(require_kernel=True)
    assert (await current.finish(source_closed=True))["complete"]


@pytest.mark.asyncio
async def test_guest_close_failure_cannot_claim_a_final_archive(tmp_path):
    current, _source = archive(tmp_path)
    await current.start()
    result = await current.finish(source_closed=False)
    assert not result["complete"] and not result["source_closed"]


@pytest.mark.asyncio
async def test_enabled_marker_split_at_chunk_boundary_is_retained(tmp_path):
    current, source = archive(tmp_path)
    source.data["kernel"] = b"x" * (CHUNK_BYTES - 11) + b"\n" + ENABLED
    await current.start()
    await current.capture(require_kernel=True)
    assert (await current.finish(source_closed=True))["complete"]


@pytest.mark.asyncio
async def test_same_inode_rewrite_is_detected_by_complete_source_digest(tmp_path):
    current, source = archive(tmp_path)
    await current.start()
    source.data["kernel"] = b"X" + source.data["kernel"][1:]
    result = await current.finish(source_closed=True)
    assert not result["complete"]
    assert "digest mismatch" in result["last_error"]["message"]
    assert (current.directory / "kernel.log").read_bytes() == ENABLED


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["symlink", "nonempty"])
async def test_empty_local_stream_cannot_bypass_archive_integrity(tmp_path, kind):
    current, _source = archive(tmp_path)
    await current.start()
    path = current.directory / "process.log"
    path.unlink()
    secret = tmp_path / "private"
    secret.write_bytes(b"must not be overwritten or archived")
    if kind == "symlink":
        path.symlink_to(secret)
    else:
        path.write_bytes(b"unexpected local bytes")
    with pytest.raises((OSError, DiagnosticArchiveError)):
        await current.capture()
    assert not (await current.finish(source_closed=True))["complete"]
    assert secret.read_bytes() == b"must not be overwritten or archived"


@pytest.mark.asyncio
async def test_carrier_closes_guest_then_seals_before_closing_transport_and_host(
    tmp_path,
):
    from harbor.environments.lifeworld.native_carrier import NativeCarrier

    events = []
    env = SimpleNamespace(session_id="fixture", logger=Mock())
    carrier = NativeCarrier(env)

    async def close():
        events.append("guest-close")

    async def seal(*, source_closed):
        assert source_closed
        events.append("seal")

    async def aclose():
        events.append("transport-close")

    async def stop(*_args):
        events.append("host-stop")

    carrier.client = SimpleNamespace(close=close, aclose=aclose)
    carrier._diagnostic_archive = SimpleNamespace(finish=seal)
    carrier.command = stop
    carrier.launched = True
    await carrier.close()
    assert events == ["guest-close", "seal", "transport-close", "host-stop"]


@pytest.mark.asyncio
async def test_archive_write_failure_does_not_abandon_owned_host(tmp_path):
    from harbor.environments.lifeworld.native_carrier import NativeCarrier

    carrier = NativeCarrier(SimpleNamespace(session_id="fixture", logger=Mock()))
    carrier.client = SimpleNamespace(close=AsyncMock(), aclose=AsyncMock())
    carrier._diagnostic_archive = SimpleNamespace(
        finish=AsyncMock(side_effect=OSError("disk full"))
    )
    carrier.command = AsyncMock()
    carrier.launched = True
    await carrier.close()
    carrier.command.assert_awaited_once()
    carrier.client.aclose.assert_awaited_once()
