"""Ordinary desktop operations with one bounded, owned X11 worker."""

import asyncio
import base64
import ctypes
import faulthandler
import io
import json
import os
import signal
import sys

MAX_RESPONSE = 24 * 1024 * 1024
DESKTOP_TIMEOUT = 90
READ_ONLY = frozenset(
    {"screenshot", "get_screen_size", "get_cursor_position", "read_bytes"}
)
MODEL_CREDENTIAL_NAMES = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "DESKTOP_MODEL_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_AUTH_TOKEN",
    }
)
# Any other provider or service credential uses one of these conventional
# suffixes; matching them keeps platform variable names out of this file.
CREDENTIAL_SUFFIXES = ("_API_KEY", "_AUTH_TOKEN")


def child_environment():
    """Never hand the harness model credential to an ordinary desktop child."""
    return {
        key: value
        for key, value in os.environ.items()
        if key not in MODEL_CREDENTIAL_NAMES and not key.endswith(CREDENTIAL_SUFFIXES)
    }


def capture(screen):
    image = screen.capture()
    output = io.BytesIO()
    image.save(output, format="PNG", compress_level=1)
    return {"success": True, "image_data": base64.b64encode(output.getvalue()).decode()}


async def run(argv, *, timeout=60):
    process = await asyncio.create_subprocess_exec(
        *argv,
        env=child_environment(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except BaseException:
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        raise
    return {
        "success": process.returncode == 0,
        "return_code": process.returncode,
        "stdout": stdout.decode(errors="replace"),
        "stderr": stderr.decode(errors="replace"),
    }


async def input_lines():
    reader = asyncio.StreamReader(limit=MAX_RESPONSE)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
    )
    try:
        while line := await reader.readline():
            yield line
    finally:
        transport.close()


def parent_death_signal(parent):
    # A killed MCP supervisor must not leave its X11 worker behind.
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot bind desktop worker lifetime")
    if os.getppid() != parent:
        os.kill(os.getpid(), signal.SIGKILL)


def timeout_process_diagnostics(worker_pid):
    from pathlib import Path

    targets = {worker_pid} if worker_pid is not None else set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text().strip() == "Xvfb":
                targets.add(int(entry.name))
                if len(targets) >= 8:
                    break
        except OSError:
            continue
    rows = []
    for pid in sorted(targets):
        root = Path("/proc") / str(pid)
        row = {"pid": pid, "worker": pid == worker_pid}
        try:
            row["name"] = (root / "comm").read_text().strip()
            fields = (root / "stat").read_text().rsplit(")", 1)[1].split()
            row.update(state=fields[0], cpu_ticks=int(fields[11]) + int(fields[12]))
            row["wchan"] = (root / "wchan").read_text().strip()
            selected = {}
            for line in (root / "status").read_text().splitlines():
                key, _, value = line.partition(":")
                if key in {"SigPnd", "ShdPnd", "SigBlk", "SigIgn", "SigCgt", "Threads"}:
                    selected[key] = value.strip()
            row["signals"] = selected
        except OSError as error:
            row["diagnostic_error"] = type(error).__name__
        rows.append(row)
    return rows


class DesktopWorker:
    def __init__(self, argv=None):
        self.argv = argv or [sys.executable, "-u", __file__, "--worker"]
        self.process = None
        self.failed = False
        self.observation_failures = 0

    async def timed_out(self, body):
        # Reap the old worker before admitting any later request. Only a pure
        # observation may be attempted again, as a new explicit call. Never
        # replay keyboard, pointer, clipboard or shell input with unknown effect.
        self.failed = True
        try:
            print(
                json.dumps(
                    {
                        "desktop_timeout_processes": timeout_process_diagnostics(
                            self.process.pid if self.process is not None else None
                        )
                    }
                ),
                file=sys.stderr,
                flush=True,
            )
        except Exception as error:
            print(
                json.dumps({"desktop_timeout_diagnostic_error": type(error).__name__}),
                file=sys.stderr,
                flush=True,
            )
        if self.process is not None and self.process.returncode is None:
            # A Python worker blocked in Xlib cannot service an asyncio timer.
            # Its independent supervisor captures the actual blocking stack
            # before reaping it. No desktop input is repeated for diagnosis.
            try:
                os.kill(self.process.pid, signal.SIGUSR1)
                await asyncio.sleep(0.05)
            except ProcessLookupError:
                pass
        await self.close()
        self.observation_failures += 1
        self.failed = (
            body.get("command") not in READ_ONLY or self.observation_failures >= 3
        )

    async def close(self, *, graceful=False):
        process, self.process = self.process, None
        if process is not None:
            if process.returncode is None:
                if graceful and process.stdin is not None:
                    process.stdin.close()
                    try:
                        await asyncio.wait_for(process.wait(), 2)
                    except asyncio.TimeoutError:
                        pass
                if process.returncode is not None:
                    return
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), 2)
                except asyncio.TimeoutError:
                    os.killpg(process.pid, signal.SIGKILL)
            await process.wait()

    async def execute(self, body, *, timeout=None):
        if self.failed:
            raise RuntimeError("Desktop worker is unavailable")
        if timeout is None:
            timeout = DESKTOP_TIMEOUT
            if body.get("command") == "run_command":
                requested = body.get("params", {}).get("timeout", 300)
                if type(requested) in (int, float) and 0 < requested <= 300:
                    timeout = requested + 5
        try:
            if self.process is None:
                self.process = await asyncio.create_subprocess_exec(
                    *self.argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=sys.stderr,
                    start_new_session=True,
                    preexec_fn=lambda parent=os.getpid(): parent_death_signal(parent),
                    limit=MAX_RESPONSE,
                )
            process = self.process
            stdin, stdout = process.stdin, process.stdout
            if stdin is None or stdout is None:
                raise RuntimeError("Desktop worker pipes are unavailable")

            async def receive():
                stdin.write((json.dumps(body) + "\n").encode())
                await stdin.drain()
                line = await stdout.readline()
                if not line:
                    raise RuntimeError(
                        "Desktop worker ended before returning its result"
                    )
                result = json.loads(line)
                if type(result) is not dict or type(result.get("success")) is not bool:
                    raise RuntimeError("Desktop worker returned an invalid result")
                return result

            result = await asyncio.wait_for(receive(), timeout)
            if result.get("code") == "desktop_timeout":
                await self.timed_out(body)
                result.update(fatal=self.failed, retryable=not self.failed)
            elif result.get("fatal"):
                self.failed = True
                await self.close()
            elif result.get("success"):
                self.observation_failures = 0
            return result
        except asyncio.TimeoutError:
            await self.timed_out(body)
            raise
        except BaseException:
            self.failed = True
            await self.close()
            raise


