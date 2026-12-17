"""Real UML deadline test with a detached sleeper and an actual frozen disk.

This explicit fixture cannot start or modify a platform trial.
"""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from run_probe import EPOCH_NS
from world_calendar import WorldCalendar
from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest, PreparedGuest
from lifeworld.time_runtime.provider import GuestArtifacts
from lifeworld.time_runtime.snapshot import merge_cow


async def run(args):
    work = Path(tempfile.mkdtemp(prefix="lw-world-deadline-"))
    assets = GuestArtifacts.load(args.artifacts)
    prepared = await PreparedGuest.prepare(
        work / "guest",
        rootfs=assets.rootfs,
        process_device=assets.process_device,
        network_device=assets.network_device,
        kernel=Artifact(
            args.kernel, hashlib.sha256(args.kernel.read_bytes()).hexdigest()
        ),
    )
    world = WorldCalendar(EPOCH_NS)
    calendar = Calendar(
        EPOCH_NS,
        world.settle,
        world.next_event,
        participant_roles={1: "kernel", 2: "device", 3: "device"},
        world_resolution_ns=1_000_000_000,
        world_deadline_ns=EPOCH_NS + 600_000_000_000,
    )
    guest = NativeGuest(prepared, calendar)
    try:
        async with asyncio.timeout(120):
            await guest.start()
            await guest.processes.request(
                "configure",
                dict(
                    gateway="192.168.254.1",
                    domains=[],
                    cli_apps={},
                    clients=[],
                    native_software=[],
                    product_shell_access=False,
                    lifecycle="evaluation",
                ),
            )
            program = """import pathlib,subprocess,sys,time
print('READY',flush=True)
assert sys.stdin.readline()=='GO\\n'
pathlib.Path('/home/user/before-deadline').write_text('saved')
subprocess.Popen(['/usr/bin/python3','-c',"import pathlib,time;time.sleep(1200);pathlib.Path('/home/user/detached-after').write_text('bad')"],start_new_session=True)
print('ARMED',flush=True)
time.sleep(1200)
pathlib.Path('/home/user/primary-after').write_text('bad')
"""
            process = await guest.open_native_process(
                ["/usr/bin/python3", "-u", "-c", program],
                {},
                "/home/user",
                episode_primary=True,
                log_dir=work / "streams",
            )
            first = await process.receive()
            async with process.clock.operation("fixture:initial"):
                await process.acknowledge(first.receipt)
                initial = await process.send(b"GO\n")
                await guest.complete_bootstrap(initial)
            armed = await process.receive()
            await process.acknowledge(armed.receipt)
            # The native fence stops users at D. The ordinary timeout cleanup
            # then terminates the primary and collects the real freeze receipt.
            while calendar.termination is None:
                await asyncio.sleep(0.01)
            result = await process.close(force=True)
            assert calendar.termination["world_time_ns"] == EPOCH_NS + 600_000_000_000
            assert result.returncode == -9
            assert guest.processes.snapshot is not None
            assert calendar._world_cut_ns == 600_000_000_000
            image = work / "snapshot.ext4"
            await asyncio.to_thread(
                merge_cow, work / "guest/disk.cow", assets.rootfs.path, image
            )

            def disk(command):
                return subprocess.run(
                    ["debugfs", "-R", command, str(image)],
                    capture_output=True,
                    text=True,
                    check=True,
                )

            assert disk("cat /home/user/before-deadline").stdout == "saved"
            for name in ("detached-after", "primary-after"):
                assert "File not found" in disk("stat /home/user/" + name).stderr
            receipt = dict(
                status="passed",
                directory=str(work),
                termination=calendar.termination,
                exit_returncode=result.returncode,
                filesystem_freeze=guest.processes.snapshot,
                clock=calendar.diagnostics(),
                detached_and_primary_after_deadline_absent=True,
            )
            args.output.write_text(json.dumps(receipt, indent=2) + "\n")
            print(json.dumps({k: v for k, v in receipt.items() if k != "clock"}))
    finally:
        (work / "calendar.json").write_text(
            json.dumps(calendar.diagnostics(), indent=2) + "\n"
        )
        await guest.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("artifacts", "kernel", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    asyncio.run(run(parser.parse_args()))
