"""Native command cleanup must not mask the command's primary failure."""

import asyncio
from types import SimpleNamespace

import pytest

from harbor.environments.lifeworld.native_execution import execute


class Process:
    log_id = "process-log"

    async def receive_batch(self):
        raise TimeoutError("guest command timed out")

    async def close(self, *, force=False):
        assert force is True
        raise RuntimeError("cleanup transport timed out")


class Client:
    class Clock:
        def operation(self, _identity):
            class Boundary:
                async def __aenter__(self):
                    return None

                async def __aexit__(self, *_args):
                    return None

            return Boundary()

    clock = Clock()

    async def open_native_process(self, *_args, **_kwargs):
        return Process()


@pytest.mark.asyncio
async def test_close_failure_does_not_mask_primary_execution_error():
    with pytest.raises(TimeoutError, match="guest command timed out") as raised:
        await execute(
            Client(),
            "true",
            cwd="/home/user",
            env={},
            timeout=1,
        )

    assert isinstance(raised.value.native_cleanup_error, RuntimeError)


@pytest.mark.asyncio
async def test_native_command_open_is_bounded_by_the_host_timeout():
    class HangingClient:
        async def open_native_process(self, *_args, **_kwargs):
            await asyncio.Event().wait()

    with pytest.raises(TimeoutError):
        await execute(
            HangingClient(),
            "app-connector app --list-tools",
            cwd="/home/user",
            env={},
            timeout=0.01,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("eof_first", [False, True])
async def test_success_retires_output_without_waiting_for_descendant_eof(eof_first):
    """A child exit and pipe EOF are independent native lifecycle events."""

    class ExitedProcess:
        log_id = "setup-process"

        def __init__(self):
            self.closed = False
            self.returned = []
            self.exit = SimpleNamespace(kind="exit", returncode=0)
            self.outputs = [SimpleNamespace(data=b"ready\n", receipt=1, eof=False)]
            self.outputs.append(
                SimpleNamespace(data=b"", receipt=2, eof=True)
                if eof_first
                else self.exit
            )

        async def receive_batch(self):
            value = self.outputs.pop(0)
            return SimpleNamespace(
                outputs=(value,),
                lease_id=None
                if getattr(value, "kind", None) == "exit"
                else str(value.receipt),
            )

        async def release_batch(self, receipt):
            self.returned.append(int(receipt))

        async def wait_exit(self):
            return self.exit

        async def close(self, *, force=False):
            assert not force  # Successful execution must not kill descendants.
            self.closed = True

    process = ExitedProcess()

    class ExitedClient(Client):
        async def open_native_process(self, *_args, **_kwargs):
            return process

        async def read_evidence(self, log_id, name):
            assert (log_id, name) == (process.log_id, "stderr.txt")
            return b""

    result = await execute(ExitedClient(), "setup", cwd="/home/user", env={}, timeout=1)
    assert result.return_code == 0 and result.stdout == "ready\n"
    assert process.closed
    assert process.returned == ([1, 2] if eof_first else [1])


@pytest.mark.asyncio
async def test_successful_command_cannot_hide_retirement_failure():
    class ExitedProcess:
        log_id = "setup-process"

        async def receive_batch(self):
            return SimpleNamespace(
                outputs=(SimpleNamespace(kind="exit", returncode=0),), lease_id=None
            )

        async def close(self, *, force=False):
            assert not force
            raise RuntimeError("native output retirement failed")

    class ExitedClient(Client):
        async def open_native_process(self, *_args, **_kwargs):
            return ExitedProcess()

        async def read_evidence(self, *_args):
            return b""

    with pytest.raises(RuntimeError, match="native output retirement failed"):
        await execute(ExitedClient(), "setup", cwd="/home/user", env={}, timeout=1)
