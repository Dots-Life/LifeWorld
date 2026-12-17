"""Boot isolated real kernels for socket/FIFO establishment waits; no Trial."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import tempfile
import time

from lifeworld.time_runtime.calendar import Calendar
from run_fork_cow_probe import build_initramfs
from world_calendar import WorldCalendar

CASES = (
    "accept_sleep",
    "fifo_read",
    "fifo_write",
    "accept_interrupt",
    "fifo_interrupt",
    "accept_cpu",
    "fifo_cpu",
    "unknown_lock",
    "accept_error_unknown",
    "tcp_accept_sleep",
    "tcp_accept_cpu",
)
EPOCH_NS = 1_790_000_000_000_000_000


async def one(args, mode, work, initramfs):
    world = WorldCalendar(EPOCH_NS)
    calendar = Calendar(
        EPOCH_NS,
        world.settle,
        world.next_event,
        participant_roles={1: "kernel"},
        world_resolution_ns=1_000_000_000,
    )
    clients = set()
    errors = []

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
        f"initrd={initramfs}",
        "mem=256M",
        "con0=fd:0,fd:1",
        "con=none",
        "ssl=none",
        "root=/dev/ram0",
        "rdinit=/init",
        f"time-travel=ext-cpu:1:{socket}",
        f"PROBE_CASE={mode}",
        "umid=object-open",
        f"uml_dir={work}/uml",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "TMPDIR": str(work)},
        start_new_session=True,
    )
    lines, rows = [], []
    phase_started = None
    initial_ff = 0
    timed_out = False
    try:
        try:
            async with asyncio.timeout(args.timeout):
                async for raw in process.stdout:
                    line = raw.decode(errors="replace")
                    lines.append(line)
                    if "PROBE {" not in line:
                        continue
                    row = json.loads(line.split("PROBE ", 1)[1])
                    if row["phase"] == "start":
                        phase_started = time.monotonic()
                        initial_ff = calendar.fast_forward_ns
                    else:
                        row["host_sec"] = time.monotonic() - phase_started
                        row["fast_forward_sec"] = (
                            calendar.fast_forward_ns - initial_ff
                        ) / 1e9
                        rows.append(row)
                await process.wait()
        except TimeoutError:
            timed_out = True
        clock = calendar.diagnostics()
    finally:
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        for task in tuple(clients):
            task.cancel()
        await asyncio.gather(*tuple(clients), return_exceptions=True)
        await calendar.close()
        server.close()
        await server.wait_closed()
    args.output.with_name(args.output.stem + "-" + mode + ".log").write_text(
        "".join(lines)
    )
    passed = not timed_out and not errors and process.returncode == 0 and len(rows) == 1
    if passed:
        row = rows[0]
        if "cpu" in mode or "unknown" in mode:
            passed = row["host_sec"] >= 0.20 and row["fast_forward_sec"] < 0.20
        else:
            passed = (
                600 <= row["elapsed_ns"] / 1e9 < 600.5
                and row["host_sec"] < 5
                and row["fast_forward_sec"] > 590
            )
    return {
        "case": mode,
        "passed": passed,
        "timed_out": timed_out,
        "host_elapsed_sec": time.monotonic() - started,
        "measurements": rows,
        "errors": errors,
        "clock": clock,
        "exit_code": process.returncode,
    }


async def run(args):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).with_name("object_open_waits.c")
    result = {
        "scope": __doc__,
        "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "cases": [],
    }
    with tempfile.TemporaryDirectory(prefix="lw-object-open-") as temporary:
        root = Path(temporary)
        image = build_initramfs(root, source)
        for mode in args.cases.split(","):
            if mode not in CASES:
                raise ValueError(mode)
            work = root / mode
            work.mkdir()
            row = await one(args, mode, work, image)
            result["cases"].append(row)
            args.output.write_text(json.dumps(result, indent=2) + "\n")
            print(
                json.dumps(
                    {key: value for key, value in row.items() if key != "clock"}
                ),
                flush=True,
            )
    result["passed"] = all(row["passed"] for row in result["cases"])
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    if not result["passed"]:
        raise RuntimeError(
            "Kernel object wait regression failed; inspect the retained report"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--cases", default=",".join(CASES))
    asyncio.run(run(parser.parse_args()))
