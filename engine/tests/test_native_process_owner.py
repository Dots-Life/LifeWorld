"""Actual OS descendants must disappear before native RAM can be released."""

import asyncio
import json
import os
from pathlib import Path
import signal
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import NativeGuest
from lifeworld.time_runtime import process_owner


PAYLOAD = """
import mmap, os, pathlib, signal, sys, time
directory = pathlib.Path(sys.argv[1])
data = directory / 'ram-backing'
data.write_bytes(b'x' * 4096)
descriptor = os.open(data, os.O_RDWR)
mapping = mmap.mmap(descriptor, 4096)
os.close(descriptor)
data.unlink()
child = os.fork()
if child == 0:
    os.setsid()
    grandchild = os.fork()
    if grandchild == 0:
        os.setsid()
        (directory / 'grandchild.pid').write_text(str(os.getpid()))
    else:
        (directory / 'child.pid').write_text(str(os.getpid()))
    while True:
        signal.pause()
while not (directory / 'grandchild.pid').exists():
    time.sleep(.005)
(directory / 'leader.pid').write_text(str(os.getpid()))
if sys.argv[2] == 'exit':
    os._exit(7)
while True:
    signal.pause()
"""


async def ready(path, process):
    async with asyncio.timeout(10):
        while not path.exists():
            assert process.returncode is None
            await asyncio.sleep(.01)


def test_owner_enumeration_uses_parent_identity_and_correct_pid_namespace(tmp_path, monkeypatch):
    # Nex lacks /proc/.../children. A procfs mounted in an outer namespace
    # must also never cause kill() to use that namespace's numeric PID.
    (tmp_path / "self").mkdir()
    (tmp_path / "self/status").write_text("Pid:\t100\nPPid:\t99\nNSpid:\t100 7\n")
    for proc_pid, parent, namespace_pids in [(101, 100, "101 8 1"), (102, 99, "102 9")]:
        entry = tmp_path / str(proc_pid)
        entry.mkdir()
        (entry / "status").write_text(
            f"Pid:\t{proc_pid}\nPPid:\t{parent}\nNSpid:\t{namespace_pids}\n"
        )
    monkeypatch.setattr(process_owner.os, "getpid", lambda: 7)
    assert process_owner._children(tmp_path) == [8]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["exit", "stop"])
