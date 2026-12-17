"""Real process failures recover without interrupting healthy platform siblings."""

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lifeworld.platform_service.supervisor import Supervisor, append_log


def specification(root, name, code):
    return {
        "name": name,
        "command": [sys.executable, "-c", code],
        "cwd": str(root),
        "environment": dict(os.environ),
        "log": str(root / (name + ".log")),
    }


@pytest.mark.asyncio
async def test_failed_service_restarts_without_restarting_healthy_sibling(tmp_path):
    supervisor = Supervisor(
        tmp_path / "owner", restart_base=0.02, restart_max=0.05, shutdown_timeout=1
    )
    await supervisor.start()
    sleeper = "import signal; signal.pause()"
    try:
        healthy = await supervisor.register(
            specification(tmp_path, "platform", sleeper)
        )
        failed = await supervisor.register(specification(tmp_path, "proxy", sleeper))
        os.kill(failed, signal.SIGKILL)
        async with asyncio.timeout(5):
            while supervisor.services["proxy"]["process"].pid == failed:
                await asyncio.sleep(0.01)
        state = supervisor.status()["services"]
        assert state["platform"]["pid"] == healthy
        assert state["platform"]["restarts"] == 0
        assert state["proxy"]["running"] and state["proxy"]["restarts"] == 1
        # Re-registering the identical owner is idempotent; changed commands
        # cannot silently replace a service that is already using its state.
        assert (
            await supervisor.register(specification(tmp_path, "platform", sleeper))
            == healthy
        )
        with pytest.raises(ValueError, match="configuration changed"):
            await supervisor.register(
                specification(tmp_path, "platform", "print('other')")
            )
    finally:
        await supervisor.close()
    assert all(
        row["process"].returncode is not None for row in supervisor.services.values()
    )


@pytest.mark.asyncio
async def test_dead_launcher_with_inherited_stdout_cannot_block_recovery(tmp_path):
    supervisor = Supervisor(
        tmp_path / "owner", restart_base=0.02, restart_max=0.05, shutdown_timeout=1
    )
    await supervisor.start()
    marker = tmp_path / "first-start"
    code = (
        "import os,sys,signal; from pathlib import Path; "
        f"p=Path({str(marker)!r}); "
        "first=not p.exists(); p.write_text(str(os.getpid())); "
        "\nif first:\n"
        " child=os.fork()\n"
        " if child == 0: signal.pause()\n"
        " else: os._exit(2)\n"
        "else: signal.pause()\n"
    )
    try:
        original = await supervisor.register(specification(tmp_path, "worker", code))
        async with asyncio.timeout(5):
            while supervisor.services["worker"]["process"].pid == original:
                await asyncio.sleep(0.01)
        assert supervisor.status()["services"]["worker"]["restarts"] == 1
    finally:
        await supervisor.close()


def test_service_logs_have_a_fixed_retention_bound(tmp_path, monkeypatch):
    from lifeworld.platform_service import supervisor

    monkeypatch.setattr(supervisor, "LOG_BYTES", 100)
    path = tmp_path / "service.log"
    for index in range(20):
        append_log(path, bytes([index]) * 60)
    assert len(list(tmp_path.iterdir())) == 3
    assert sum(p.stat().st_size for p in tmp_path.iterdir()) <= 300
    assert path.read_bytes() == bytes([19]) * 60


@pytest.mark.parametrize("kind", ["service", "model"])
def test_owner_death_stops_a_child_that_ignores_sigterm(tmp_path, kind):
    marker = tmp_path / "child-ready"
    parent_code = """
import os, subprocess, sys, time
kind, marker = sys.argv[1:]
code = ('import os, signal, time; from pathlib import Path; '
        + ('from lifeworld.model_service.supervisor import bind_parent_lifetime; bind_parent_lifetime(); ' if kind == 'model' else '')
        + 'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
        + 'Path(' + repr(marker) + ').write_text(str(os.getpid())); time.sleep(300)')
command = [sys.executable, '-c', code]
if kind == 'service':
    command = [sys.executable, '-m', 'lifeworld.platform_service.child', *command]
child = subprocess.Popen(command, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    env={**os.environ, 'LIFEWORLD_SERVICE_OWNER_PID': str(os.getpid()), 'LIFEWORLD_MODEL_OWNER_PID': str(os.getpid())})
time.sleep(300)
"""
    parent = subprocess.Popen([sys.executable, "-c", parent_code, kind, str(marker)])
    child = None
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists()
        child = int(marker.read_text())
        parent.kill()
        parent.wait(timeout=5)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            proc = Path("/proc") / str(child) / "stat"
            try:
                state = proc.read_text().split()[2]
            except FileNotFoundError:
                return
            if state == "Z":
                return
            time.sleep(0.01)
        pytest.fail("child ignored owner death and remained alive")
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=5)
        if child is not None:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
