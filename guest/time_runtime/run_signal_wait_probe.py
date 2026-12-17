"""Boot real UML kernels for signal waits and wait-source restoration."""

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
    "sigsuspend_alarm",
    "pause_alarm",
    "sigwait_alarm",
    "sigtimedwait_timeout",
    "sigsuspend_child",
    "pause_child",
    "sigwait_child",
    "sigsuspend_cpu",
    "pause_cpu",
    "sigwait_cpu",
    "sigsuspend_restore_unknown",
    "pause_restore_unknown",
    "sigwait_restore_unknown",
    "sigsuspend_error_unknown",
    "sigwait_error_unknown",
)


async def run(args):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).with_name("signal_waits.c")
    result = {
        "scope": __doc__,
        "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "cases": [],
    }
    with tempfile.TemporaryDirectory(prefix="lw-signal-wait-") as temporary:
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
        raise RuntimeError("Kernel signal wait regression failed; inspect the report")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--cases", default=",".join(CASES))
    asyncio.run(run(parser.parse_args()))
