"""Real subprocess tests for the shared native SDK byte-stream transport."""

import asyncio
import json
import os
from pathlib import Path
import pwd
import shutil
import sys
from types import SimpleNamespace

import pytest

from harbor_cua.stdio_transport import RemoteStdioTransport


class LocalEnvironment:
    """Explicit provider fixture; production launch cannot select this class."""

    default_user = pwd.getpwuid(os.getuid()).pw_name

    def evaluator_runtime_user(self):
        return self.default_user

    async def exec(self, command, *, env=None, cwd=None, **kwargs):
        process = await asyncio.create_subprocess_exec(
            "/bin/bash",
            "-c",
            command,
            env={**os.environ, **(env or {})},
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await process.communicate()
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        return SimpleNamespace(
            return_code=process.returncode,
            stdout=stdout.decode(),
            stderr=stderr.decode(),
        )

    exec_capture_output = exec

    async def upload_private_file(self, source, target):
        # Fixtures use a fresh private parent, matching the production contract.
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(Path(source).read_bytes())

    async def upload_file(self, source, target):
        shutil.copyfile(source, target)


@pytest.mark.asyncio
async def test_native_stdio_keeps_one_process_and_replays_output(tmp_path):
    script = (
        "import sys,json,os; "
        "[print(json.dumps({'pid':os.getpid(),'input':json.loads(line)}),flush=True) for line in sys.stdin]"
    )
    transport = RemoteStdioTransport(
        LocalEnvironment(),
        argv=[sys.executable, "-u", "-c", script],
        env={},
        cwd=str(tmp_path),
        root=str(tmp_path / "private"),
    )
    await transport.prepare()
    await transport.connect()
    source = transport.read_messages()
    try:
        await transport.write(json.dumps({"turn": 1}) + "\n")
        first = await anext(source)
        await transport.write(json.dumps({"turn": 2, "body": "a" * 100000}) + "\n")
        second = await anext(source)
        assert first["pid"] == second["pid"] == transport.native_pid
        assert second["input"]["body"] == "a" * 100000
        replay = await transport._exchange({"op": "read", "offset": 0})
        assert replay["offset"] > 0
        await transport.end_input()
        with pytest.raises(StopAsyncIteration):
            await anext(source)
    finally:
        await source.aclose()
        await transport.close()
    assert transport._job.done()
    assert not transport.is_ready()
    assert (tmp_path / "private").stat().st_mode & 0o077 == 0


@pytest.mark.asyncio
async def test_native_stdout_corruption_is_not_silently_skipped(tmp_path):
    transport = RemoteStdioTransport(
        LocalEnvironment(),
        argv=[sys.executable, "-c", "print('not json')"],
        env={},
        cwd=str(tmp_path),
        root=str(tmp_path / "private"),
    )
    await transport.prepare()
    await transport.connect()
    try:
        with pytest.raises(json.JSONDecodeError):
            await anext(transport.read_messages())
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_native_input_replay_and_changed_identity(tmp_path):
    transport = RemoteStdioTransport(
        LocalEnvironment(),
        argv=[
            sys.executable,
            "-u",
            "-c",
            "import sys; [print(line,end='',flush=True) for line in sys.stdin]",
        ],
        env={},
        cwd=str(tmp_path),
        root=str(tmp_path / "private"),
    )
    await transport.prepare()
    await transport.connect()
    try:
        await transport.write('{"value":1}\n')
        assert await transport._exchange(
            {"op": "write", "serial": 1, "data": '{"value":1}\n'}
        ) == {"accepted": True}
        with pytest.raises(RuntimeError, match="identity changed"):
            await transport._exchange(
                {"op": "write", "serial": 1, "data": '{"value":2}\n'}
            )
        await transport.end_input()
        assert [event async for event in transport.read_messages()] == [{"value": 1}]
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_force_close_stops_process_before_eof_can_start_more_work(tmp_path):
    marker = tmp_path / "eof-started-work"
    script = (
        "import sys; from pathlib import Path; sys.stdin.read(); Path("
        + repr(str(marker))
        + ").write_text('unexpected work')"
    )
    transport = RemoteStdioTransport(
        LocalEnvironment(),
        argv=[sys.executable, "-u", "-c", script],
        env={},
        cwd=str(tmp_path),
        root=str(tmp_path / "private"),
    )
    await transport.prepare()
    await transport.connect()
    await transport.close(force=True)
    assert transport._job.done()
    assert not marker.exists()


@pytest.mark.asyncio
async def test_force_close_reaps_native_child_in_a_separate_session(tmp_path):
    child_pid = tmp_path / "child.pid"
    script = (
        "import subprocess,sys; from pathlib import Path; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'],start_new_session=True); "
        + "Path("
        + repr(str(child_pid))
        + ").write_text(str(child.pid)); "
        + "print('{\"ready\":true}',flush=True); sys.stdin.read()"
    )
    transport = RemoteStdioTransport(
        LocalEnvironment(),
        argv=[sys.executable, "-u", "-c", script],
        env={},
        cwd=str(tmp_path),
        root=str(tmp_path / "private"),
    )
    await transport.prepare()
    await transport.connect()
    source = transport.read_messages()
    assert await anext(source) == {"ready": True}
    await source.aclose()
    identity = int(child_pid.read_text())
    await transport.close(force=True)
    assert not Path(f"/proc/{identity}").exists()
