"""Explicit native virtio process-channel fixture; never assembles a Task."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.channel import ClockClient, DeviceChannel, Kind
from lifeworld.time_runtime.control import ControlServer
from run_probe import EPOCH_NS, build_image
from world_calendar import WorldCalendar


async def run(args):
    with tempfile.TemporaryDirectory(prefix="lw-native-process-") as temporary:
        work = Path(temporary)
        root = work / "root"
        root.mkdir()
        image = work / "initramfs.cpio"
        build_image(root, image, cpu_check=False)
        (root / "home/user").mkdir(parents=True)
        (root / "process.py").write_bytes(
            Path("lifeworld/time_runtime/guest_process.py").read_bytes()
        )
        (root / "guest_session.py").write_bytes(
            Path("lifeworld/time_runtime/guest_session.py").read_bytes()
        )
        (root / "guest_setup.py").write_bytes(
            Path("lifeworld/time_runtime/guest_setup.py").read_bytes()
        )
        (root / "init").write_text("""#!/bin/sh
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t cgroup2 cgroup2 /sys/fs/cgroup
mkdir -p /sys/fs/cgroup/user.slice/user-1000.slice
mount -t devtmpfs devtmpfs /dev
exec /usr/bin/python3.10 /process.py
""")
        listing = subprocess.check_output(["find", ".", "-print0"], cwd=root)
        with image.open("wb") as output:
            subprocess.run(
                ["cpio", "--null", "--create", "--format=newc", "--owner=0:0"],
                cwd=root,
                input=listing,
                stdout=output,
                stderr=subprocess.PIPE,
                check=True,
            )
        world = WorldCalendar(EPOCH_NS)
        calendar = Calendar(
            EPOCH_NS,
            world.settle,
            world.next_event,
            participant_roles={1: "kernel", 3: "device"},
            world_resolution_ns=1_000_000_000,
        )
        control = ControlServer(
            calendar, work / "private/control.sock", owner_uid=os.getuid()
        )
        await control.start()
        failure = asyncio.get_running_loop().create_future()
        clients = set()

        async def connected(reader, writer):
            task = asyncio.current_task()
            clients.add(task)
            try:
                await calendar.serve(reader, writer)
            except Exception as error:
                if not failure.done():
                    failure.set_result(error)
            finally:
                clients.discard(task)

        server = await asyncio.start_unix_server(connected, path=work / "calendar.sock")
        device = guest = channel = clock = None
        device_log = guest_log = None
        records = []
        started = time.monotonic()
        error = None
        try:
            async with asyncio.timeout(args.timeout):
                async with calendar.operation("fixture:bootstrap"):
                    device = await asyncio.create_subprocess_exec(
                        str(args.device),
                        str(work / "calendar.sock"),
                        str(work / "vhost.sock"),
                        str(control.path),
                        str(work / "host.sock"),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        start_new_session=True,
                    )
                    device_log = asyncio.create_task(device.communicate())
                    while not (work / "host.sock").exists():
                        if device_log.done():
                            raise RuntimeError(
                                "native console failed before connecting"
                            )
                        await asyncio.sleep(0.01)
                    clock = await ClockClient.connect(
                        control.path,
                        epoch_ns=EPOCH_NS,
                        world_resolution_ns=1_000_000_000,
                    )
                    channel = await DeviceChannel.connect(
                        work / "host.sock", clock=clock
                    )
                    guest = await asyncio.create_subprocess_exec(
                        str(args.kernel),
                        f"initrd={image}",
                        "mem=512M",
                        "con0=fd:0,fd:1",
                        "con=none",
                        "ssl=none",
                        "root=/dev/ram0",
                        "rdinit=/init",
                        f"time-travel=ext-cpu:1:{work}/calendar.sock",
                        f"virtio_uml.device={work}/vhost.sock:3",
                        "umid=process-probe",
                        f"uml_dir={work}/uml",
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        env={**os.environ, "TMPDIR": str(work)},
                        start_new_session=True,
                    )
                    guest_log = asyncio.create_task(guest.communicate())

                    async def receive():
                        receiving = asyncio.create_task(channel.receive())
                        done, _ = await asyncio.wait(
                            (receiving, failure, guest_log, device_log),
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if receiving not in done:
                            receiving.cancel()
                            await asyncio.gather(receiving, return_exceptions=True)
                            if failure in done:
                                raise failure.result()
                            raise RuntimeError(
                                "native process fixture ended before receipt"
                            )
                        output = receiving.result()
                        async with clock.operation(f"fixture:consume:{output.receipt}"):
                            value = (
                                json.loads(output.data)
                                if output.kind == Kind.OUTPUT
                                else {"kind": output.kind.name}
                            )
                            records.append(
                                {
                                    "value": value,
                                    "world_time_ns": output.world_time_ns,
                                    "receipt": output.receipt,
                                }
                            )
                            await channel.acknowledge(output.receipt)
                        return value

                    while (await receive())["kind"] != "ready":
                        pass
                    program = """import os,sys,json,time
