"""Boot a real UML guest for ordinary fork/COW and background sleep checks.

This explicit fixture neither injects failures nor changes memory limits. It
does not exercise partial dup_mmap failure cleanup; that coverage is separate
from a passing ordinary-process smoke test.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import tempfile
import time

from lifeworld.time_runtime.calendar import Calendar
from world_calendar import WorldCalendar

EPOCH_NS = 1_790_000_000_000_000_000


def build_initramfs(directory: Path, source: Path | None = None) -> Path:
    binary = directory / "init"
    subprocess.run(
        [
            "cc",
            "-static",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(source or Path(__file__).with_name("fork_cow.c")),
            "-o",
            str(binary),
        ],
        check=True,
    )
    # A newc archive with one static init needs neither a host BusyBox nor cpio.
    archive = bytearray()
    for inode, (name, mode, body, device_minor) in enumerate(
        (
            ("dev", stat.S_IFDIR | 0o755, b"", 0),
            ("dev/console", stat.S_IFCHR | 0o600, b"", 1),
            ("init", stat.S_IFREG | 0o755, binary.read_bytes(), 0),
            ("TRAILER!!!", 0, b"", 0),
        ),
        1,
    ):
        encoded_name = name.encode() + b"\0"
        fields = (
            inode,
            mode,
            0,
            0,
            1,
            0,
            len(body),
            0,
            0,
            5 if device_minor else 0,
            device_minor,
            len(encoded_name),
            0,
        )
        archive.extend(b"070701" + "".join(f"{value:08x}" for value in fields).encode())
        archive.extend(encoded_name)
        archive.extend(b"\0" * (-len(archive) % 4))
        archive.extend(body)
        archive.extend(b"\0" * (-len(archive) % 4))
    image = directory / "initramfs.cpio"
    image.write_bytes(archive)
    return image


async def run(args):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lw-fork-cow-") as temporary:
        work = Path(temporary)
        initramfs = build_initramfs(work)
        world = WorldCalendar(EPOCH_NS)
        calendar = Calendar(
            EPOCH_NS,
            world.settle,
            world.next_event,
            participant_roles={1: "kernel"},
            world_resolution_ns=1_000_000_000,
        )
        clients = set()
        failure = asyncio.get_running_loop().create_future()

        async def connected(reader, writer):
            task = asyncio.current_task()
            clients.add(task)
            try:
                await calendar.serve(reader, writer)
            except Exception as error:
                if not failure.done():
                    failure.set_result(error)
            finally:
                clients.remove(task)

        socket = work / "calendar.sock"
        server = await asyncio.start_unix_server(connected, path=str(socket))
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            str(args.kernel),
            f"initrd={initramfs}",
            "mem=256M",
            "con0=fd:0,fd:1",
            "con=none",
            "ssl=none",
            "root=/dev/ram0",
            "rdinit=/init",
            f"time-travel=ext-cpu:1:{socket}",
            "umid=fork-cow",
            f"uml_dir={work}/uml",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "TMPDIR": str(work)},
            start_new_session=True,
        )
        communication = asyncio.create_task(process.communicate())
        try:
            done, _ = await asyncio.wait(
                (communication, failure),
                timeout=args.timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if failure in done:
                raise failure.result()
            if communication not in done:
                raise TimeoutError("ordinary fork/COW guest exceeded host deadline")
            output, _ = communication.result()
            log = output.decode(errors="replace")
            args.output.with_suffix(".log").write_text(log)
            rows = [
                json.loads(line.split("PROBE ", 1)[1])
                for line in log.splitlines()
                if "PROBE {" in line
            ]
            cases = {row["case"]: row for row in rows}
            passed = (
                process.returncode == 0
                and "FORK_COW_EXIT=0" in log
                and cases.get("fork_cow", {}).get("passed") is True
                and 600_000_000_000
                <= cases.get("background_child_sleep", {}).get("elapsed_ns", 0)
                <= 600_100_000_000
            )
            result = {
                "kernel": str(args.kernel),
                "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
                "guest_source_sha256": hashlib.sha256(
                    Path(__file__).with_name("fork_cow.c").read_bytes()
                ).hexdigest(),
                "host_elapsed_sec": time.monotonic() - started,
                "cases": rows,
                "exit_code": process.returncode,
                "passed": passed,
                "scope": "Isolated real UML ordinary fork/COW and background sleep; no formal trial.",
                "fault_injection_performed": False,
                "partial_dup_failure_dynamically_exercised": False,
            }
            args.output.write_text(json.dumps(result, indent=2) + "\n")
            print(json.dumps(result, indent=2))
            if not passed:
                raise RuntimeError("ordinary fork/COW guest failed; inspect log")
        finally:
            if process.returncode is None:
                os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
            if not communication.done():
                output, _ = await communication
                args.output.with_suffix(".log").write_text(
                    output.decode(errors="replace")
                )
            communication.cancel()
            await asyncio.gather(communication, return_exceptions=True)
            for task in tuple(clients):
                task.cancel()
            await asyncio.gather(*tuple(clients), return_exceptions=True)
            await calendar.close()
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=90)
    asyncio.run(run(parser.parse_args()))
