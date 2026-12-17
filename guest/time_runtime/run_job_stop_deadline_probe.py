"""Real kernel terminal fence, root reap and ext4 evidence; no host mount."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from lifeworld.time_runtime.calendar import Calendar
from run_fork_cow_probe import build_initramfs
from world_calendar import WorldCalendar

EPOCH_NS = 1_790_000_000_000_000_000


async def run(args):
    source = Path(__file__).with_name("job_stop_deadline.c")
    with tempfile.TemporaryDirectory(prefix="lw-job-stop-deadline-") as temporary:
        work = Path(temporary)
        image = build_initramfs(work, source)
        disk = work / "scratch.ext4"
        with disk.open("wb") as stream:
            stream.truncate(64 * 1024 * 1024)
        subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", str(disk)], check=True)
        world = WorldCalendar(EPOCH_NS)
        calendar = Calendar(
            EPOCH_NS,
            world.settle,
            world.next_event,
            participant_roles={1: "kernel"},
            world_resolution_ns=1_000_000_000,
            world_deadline_ns=EPOCH_NS + 600_000_000_000,
        )
        clients, errors = set(), []

        async def connected(reader, writer):
            task = asyncio.current_task()
            clients.add(task)
            try:
                await calendar.serve(reader, writer)
            except Exception as error:
                errors.append(repr(error))
            finally:
                clients.remove(task)

        socket = work / "calendar.sock"
        server = await asyncio.start_unix_server(connected, path=str(socket))
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            str(args.kernel),
            f"initrd={image}",
            f"ubda={disk}",
            "mem=256M",
            "con0=fd:0,fd:1",
            "con=none",
            "ssl=none",
            "root=/dev/ram0",
            "rdinit=/init",
            f"time-travel=ext-cpu:1:{socket}",
            "ttdiag=1",
            "umid=job-stop-deadline",
            f"uml_dir={work}/uml",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, "TMPDIR": str(work)},
        )
        communication = asyncio.create_task(process.communicate())
        try:
            await asyncio.wait_for(asyncio.shield(communication), args.timeout)
            output, _ = communication.result()
            log = output.decode(errors="replace")
            args.output.with_suffix(".log").write_text(log)
            before, after = {}, {}
            for name in ("primary-before", "detached-before"):
                value = subprocess.run(
                    ["debugfs", "-R", "cat /" + name, str(disk)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                before[name] = value.stdout == "saved"
            for name in ("primary-after", "detached-after", "late-user-after"):
                value = subprocess.run(
                    ["debugfs", "-R", "stat /" + name, str(disk)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                after[name] = "File not found" in value.stderr
            passed = (
                not errors
                and process.returncode == 0
                and "DEADLINE_FENCE_EXIT=0" in log
                and all(before.values())
                and all(after.values())
                and (calendar.termination or {}).get("world_time_ns")
                == EPOCH_NS + 600_000_000_000
                and calendar.diagnostics()["world_cut_ns"] == 600_000_000_000
            )
            result = {
                "scope": __doc__,
                "passed": passed,
                "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "host_seconds": time.monotonic() - started,
                "before_saved": before,
                "after_absent": after,
                "termination": calendar.termination,
                "errors": errors,
                "exit_code": process.returncode,
                "clock": calendar.diagnostics(),
            }
            args.output.write_text(json.dumps(result, indent=2) + "\n")
            print(json.dumps({k: v for k, v in result.items() if k != "clock"}))
            if not passed:
                raise RuntimeError("Job-stop terminal fence regression failed")
        finally:
            if process.returncode is None:
                os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
            if not communication.done():
                output, _ = await communication
                args.output.with_suffix(".log").write_text(
                    output.decode(errors="replace")
                )
            for task in tuple(clients):
                task.cancel()
            await asyncio.gather(*tuple(clients), return_exceptions=True)
            await calendar.close()
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=30)
    asyncio.run(run(parser.parse_args()))
