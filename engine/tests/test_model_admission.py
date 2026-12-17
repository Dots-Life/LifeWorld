"""Cross-worker capacity belongs to live connections, never process-local counts."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from lifeworld.model_service.admission import Admission
from lifeworld.model_service.supervisor import (
    check_listener_available,
    ready,
    validate_workers,
)


@asynccontextmanager
async def service(tmp_path, *, limits=None, capacity=512):
    owner = Admission(limits or {"shared": 1}, capacity=capacity)
    path = tmp_path / "admission.sock"
    server = await asyncio.start_unix_server(owner.serve, path=path)
    async with server:
        yield owner, path
    for _ in range(100):
        if not owner.active.total() and not owner.waiting:
            break
        await asyncio.sleep(0.01)
    assert not owner.active.total()
    assert not owner.waiting


async def connect(path, principal="agent", model="shared"):
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(json.dumps({"model": model, "principal": principal}).encode() + b"\n")
    await writer.drain()
    return reader, writer


async def admitted(reader):
    assert json.loads(await asyncio.wait_for(reader.readline(), 2)) == {
        "status": "admitted"
    }


async def eventually(predicate):
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.005)
    assert predicate()


def test_global_capacity_and_priority_across_connections(tmp_path):
    async def scenario():
        async with service(tmp_path, limits={"shared": 2, "other": 1}, capacity=2) as (
            owner,
            path,
        ):
            first, one = await connect(path)
            await admitted(first)
            second, two = await connect(path, model="other")
            await admitted(second)
            regular, three = await connect(path)
            actor, four = await connect(path, principal="actor:reviewer")
            await eventually(lambda: len(owner.waiting) == 2)
            assert owner.active.total() == 2
            one.close()
            await admitted(actor)
            assert len(owner.waiting) == 1
            four.close()
            await admitted(regular)
            three.close()
            two.close()

    asyncio.run(scenario())


def test_cancelled_waiter_does_not_hold_priority_or_capacity(tmp_path):
    async def scenario():
        async with service(tmp_path) as (owner, path):
            first, one = await connect(path)
            await admitted(first)
            _, abandoned = await connect(path, principal="actor:reviewer")
            await eventually(lambda: len(owner.waiting) == 1)
            abandoned.close()
            await eventually(lambda: not owner.waiting)
            one.close()
            next_reader, next_writer = await connect(path)
            await admitted(next_reader)
            next_writer.close()

    asyncio.run(scenario())


def test_worker_death_releases_live_lease(tmp_path):
    async def scenario():
        async with service(tmp_path) as (owner, path):
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import socket,sys,time; s=socket.socket(socket.AF_UNIX); "
                's.connect(sys.argv[1]); s.sendall(b\'{"model":"shared","principal":"agent"}\\n\'); '
                "print(s.recv(1024).decode(),flush=True); time.sleep(30)",
                str(path),
                stdout=asyncio.subprocess.PIPE,
            )
            try:
                assert b"admitted" in await asyncio.wait_for(child.stdout.readline(), 3)
                reader, writer = await connect(path, principal="actor:default")
                await eventually(lambda: len(owner.waiting) == 1)
                child.kill()
                await child.wait()
                await admitted(reader)
                writer.close()
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()

    asyncio.run(scenario())


def test_cancel_and_grant_race_never_leaks_a_slot(tmp_path):
    async def scenario():
        async with service(tmp_path) as (owner, path):
            for _ in range(30):
                first, one = await connect(path)
                await admitted(first)
                _, two = await connect(path)
                one.close()
                two.close()
                await eventually(lambda: not owner.active.total() and not owner.waiting)

    asyncio.run(scenario())


def test_saturated_model_does_not_block_other_model(tmp_path):
    async def scenario():
        async with service(tmp_path, limits={"shared": 1, "other": 1}) as (owner, path):
            first, one = await connect(path)
            await admitted(first)
            _, queued = await connect(path, principal="judge")
            await eventually(lambda: len(owner.waiting) == 1)
            independent, two = await connect(path, model="other")
            await admitted(independent)
            queued.close()
            one.close()
            two.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("section", [None, "litellm_params", "model_info"])
@pytest.mark.parametrize("quota", ["rpm", "tpm"])
def test_workers_never_multiply_native_rate_quotas(section, quota):
    model = {
        "model_name": "limited",
        "litellm_params": {"max_parallel_requests": 2},
        "model_info": {},
    }
    (model if section is None else model[section])[quota] = 600
    validate_workers([model], 1)
    with pytest.raises(ValueError, match="shared RPM/TPM"):
        validate_workers([model], 8)


def test_workers_require_explicit_global_concurrency():
    with pytest.raises(ValueError, match="max_parallel_requests"):
        validate_workers([{"model_name": "missing", "litellm_params": {}}], 8)
    validate_workers(
        [{"model_name": "shared", "litellm_params": {"max_parallel_requests": 2}}], 8
    )


def start_admission(root):
    (root / "models.json").write_text(
        json.dumps(
            [{"model_name": "shared", "litellm_params": {"max_parallel_requests": 2}}]
        )
    )
    return subprocess.Popen(
        [sys.executable, "-m", "lifeworld.model_service.admission"],
        env={
            **os.environ,
            "LIFEWORLD_MODEL_GATEWAY_STATE": str(root),
            "LIFEWORLD_MODEL_OWNER_PID": str(os.getpid()),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def wait_ready(process, root):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pytest.fail(process.stderr.read().decode())
        if ready(root / "admission.sock"):
            return
        time.sleep(0.01)
    pytest.fail("admission did not become ready")


@pytest.mark.parametrize("termination", [signal.SIGTERM, signal.SIGKILL])
def test_admission_recovers_same_state_after_process_death(tmp_path, termination):
    first = start_admission(tmp_path)
    replacement = None
    try:
        wait_ready(first, tmp_path)
        first.send_signal(termination)
        first.wait(timeout=5)
        replacement = start_admission(tmp_path)
        wait_ready(replacement, tmp_path)
        assert first.pid != replacement.pid
    finally:
        for process in (first, replacement):
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)


def test_duplicate_admission_cannot_replace_live_owner(tmp_path):
    first = start_admission(tmp_path)
    duplicate = None
    try:
        wait_ready(first, tmp_path)
        socket_inode = (tmp_path / "admission.sock").stat().st_ino
        duplicate = start_admission(tmp_path)
        assert duplicate.wait(timeout=5) != 0
        assert ready(tmp_path / "admission.sock")
        assert (tmp_path / "admission.sock").stat().st_ino == socket_inode
    finally:
        for process in (first, duplicate):
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)


def test_admission_refuses_non_socket_state(tmp_path):
    path = tmp_path / "admission.sock"
    path.write_text("unrelated file")
    process = start_admission(tmp_path)
    try:
        assert process.wait(timeout=5) != 0
        assert path.read_text() == "unrelated file"
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def test_gateway_restart_does_not_wait_for_retired_tcp_connections():
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        listener.bind(("127.0.0.1", 0))
        address = listener.getsockname()
        listener.listen()
        with socket.create_connection(address, timeout=2) as peer:
            accepted, _ = listener.accept()
            accepted.close()
            listener.close()
            assert peer.recv(1) == b""
            # The old listener and accepted socket are gone; a client still
            # holding its half-closed connection must not block recovery.
            check_listener_available(*address)


@pytest.mark.parametrize("reuse_port", [False, True])
def test_gateway_recovery_never_joins_a_live_listener(reuse_port):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if reuse_port:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with pytest.raises(OSError):
            check_listener_available(*listener.getsockname())
