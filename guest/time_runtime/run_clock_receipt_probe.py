"""Explicit kernel/device clock experiment; no model, credentials, or Trial.

Unlike a sleep-duration check, this compares guest realtime with the native
device receipt of the bytes containing it. A permanent boot clock offset can
pass every relative-duration test and still invalidate an episode's freeze.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import time

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest, PreparedGuest

EPOCH_NS = 1_790_000_000_000_000_000


async def probe(args):
    inputs = json.loads(args.artifacts.read_text())
    artifacts = {
        name: Artifact(Path(value["path"]), value["sha256"])
        for name, value in inputs.items()
    }
    args.work.mkdir(parents=True, exist_ok=False)
    report = {"scope": __doc__, "artifacts": inputs, "boots": []}

    async def settle(cut, minimum):
        return cut

    async def next_event():
        return None

    try:
        for index in range(args.boots):
            work = args.work / str(index)
            work.mkdir()
            calendar = Calendar(
                EPOCH_NS,
                settle,
                next_event,
                participant_roles={1: "kernel", 2: "device", 3: "device"},
                world_resolution_ns=1_000_000_000,
            )
            guest = NativeGuest(
                await PreparedGuest.prepare(work / "guest", **artifacts), calendar
            )
            row = {"index": index, "samples": []}
            report["boots"].append(row)
            began = time.monotonic()
            try:
                async with asyncio.timeout(300):
                    await guest.start(memory_mb=args.memory_mb)
                    program = (
                        "import json,sys,time\n"
                        "print('READY',flush=True)\n"
                        "assert sys.stdin.readline()=='GO\\n'\n"
                        f"for i in range({args.samples}):\n"
                        " print(json.dumps({'realtime_ns':time.time_ns()}),flush=True)\n"
                        " time.sleep(.007001+i%13*.000000017)\n"
                    )
                    process = await guest.open_native_process(
                        ["/usr/bin/python3", "-u", "-c", program],
                        {},
                        "/home/user",
                        episode_primary=True,
                        log_dir=work / "process",
                    )
                    readiness = bytearray()
                    while b"\n" not in readiness:
                        first = await process.receive()
                        if getattr(first, "kind", None) == "exit" or first.eof:
                            raise AssertionError("guest exited before readiness")
                        readiness.extend(first.data)
                        async with process.clock.operation(
                            f"probe-ready:{first.receipt}"
                        ):
                            await process.acknowledge(first.receipt)
                    if readiness != b"READY\n":
                        raise AssertionError(
                            f"unexpected guest readiness: {readiness!r}"
                        )
                    async with process.clock.operation("probe-start"):
                        sent = await process.send(b"GO\n")
                        await guest.complete_bootstrap(sent)
                    pending = bytearray()
                    while True:
                        chunk = await process.receive()
                        if getattr(chunk, "kind", None) == "exit":
                            break
                        pending.extend(chunk.data)
                        while b"\n" in pending:
                            line, _, pending = pending.partition(b"\n")
                            sample = json.loads(line)
                            sample["receipt_ns"] = chunk.world_time_ns
                            row["samples"].append(sample)
                            if (
                                not EPOCH_NS
                                <= sample["realtime_ns"]
                                <= chunk.world_time_ns
                            ):
                                raise AssertionError(
                                    f"guest clock exceeds receipt: {sample}"
                                )
                        async with process.clock.operation(
                            f"probe-read:{chunk.receipt}"
                        ):
                            await process.acknowledge(chunk.receipt)
                        if chunk.eof:
                            break
                    exited = await process.wait_exit()
                    if (
                        exited.returncode
                        or pending
                        or len(row["samples"]) != args.samples
                    ):
                        raise AssertionError("clock experiment did not complete")
                    await process.close()
                    row["snapshot"] = guest.processes.snapshot
                    row["passed"] = True
            finally:
                await guest.close()
                row["host_sec"] = time.monotonic() - began
                row["clock"] = calendar.diagnostics()
            if row["clock"]["failure"] is not None:
                raise AssertionError("calendar failed during experiment teardown")
            print(
                json.dumps({k: row[k] for k in ("index", "host_sec", "passed")}),
                flush=True,
            )
    finally:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--boots", type=int, default=3)
    parser.add_argument("--samples", type=int, default=128)
    parser.add_argument("--memory-mb", type=int, default=4096)
    args = parser.parse_args()
    if args.boots < 1 or args.samples < 1:
        parser.error("boots and samples must be positive")
    asyncio.run(probe(args))