async def test_owner_reaps_escaped_descendants_and_unlinked_mappings(tmp_path, mode):
    receipt = tmp_path / "owner.json"
    owner = await asyncio.create_subprocess_exec(
        sys.executable, process_owner.__file__,
        "--receipt", str(receipt), "--parent-pid", str(os.getpid()), "--",
        sys.executable, "-c", PAYLOAD, str(tmp_path), mode,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        if mode == "stop":
            await ready(tmp_path / "leader.pid", owner)
            # The detached descendant really holds an unlinked RAM mapping;
            # neither killpg(leader) nor waitpid(leader) covers its lifetime.
            pid = int((tmp_path / "grandchild.pid").read_text())
            assert "ram-backing (deleted)" in Path(f"/proc/{pid}/maps").read_text()
            assert os.getpgid(pid) != owner.pid
            owner.send_signal(signal.SIGTERM)
        _, stderr = await asyncio.wait_for(owner.communicate(), 10)
        evidence = json.loads(receipt.read_text())
        assert evidence["complete"] is True, stderr.decode()
        assert evidence["reaped_descendants"] == 2
        assert evidence["leader_returncode"] == (7 if mode == "exit" else -signal.SIGKILL)
        assert evidence["remaining_children"] == []
        for name in ("leader", "child", "grandchild"):
            pid = int((tmp_path / f"{name}.pid").read_text())
            assert not Path(f"/proc/{pid}").exists()
    finally:
        if owner.returncode is None:
            owner.send_signal(signal.SIGTERM)
            await asyncio.wait_for(owner.wait(), 35)


@pytest.mark.asyncio
async def test_native_guest_cancelled_creation_still_owns_and_reaps_child(tmp_path):
    calendar = Calendar(
        0, AsyncMock(), AsyncMock(),
        participant_roles={1: "kernel", 2: "device", 3: "device"},
    )
    guest = NativeGuest(SimpleNamespace(directory=tmp_path), calendar)
    spawning = asyncio.create_task(guest._spawn("kernel", "/bin/sleep", "60"))
    async with asyncio.timeout(10):
        while not guest.children:
            await asyncio.sleep(0)
    spawning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await spawning
    await asyncio.wait_for(guest.close(), 10)
    evidence = json.loads((tmp_path / "kernel-owner.json").read_text())
    assert evidence["complete"] is True
    assert not Path(f"/proc/{evidence['leader_pid']}").exists()


@pytest.mark.asyncio
async def test_guest_does_not_unmount_ram_without_tree_reaping_receipt(tmp_path):
    calendar = Calendar(
        0, AsyncMock(), AsyncMock(),
        participant_roles={1: "kernel", 2: "device", 3: "device"},
    )
    guest = NativeGuest(SimpleNamespace(directory=tmp_path), calendar)
    guest.children.append(SimpleNamespace(pid=12345, returncode=-9))
    guest._owner_receipts[12345] = tmp_path / "missing-owner.json"
    guest.memory.close = AsyncMock()
    with pytest.raises(ExceptionGroup, match="native guest cleanup failed"):
        await guest.close()
    guest.memory.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_cold_start_uses_the_existing_bootstrap_deadline(tmp_path, monkeypatch):
    # A real owner starts after the old ten-second cutoff, then reaps its real
    # payload. This must succeed inside the already configured startup budget.
    from lifeworld.time_runtime import guest as guest_module
    wrapper = tmp_path / "process_owner.py"
    wrapper.write_text(
        "import runpy,time\ntime.sleep(10.5)\nrunpy.run_path("
        + repr(process_owner.__file__) + ",run_name='__main__')\n"
    )
    monkeypatch.setattr(guest_module, "__file__", str(tmp_path / "guest.py"))
    calendar = Calendar(0, AsyncMock(), AsyncMock(),
                        participant_roles={1: "kernel", 2: "device", 3: "device"})
    guest = NativeGuest(SimpleNamespace(directory=tmp_path), calendar)
    try:
        child = await guest._spawn(
            "network", "/bin/sleep", "60",
            ready_deadline=asyncio.get_running_loop().time() + 30,
        )
        assert child.returncode is None
        assert (tmp_path / "network-owner.ready").exists()
    finally:
        await asyncio.wait_for(guest.close(), 35)
    receipt = json.loads((tmp_path / "network-owner.json").read_text())
    assert receipt["complete"] is True and receipt["remaining_children"] == []


@pytest.mark.asyncio
async def test_owner_wait_uses_remaining_time_without_resetting_deadline(tmp_path, monkeypatch):
    from lifeworld.time_runtime import guest as guest_module
    wrapper = tmp_path / "process_owner.py"
    wrapper.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(guest_module, "__file__", str(tmp_path / "guest.py"))
    calendar = Calendar(0, AsyncMock(), AsyncMock(),
                        participant_roles={1: "kernel", 2: "device", 3: "device"})
    guest = NativeGuest(SimpleNamespace(directory=tmp_path), calendar)
    began = asyncio.get_running_loop().time()
    with pytest.raises(TimeoutError):
        await guest._spawn("network", "/bin/true", ready_deadline=began + .08)
    assert asyncio.get_running_loop().time() - began < 1
    # The owner never installed its signal mask or forked a payload. Ownership
    # stays unresolved; missing reaping evidence must still forbid RAM release.
    with pytest.raises(ExceptionGroup, match="native guest cleanup failed"):
        await asyncio.wait_for(guest.close(), 5)
    assert all(c.returncode is not None for c in guest.children)
