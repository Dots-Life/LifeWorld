import asyncio
import json
import os
import sys

import pytest

from lifeworld.time_runtime.computer_cli import DesktopWorker, run


@pytest.mark.asyncio
async def test_subprocess_timeout_kills_its_descendants_before_late_work(tmp_path):
    marker = tmp_path / "late"
    code = f"import subprocess,sys,time;subprocess.Popen([sys.executable,'-c', {repr('import time;from pathlib import Path;time.sleep(.4);Path(' + repr(str(marker)) + ').touch()')}]);time.sleep(2)"
    with pytest.raises(TimeoutError):
        await run([sys.executable, "-c", code], timeout=0.05)
    await asyncio.sleep(0.5)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_uncertain_input_is_joined_and_never_receives_a_later_command(
    tmp_path, capfd
):
    pidfile = tmp_path / "pid"
    worker = DesktopWorker(
        [
            "/usr/bin/python3",
            "-u",
            "-c",
            f"import os,time;from pathlib import Path;Path({str(pidfile)!r}).write_text(str(os.getpid()));time.sleep(10)",
            "private-desktop-argument",
        ]
    )
    with pytest.raises(TimeoutError):
        await worker.execute({"command": "left_click", "params": {}}, timeout=0.5)
    assert worker.process is None
    diagnostics = capfd.readouterr().err
    assert "private-desktop-argument" not in diagnostics
    captured = next(
        json.loads(line) for line in diagnostics.splitlines() if line.startswith("{")
    )
    row = next(row for row in captured["desktop_timeout_processes"] if row["worker"])
    assert row["pid"] == int(pidfile.read_text()) and row["wchan"]
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
    with pytest.raises(RuntimeError, match="unavailable"):
        await worker.execute({"command": "left_click", "params": {}})


@pytest.mark.asyncio
async def test_fatal_reply_reaps_worker_and_recoverable_bad_input_does_not(tmp_path):
    program = tmp_path / "worker.py"
    program.write_text(
        "import sys,json\nfor line in sys.stdin:\n body=json.loads(line)\n print(json.dumps({'success':False,'error':'test','fatal':body.get('fatal',False)}),flush=True)\n"
    )
    worker = DesktopWorker(["/usr/bin/python3", "-u", str(program)])
    try:
        assert not (await worker.execute({"command": "invalid"}))["success"]
        assert worker.process is not None
        result = await worker.execute({"command": "screenshot", "fatal": True})
        assert result["fatal"] and worker.failed and worker.process is None
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["screenshot", "read_bytes"])
async def test_observation_timeout_reaps_old_worker_and_next_call_is_fresh(
    tmp_path, command
):
    once = tmp_path / "once"
    program = tmp_path / "capture.py"
    program.write_text(
        "import os,sys,time,json\nfrom pathlib import Path\n"
        + f"p=Path({str(once)!r})\n"
        + "if not p.exists():\n p.write_text(str(os.getpid()))\n time.sleep(10)\n"
        + "for line in sys.stdin:\n print(json.dumps({'success': True,'pid':os.getpid()}),flush=True)\n"
    )
    worker = DesktopWorker(["/usr/bin/python3", "-u", str(program)])
    try:
        with pytest.raises(TimeoutError):
            await worker.execute({"command": command, "params": {}}, timeout=0.5)
        old = int(once.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(old, 0)
        assert not worker.failed and worker.process is None
        frame = await worker.execute({"command": command, "params": {}}, timeout=2)
        assert frame["success"] and frame["pid"] != old
        assert worker.observation_failures == 0
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_repeated_read_failure_is_bounded_and_becomes_unavailable():
    worker = DesktopWorker([sys.executable, "-c", "import time;time.sleep(20)"])
    for count in range(3):
        with pytest.raises(TimeoutError):
            await worker.execute({"command": "screenshot", "params": {}}, timeout=0.1)
        assert worker.failed == (count == 2)
    with pytest.raises(RuntimeError, match="unavailable"):
        await worker.execute({"command": "screenshot", "params": {}})
