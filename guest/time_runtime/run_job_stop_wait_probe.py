"""Boot real UML kernels for job-control stops and conservative ptrace waits."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import tempfile

from run_fork_cow_probe import build_initramfs
from run_object_open_wait_probe import one

CASES = (
    "job_stop_continue",
    "job_stop_kill",
    "job_stop_read",
    "job_stop_repeated",
    "job_stop_sigttin",
    "job_stop_cpu",
    "job_stop_restore_unknown",
    "ptrace_unknown",
)


async def run(args):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).with_name("job_stop_waits.c")
    result = {
        "scope": __doc__,
        "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "cases": [],
    }
    with tempfile.TemporaryDirectory(prefix="lw-job-stop-wait-") as temporary:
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
                json.dumps({k: v for k, v in row.items() if k != "clock"}), flush=True
            )
    result["passed"] = all(row["passed"] for row in result["cases"])
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    if not result["passed"]:
        raise RuntimeError("Kernel job-control stop regression failed; inspect report")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--cases", default=",".join(CASES))
    asyncio.run(run(parser.parse_args()))