print(json.dumps({'uid':os.getuid(),'cmdline':open('/proc/cmdline').read().strip()}),flush=True)
assert sys.stdin.readline() == 'GO\\n'
start=time.monotonic_ns()
time.sleep(600)
print(json.dumps({'elapsed_ns':time.monotonic_ns()-start,'realtime_ns':time.time_ns()}),flush=True)
"""
                    await channel.send(
                        json.dumps(
                            {
                                "id": "probe-process",
                                "method": "spawn",
                                "params": {
                                    "argv": ["/usr/bin/python3.10", "-c", program],
                                    "env": {},
                                    "cwd": "/home/user",
                                    "episode_primary": False,
                                },
                            }
                        ).encode()
                        + b"\n"
                    )
                    while not any(r["value"].get("kind") == "stdout" for r in records):
                        await receive()
                    queued = await channel.send(
                        json.dumps(
                            {
                                "id": "probe-go",
                                "method": "stdin",
                                "params": {
                                    "process": "probe-process",
                                    "data": base64.b64encode(b"GO\n").decode(),
                                },
                            }
                        ).encode()
                        + b"\n"
                    )
                while not (
                    {r["value"]["kind"] for r in records}
                    >= {"exit", "stdout_eof", "stderr_eof"}
                ):
                    await receive()
                output = b"".join(
                    base64.b64decode(r["value"]["data"])
                    for r in records
                    if r["value"]["kind"] == "stdout"
                )
                rows = [json.loads(line) for line in output.splitlines()]
                assert rows[0]["uid"] == 1000
                for secret in (
                    str(work),
                    "time-travel",
                    "virtio_uml.device=",
                    "con0=",
                    "uml_dir=",
                ):
                    assert secret not in rows[0]["cmdline"], rows[0]["cmdline"]
                assert 600_000_000_000 <= rows[1]["elapsed_ns"] < 601_000_000_000
                assert world.events, "World did not deliver its earlier mail"
                assert (
                    next(
                        r["value"]["returncode"]
                        for r in records
                        if r["value"]["kind"] == "exit"
                    )
                    == 0
                )
                args.output.write_text(
                    json.dumps(
                        {
                            "kernel_sha256": hashlib.sha256(
                                args.kernel.read_bytes()
                            ).hexdigest(),
                            "device_sha256": hashlib.sha256(
                                args.device.read_bytes()
                            ).hexdigest(),
                            "host_elapsed_sec": time.monotonic() - started,
                            "queued_world_time_ns": queued.world_time_ns,
                            "virtual_ns": calendar.now_ns,
                            "messages": dict(calendar.messages),
                            "world_events": world.events,
                            "records": records,
                            "cases": rows,
                            "assertions_passed": True,
                            "scope": "Isolated real kernel and virtio process queues; no Task or Trial.",
                        },
                        indent=2,
                    )
                    + "\n"
                )
        except BaseException as exc:
            error = exc
        finally:
            args.output.with_suffix(".calendar.json").write_text(
                json.dumps(
                    {
                        "trace": list(calendar.trace),
                        "now_ns": calendar.now_ns,
                        "operations": {
                            k: v.value for k, v in calendar._operations.items()
                        },
                        "failure": repr(calendar._failure),
                        "records": records,
                        "participants": [
                            {
                                "identity": p.identity,
                                "waiting": p.waiting,
                                "flags": p.wait_flags,
                                "requested_ns": p.requested_ns,
                                "outstanding": list(p.outstanding),
                            }
                            for p in calendar._participants
                        ],
                    },
                    indent=2,
                )
            )
            control._closing = True
            for process in (guest, device):
                if process and process.returncode is None:
                    os.killpg(process.pid, signal.SIGKILL)
            for task, suffix in ((guest_log, ".log"), (device_log, ".device.log")):
                if task:
                    data, _ = await task
                    args.output.with_suffix(suffix).write_bytes(data)
            if channel:
                await channel.close()
            if clock:
                await clock.close()
            for task in tuple(clients):
                task.cancel()
            await asyncio.gather(*tuple(clients), return_exceptions=True)
            await control.close()
            server.close()
            await server.wait_closed()
        if error:
            raise error
        print(args.output.read_text())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--device", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=30)
    asyncio.run(run(parser.parse_args()))
