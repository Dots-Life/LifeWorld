"""Isolated real UML UBD/ext4 completion and timer-signal stress.

Four writers verify data, fsync, truncate, create/unlink and enumerate directories
while real guest timer signals run. A clean 120-second wait follows disk teardown.
The fixture uses a private scratch image, never a production guest or trial.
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


def build_initramfs(directory: Path) -> Path:
    binary = directory / "init"
    subprocess.run(
        [
            "cc",
            "-static",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(Path(__file__).with_name("disk_irq.c")),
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
    with tempfile.TemporaryDirectory(prefix="lw-disk-irq-") as temporary:
        work = Path(temporary)
        initramfs = build_initramfs(work)
        disk = work / "scratch.ext4"
        with disk.open("wb") as stream:
            stream.truncate(128 * 1024 * 1024)
        subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", str(disk)], check=True)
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
            f"ubda={disk}",
            "mem=256M",
            "con0=fd:0,fd:1",
            "con=none",
            "ssl=none",
            "root=/dev/ram0",
            "rdinit=/init",
            f"time-travel=ext-cpu:1:{socket}",
            "ttdiag=1",
            "umid=disk-irq",
            f"uml_dir={work}/uml",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "TMPDIR": str(work)},
            start_new_session=True,
        )
        phase_times = {}

        async def capture():
            chunks = []
            while line := await process.stdout.readline():
                chunks.append(line)
                if b"PROBE {" in line:
                    row = json.loads(line.split(b"PROBE ", 1)[1])
                    phase_times[row["case"]] = time.monotonic()
            await process.wait()
            return b"".join(chunks), None

        communication = asyncio.create_task(capture())
        try:
            done, _ = await asyncio.wait(
                (communication, failure),
                timeout=args.timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if failure in done:
                raise failure.result()
            if communication not in done:
                raise TimeoutError("disk I/O and timer guest exceeded host deadline")
            output, _ = communication.result()
            log = output.decode(errors="replace")
            args.output.with_suffix(".log").write_text(log)
            rows = [
                json.loads(line.split("PROBE ", 1)[1])
                for line in log.splitlines()
                if "PROBE {" in line
            ]
            cases = {row["case"]: row for row in rows}
            sleep_host_sec = (
                phase_times["after_disk_sleep"] - phase_times["disk_irq"]
                if {"after_disk_sleep", "disk_irq"} <= phase_times.keys()
                else None
            )
            passed = (
                process.returncode == 0
                and "DISK_IRQ_EXIT=0" in log
                and cases.get("disk_irq", {}).get("passed") is True
                and 120_000_000_000
                <= cases.get("after_disk_sleep", {}).get("elapsed_ns", 0)
                <= 120_100_000_000
                and sleep_host_sec is not None
                and 0 <= sleep_host_sec < 10
            )
            result = {
                "kernel": str(args.kernel),
                "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
                "guest_source_sha256": hashlib.sha256(
                    Path(__file__).with_name("disk_irq.c").read_bytes()
                ).hexdigest(),
                "host_elapsed_sec": time.monotonic() - started,
                "after_disk_sleep_host_sec": sleep_host_sec,
                "cases": rows,
                "exit_code": process.returncode,
                "passed": passed,
                "scope": "Isolated real UML UBD/ext4, timer signals and idle fast-forward; no formal trial.",
                "fault_injection_performed": False,
                "test_scope": "1200 ext4 cycles, 2400 fsync calls, actual guest SIGALRM and UBD completion SIGIO",
            }
            args.output.write_text(json.dumps(result, indent=2) + "\n")
            print(json.dumps(result, indent=2))
            if not passed:
                raise RuntimeError("disk I/O and timer guest failed; inspect log")
        except BaseException as error:
            args.output.with_suffix(".failure.json").write_text(
                json.dumps(
                    {
                        "passed": False,
                        "kernel_sha256": hashlib.sha256(
                            args.kernel.read_bytes()
                        ).hexdigest(),
                        "error": repr(error),
                        "host_elapsed_sec": time.monotonic() - started,
                        "completed_phases": phase_times,
                        "clock": calendar.diagnostics(),
                    },
                    indent=2,
                )
                + "\n"
            )
            raise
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
    parser.add_argument("--timeout", type=float, default=180)
    asyncio.run(run(parser.parse_args()))