async def worker_main():
    from computer import ComputerOperationRejected, ComputerService
    from clipboard import Clipboard
    from keyboard import Keyboard
    from pointer import Pointer
    from screen import Screen

    faulthandler.register(signal.SIGUSR1, all_threads=True)

    clipboard = None
    keyboard = Keyboard()
    pointer = Pointer(keyboard.display)
    screen = Screen(pointer)

    async def paste(value):
        nonlocal clipboard
        if clipboard is None:
            clipboard = Clipboard()
        await clipboard.set(value)
        keyboard.press(["ctrl", "v"])

    service = ComputerService(
        run,
        capture=lambda: capture(screen),
        paste=paste,
        keyboard=keyboard,
        pointer=pointer,
    )
    try:
        async for line in input_lines():
            try:
                result = await service.command(json.loads(line))
            except asyncio.TimeoutError:
                # The subprocess is already killed and joined by run().
                result = {
                    "success": False,
                    "error": "Desktop subprocess exceeded its timeout",
                    "code": "desktop_timeout",
                    "fatal": True,
                }
            except (ValueError, ComputerOperationRejected) as error:
                result = {"success": False, "error": str(error)}
            except Exception as error:
                # Only explicit validation and ordinary file-operation rejects
                # are recoverable. Unknown backend exceptions may follow a
                # partial input; never turn them into a safe-to-retry error.
                result = {
                    "success": False,
                    "error": str(error),
                    "code": "desktop_backend_failed",
                    "fatal": True,
                }
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if result.get("fatal"):
                return
    finally:
        keyboard.close()
        if clipboard is not None:
            await clipboard.close()


async def main():
    os.environ["DISPLAY"] = ":0"
    os.environ["XAUTHORITY"] = "/home/user/.Xauthority"
    owner = asyncio.current_task()
    assert owner is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, owner.cancel)
    if sys.argv[1:] == ["--worker"]:
        await worker_main()
        return
    if sys.argv[1:]:
        raise ValueError("unexpected desktop command argument")
    # Clipboard selection lives in the input worker. Reaping a stalled screen
    # read must not discard clipboard ownership or interrupt an input command.
    observation, inputs = DesktopWorker(), DesktopWorker()
    try:
        # Establish both X11 connections before accepting input. A connection
        # opened for the first click could itself block behind a WM server grab,
        # before XTestGrabControl has had a chance to take effect.
        for worker in (inputs, observation):
            ready = await worker.execute({"command": "get_screen_size", "params": {}})
            if not ready.get("success"):
                raise RuntimeError("Desktop input initialization failed")
        async for line in input_lines():
            try:
                body = json.loads(line)
                if type(body) is not dict:
                    raise ValueError("desktop request must be an object")
            except ValueError as error:
                print(json.dumps({"success": False, "error": str(error)}), flush=True)
                continue
            worker = observation if body.get("command") in READ_ONLY else inputs
            try:
                result = await worker.execute(body)
            except asyncio.TimeoutError:
                result = {
                    "success": False,
                    "error": "Desktop operation exceeded its execution deadline",
                    "code": "desktop_timeout",
                    "fatal": worker.failed,
                    "retryable": not worker.failed,
                    "command": body.get("command"),
                    "effect_unknown": body.get("command") not in READ_ONLY,
                }
            except Exception as error:
                result = {
                    "success": False,
                    "error": str(error),
                    "fatal": True,
                    "code": "desktop_worker_failed",
                    "command": body.get("command"),
                    "effect_unknown": body.get("command") not in READ_ONLY,
                }
            if result.get("fatal"):
                result.setdefault("code", "desktop_worker_failed")
                result.setdefault("command", body.get("command"))
                result.setdefault(
                    "effect_unknown", body.get("command") not in READ_ONLY
                )
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if result.get("fatal"):
                return 1
    finally:
        try:
            await observation.close(graceful=True)
        finally:
            await inputs.close(graceful=True)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()) or 0)
    except asyncio.CancelledError:
        # The registered SIGTERM handler cancels the owning task so cleanup is
        # joined. It is an actual signal exit, not an unhandled Python failure.
        sys.exit(128 + signal.SIGTERM)
