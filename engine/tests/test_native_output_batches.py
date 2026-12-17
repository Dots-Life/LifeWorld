"""Real HTTP ownership, response-loss and native stdout backlog regressions."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
import pytest

from harbor.environments.lifeworld.native_client import (
    NativeGuestClient,
    NativeGuestError,
)
from harbor_cua.stdio_transport import RemoteStdioTransport
from lifeworld.time_runtime.daemon import NativeGuestDaemon, NativeGuestService
from lifeworld.time_runtime.process import Chunk, ExitReceipt
from tests.test_native_guest_daemon import EPOCH, FixtureGuest


class ReceiptProxy:
    """Inject loss only after the real daemon has performed the operation."""

    def __init__(self, address, *, delay=0):
        self.address, self.delay = address, delay
        self.requests = []
        self.drop = set()
        self.block = None
        self.blocked, self.resume = asyncio.Event(), asyncio.Event()
        self.handlers = set()

    async def handle(self, reader, writer):
        self.handlers.add(asyncio.current_task())
        upstream = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            path = head.split(b" ")[1].decode()
            headers = dict(
                line.lower().split(b":", 1) for line in head.split(b"\r\n")[1:-2]
            )
            body = await reader.readexactly(int(headers.get(b"content-length", b"0")))
            self.requests.append((path, json.loads(body) if body else None))
            await asyncio.sleep(self.delay)
            response_reader, upstream = await asyncio.open_connection(*self.address)
            # This fault-injection proxy owns one response per connection.
            # Request explicit close instead of relying on daemon defaults.
            upstream_head = (
                b"\r\n".join(
                    row
                    for row in head[:-4].split(b"\r\n")
                    if not row.lower().startswith(b"connection:")
                )
                + b"\r\nConnection: close\r\n\r\n"
            )
            upstream.write(upstream_head + body)
            await upstream.drain()
            response = await response_reader.read()
            if path == self.block:
                self.blocked.set()
                await self.resume.wait()
            if path in self.drop:
                self.drop.remove(path)
                return
            writer.write(response)
            await writer.drain()
        finally:
            if upstream is not None:
                upstream.close()
                await upstream.wait_closed()
            writer.close()
            await writer.wait_closed()
            self.handlers.discard(asyncio.current_task())


@asynccontextmanager
async def runtime(tmp_path, *, delay=0):
    guest = FixtureGuest()

    async def factory():
        return guest

    service = NativeGuestService(
        factory, run_id="batch-fixture", evidence_root=tmp_path / "evidence"
    )
    daemon = NativeGuestDaemon(service, token="a" * 32, cua_token="b" * 32)
    address = await daemon.listen(private_port=0, cua_port=0)
    proxy = ReceiptProxy(address["private"], delay=delay)
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    client = NativeGuestClient(
        f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
        token="a" * 32,
        run_id="batch-fixture",
    )
    await client.start()
    process = await client.open_native_process(
        ["batch-fixture"], {}, "/home/user", episode_primary=True
    )
    channel = guest.processes[-1]
    original_ack = channel.acknowledge

    async def acknowledge(receipt):
        assert any(
            owner.startswith("output-batch:") or owner.startswith("remote:")
            for owner in guest.clock.active
        )
        assert not any(operation == "begin_io" for operation, _ in guest.clock.events)
        await original_ack(receipt)

    channel.acknowledge = acknowledge
    proxy.requests.clear()
    try:
        yield SimpleNamespace(
            guest=guest,
            service=service,
            client=client,
            process=process,
            channel=channel,
            proxy=proxy,
        )
    finally:
        proxy.resume.set()
        await client.aclose()
        server.close()
        await server.wait_closed()
        if proxy.handlers:
            await asyncio.wait(tuple(proxy.handlers), timeout=5)
        await daemon.close()


def enqueue(channel, data, index):
    channel.outputs.put_nowait(Chunk(data, index, EPOCH + index))


async def stdio(run, tmp_path):
    async def open_process(**_):
        return run.process

    env = SimpleNamespace(
        default_user="user",
        evaluator_runtime_user=lambda: "control",
        trial_paths=SimpleNamespace(agent_dir=tmp_path),
        open_native_process=open_process,
    )
    transport = RemoteStdioTransport(env, argv=["fixture"], env={}, cwd="/home/user")
    await transport.prepare()
    await transport.connect()
    return transport


@pytest.mark.asyncio
async def test_claim_and_release_response_loss_preserve_bytes_receipts_and_tombstone(
    tmp_path,
):
    async with runtime(tmp_path) as run:
        raw = [f'{{"index":{index}}}\n'.encode() for index in range(1, 140)]
        for index, data in enumerate(raw, 1):
            enqueue(run.channel, data, index)
        claim_path = run.process._path("claim-output")
        release_path = run.process._path("release-output")
        run.proxy.drop.update((claim_path, release_path))
        first = await run.process.receive_batch()
        assert len(first.outputs) == 128
        assert [row.data for row in first.outputs] == raw[:128]
        assert [row.world_time_ns for row in first.outputs] == list(
            range(EPOCH + 1, EPOCH + 129)
        )
        assert run.channel.returned == list(range(1, 129))
        claims = [body for path, body in run.proxy.requests if path == claim_path]
        assert len(claims) == 2 and claims[0] == claims[1]
        await run.process.release_batch(first.lease_id)
        releases = [body for path, body in run.proxy.requests if path == release_path]
        assert len(releases) == 2 and releases[0] == releases[1]
        assert not run.guest.clock.active
        replay = await run.client.http.post(claim_path, json=claims[0])
        assert replay.json() == {"released": True, "lease_id": first.lease_id}
        assert run.channel.returned == list(range(1, 129))
        second = await run.process.receive_batch()
        assert [row.data for row in second.outputs] == raw[128:]
        await run.process.release_batch(second.lease_id)
        assert run.channel.returned == list(range(1, 140))
        with pytest.raises(NativeGuestError, match="consumer mode"):
            await run.process.receive()
        with pytest.raises(NativeGuestError, match="consumer mode"):
            await run.client._request(
                run.process._path("ack"), {"sequence": 139, "receipt": 139}
            )


@pytest.mark.asyncio
async def test_batch_byte_limit_keeps_next_device_frame_owned(tmp_path):
    async with runtime(tmp_path) as run:
        data = b"x" * 16384
        for index in range(1, 70):
            enqueue(run.channel, data, index)
        batch = await run.process.receive_batch()
        assert len(batch.outputs) == 64
        assert sum(len(frame.data) for frame in batch.outputs) == 1024 * 1024
        assert run.channel.returned == list(range(1, 65))
        await run.process.release_batch(batch.lease_id)
        batch = await run.process.receive_batch()
        assert len(batch.outputs) == 5
        await run.process.release_batch(batch.lease_id)


@pytest.mark.asyncio
async def test_waiting_for_next_output_does_not_hold_previous_consumers_time(tmp_path):
    """A quiet stream must not retain RUN until its next heartbeat or poll timeout."""
    async with runtime(tmp_path) as run:
        enqueue(
            run.channel,
            b'{"method":"event","params":{"type":"server.heartbeat"}}\n',
            1,
        )
        first = await run.process.receive_batch()
        waiting = asyncio.Event()
        receive = run.channel.receive

        async def next_output():
            waiting.set()
            return await receive()

        run.channel.receive = next_output
        next_batch = asyncio.create_task(run.process.receive_batch())
        returning = None
        try:
            await asyncio.wait_for(waiting.wait(), 1)
            assert not next_batch.done() and run.guest.clock.active
            returning = asyncio.create_task(run.process.release_batch(first.lease_id))
            await asyncio.wait_for(asyncio.shield(returning), 1)
            assert not run.guest.clock.active
            assert not next_batch.done(), (
                "returning a consumed batch must not invent output"
            )
            assert run.channel.returned == [1]
        finally:
            # A real next frame retires the outstanding poll in both versions,
            # even when the regression assertion fails before the fix.
            run.channel.outputs.put_nowait(ExitReceipt(EPOCH + 30, 30, 0))
            batch = await asyncio.wait_for(next_batch, 2)
            assert batch.lease_id is None
            if returning is not None:
                await asyncio.wait_for(returning, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [True, False])
async def test_cancelled_claim_retains_undelivered_lease_until_resume_or_real_close(
    tmp_path, resume
):
    async with runtime(tmp_path) as run:
        enqueue(run.channel, b'{"type":"system"}\n', 1)
        run.proxy.block = run.process._path("claim-output")
        claiming = asyncio.create_task(run.process.receive_batch())
        await run.proxy.blocked.wait()
        claiming.cancel()
        await asyncio.sleep(0)
        assert not claiming.done() and run.guest.clock.active
        assert run.channel.returned == [1]
        run.proxy.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await claiming
        assert run.guest.clock.active
        if resume:
            batch = await run.process.receive_batch()
            assert batch.outputs[0].receipt == 1
            await run.process.release_batch(batch.lease_id)
        else:
            await run.process.close(force=True)
            assert run.channel.closed
        assert not run.guest.clock.active
        assert (
            len(
                [
                    path
                    for path, _ in run.proxy.requests
                    if path.endswith("claim-output")
                ]
            )
            == 1
        )


@pytest.mark.asyncio
async def test_cancelled_parser_retains_unconsumed_batch_until_process_termination(
    tmp_path,
):
    async with runtime(tmp_path) as run:
        enqueue(run.channel, b'{"type":"system","n":1}\n', 1)
        enqueue(run.channel, b'{"type":"system","n":2}\n', 2)
        transport = await stdio(run, tmp_path)
        source = transport.read_messages()
        assert (await anext(source))["n"] == 1
        await source.aclose()
        assert run.guest.clock.active
        with pytest.raises(RuntimeError, match="cannot restart"):
            await anext(transport.read_messages())
        await transport.close(force=True)
        assert run.channel.closed and not run.guest.clock.active


@pytest.mark.asyncio
async def test_fragmented_unicode_crosses_batches_without_changing_final_newline_cut(
    tmp_path,
):
    async with runtime(tmp_path) as run:
        text = json.dumps({"text": "王宁🙂" * 150}, ensure_ascii=False).encode() + b"\n"
        fragments = [text[index : index + 3] for index in range(0, len(text), 3)]
        for index, data in enumerate(fragments, 1):
            enqueue(run.channel, data, index)
        run.channel.outputs.put_nowait(
            Chunk(b"", len(fragments) + 1, EPOCH + len(fragments) + 1, eof=True)
        )
        run.channel.exit.set_result(ExitReceipt(EPOCH + 10000, 10000, 0, EPOCH + 10001))
        transport = await stdio(run, tmp_path)
        messages = [message async for message in transport.read_messages()]
        assert messages == [{"text": "王宁🙂" * 150}]
        assert messages[0].world_time_ns == EPOCH + len(fragments)
        assert run.channel.returned == list(range(1, len(fragments) + 2))
        await transport.close()
        assert not run.guest.clock.active


@pytest.mark.asyncio
async def test_real_258_chunk_backlog_reaches_permission_without_per_chunk_http(
    tmp_path,
):
    shape = json.loads(
        (
            Path(__file__).parents[1]
            / "doc/v2.9/evidence/runtime-root-fixes-20261016/controller/claude-backlog-replay-shape.json"
        ).read_text()
    )
    async with runtime(tmp_path, delay=0.003) as run:
        expected = []
        for index, frame in enumerate(shape["chunks"], 1):
            rows = [
                {"type": "system", "subtype": "thinking_tokens", "tokens": 1}
            ] * frame["thinking_notifications"]
            rows += [{"type": "system", "subtype": "fixture_progress"}] * frame[
                "other_notifications"
            ]
            if frame["permission_request"]:
                rows.append(shape["synthetic_control_request"])
            expected.extend((row, EPOCH + index) for row in rows)
            enqueue(
                run.channel,
                b"".join(json.dumps(row).encode() + b"\n" for row in rows),
                index,
            )
        transport = await stdio(run, tmp_path)
        source = transport.read_messages()
        observed = []
        began = time.monotonic()
        while True:
            message = await anext(source)
            observed.append((dict(message), message.world_time_ns))
            if message["type"] == "control_request":
                assert run.guest.clock.active
                await transport.write(
                    json.dumps(
                        {
                            "type": "control_response",
                            "response": {
                                "request_id": message["request_id"],
                                "subtype": "success",
                            },
                        }
                    )
                    + "\n"
                )
                break
        elapsed = time.monotonic() - began
        assert observed == expected
        assert len(shape["chunks"]) == 258
        assert run.channel.returned == list(range(1, 259))
        assert (
            len(
                [
                    path
                    for path, _ in run.proxy.requests
                    if path.endswith("claim-output")
                ]
            )
            == 3
        )
        assert len(run.proxy.requests) <= 7
        assert not any(
            path.startswith("/clock/") or path.endswith("/ack")
            for path, _ in run.proxy.requests
        )
        assert elapsed < 2, f"bounded local latency replay stalled for {elapsed}s"
        assert not transport._control_holds
        benchmark = {
            "scope": "synthetic shape of the observed 258-chunk backlog over real localhost HTTP",
            "chunks": 258,
            "messages": len(observed),
            "batch_http_calls_before_permission_reply": len(run.proxy.requests),
            "batch_elapsed_seconds": elapsed,
            "injected_per_http_seconds": 0.003,
            "exact_original_chunk_boundaries": True,
            "message_source_timestamps_preserved": True,
        }
        await source.aclose()
        await transport.close(force=True)
        assert not run.guest.clock.active
    # The prior four-roundtrip-per-chunk contract remains available for exec
    # consumers; use it as a real HTTP control, with exactly the same frames.
    async with runtime(tmp_path / "per-frame", delay=0.003) as run:
        for index, frame in enumerate(shape["chunks"], 1):
            rows = [
                {"type": "system", "subtype": "thinking_tokens", "tokens": 1}
            ] * frame["thinking_notifications"]
            rows += [{"type": "system", "subtype": "fixture_progress"}] * frame[
                "other_notifications"
            ]
            if frame["permission_request"]:
                rows.append(shape["synthetic_control_request"])
            enqueue(
                run.channel,
                b"".join(json.dumps(row).encode() + b"\n" for row in rows),
                index,
            )
        began = time.monotonic()
        for index in range(258):
            chunk = await run.process.receive()
            async with run.process.clock.operation("baseline-" + str(index)):
                await run.process.acknowledge(chunk.receipt)
                for line in chunk.data.splitlines():
                    message = json.loads(line)
                    if message["type"] == "control_request":
                        await run.process.send(
                            json.dumps(
                                {
                                    "type": "control_response",
                                    "response": {
                                        "request_id": message["request_id"],
                                        "subtype": "success",
                                    },
                                }
                            ).encode()
                            + b"\n"
                        )
        benchmark.update(
            per_frame_elapsed_seconds=time.monotonic() - began,
            per_frame_http_calls=len(run.proxy.requests),
        )
        assert benchmark["per_frame_http_calls"] == 4 * 258 + 1
        assert (
            benchmark["batch_elapsed_seconds"]
            < benchmark["per_frame_elapsed_seconds"] / 5
        )
        await run.process.close(force=True)
    if os.environ.get("LIFEWORLD_BATCH_EVIDENCE_DIR"):
        out = Path(os.environ["LIFEWORLD_BATCH_EVIDENCE_DIR"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "native-output-batch-http-benchmark.json").write_text(
            json.dumps(benchmark, indent=2) + "\n"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("unfinished", [False, True])
async def test_workspace_handoff_retires_reaped_epoch_batches_or_stays_recovering(
    tmp_path, unfinished
):
    from unittest.mock import AsyncMock
    from lifeworld.time_runtime.workspace import NativeWorkspace

    async with runtime(tmp_path) as run:
        enqueue(run.channel, b'{"type":"system"}\n', 1)
        batch = await run.process.receive_batch()
        remote = run.service.processes[run.process.process_id]
        old_response = remote.batches[batch.lease_id]["response"]
        if unfinished:
            remote.batches[batch.lease_id]["state"] = "building"
        workspace = NativeWorkspace(run.service)
        run.service.workspace = workspace
        workspace.prepared = True
        workspace.active_run = "run-" + "a" * 32
        workspace.pace = object()  # execution_ended already owns idle pacing.
        workspace.fence = 2
        workspace.lease_deadline = time.monotonic() + 30

        async def next_epoch():
            assert not remote.batches
            assert not any(
                owner.startswith("output-batch:") for owner in run.guest.clock.active
            )
            run.guest.processes.terminal = False

        advance = AsyncMock(side_effect=next_epoch)

        class FinishedProcesses(list):
            pass

        finished = FinishedProcesses(run.guest.processes)
        finished.terminal = True
        finished.next_workspace_episode = advance
        run.guest.processes = finished
        with pytest.raises(PermissionError):
            workspace.authorize("1")
        workspace.authorize("2")
        if unfinished:
            with pytest.raises(ValueError, match="complete consumer lease"):
                await workspace.finish(workspace.active_run)
            assert workspace.status()["state"] == "recovering" and workspace.epoch == 0
            assert run.guest.clock.active and not advance.called
        else:
            status = await workspace.finish(workspace.active_run)
            assert status["state"] == "ready" and status["epoch"] == 1
            assert old_response == {"released": True, "lease_id": batch.lease_id}
            assert not run.guest.clock.active
            with pytest.raises(ValueError, match="retired workspace"):
                run.service.process(run.process.process_id)
        with pytest.raises(RuntimeError, match="retiring"):
            await remote.claim_output(1, "new-owner", 0.01)
