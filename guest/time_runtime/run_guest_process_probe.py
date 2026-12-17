"""Explicit rootfs/COW/provider fixture; never launches a platform Trial."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path

from run_probe import EPOCH_NS
from world_calendar import WorldCalendar

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest, PreparedGuest


async def run(args):
    with nullcontext(tempfile.mkdtemp(prefix="lw-native-guest-fixture-")) as temporary:
        work = Path(temporary)
        assets = {
            name: Artifact(
                getattr(args, name),
                hashlib.sha256(getattr(args, name).read_bytes()).hexdigest(),
            )
            for name in ("kernel", "process_device", "network_device")
        }
        assets["rootfs"] = Artifact(args.rootfs, args.rootfs_sha256)
        prepared = await PreparedGuest.prepare(work / "runtime", **assets)
        world = WorldCalendar(EPOCH_NS)
        calendar = Calendar(
            EPOCH_NS,
            world.settle,
            world.next_event,
            participant_roles={1: "kernel", 2: "device", 3: "device"},
            world_resolution_ns=1_000_000_000,
        )
        guest = NativeGuest(prepared, calendar)
        chunks = []
        started = time.monotonic()
        try:
            async with asyncio.timeout(args.timeout):
                await guest.start()
                await guest.processes.request(
                    "configure",
                    {
                        "gateway": "192.168.254.1",
                        "domains": ["office.example.cn"],
                        "cli_apps": {},
                        "clients": [],
                        "native_software": [],
                        "product_shell_access": False,
                        "lifecycle": "evaluation",
                    },
                )
                auxiliary = await guest.open_native_process(
                    ["/bin/true"], {}, "/home/user"
                )
                ordinary_exit = await auxiliary.wait_exit()
                await auxiliary.close()
                assert ordinary_exit.finalization_world_time_ns is None
                process = await guest.open_native_process(
                    [
                        "/usr/bin/python3",
                        "-u",
                        "-c",
                        """import errno,json,os,pathlib,socket,subprocess,sys,time
hosts=pathlib.Path('/etc/hosts').read_text()
assert 'office.example.cn' not in hosts and 'models.local' not in hosts
assert subprocess.run(['/usr/bin/getent','hosts','models.local'],capture_output=True).returncode != 0
try:
 open('/etc/app-connector/hosts','rb').read()
 raise AssertionError('work process read the product catalogue')
except PermissionError:
 pass
try:
 os.listdir('/var/lib/chromium/profile')
 raise AssertionError('work process listed the browser profile')
except PermissionError:
 pass
try:
 socket.create_connection(('192.168.254.1',80),timeout=.2)
 raise AssertionError('work process connected to the product gateway')
except OSError as error:
 assert error.errno in (errno.ENETUNREACH,errno.EACCES)
print(json.dumps({'uid':os.getuid(),'cmdline':open('/proc/cmdline').read().strip(),'hosts':hosts}),flush=True)
assert sys.stdin.readline()=='GO\\n'

single_start=time.monotonic_ns()
time.sleep(600)
single_ns=time.monotonic_ns()-single_start

marker=pathlib.Path('/tmp/lw-loop-release')
marker.unlink(missing_ok=True)
producer=subprocess.Popen(['/bin/sh','-c','sleep 600; printf ready > /tmp/lw-loop-release'])
loop_start=time.monotonic_ns()
subprocess.run(['/bin/sh','-c','while [ ! -f /tmp/lw-loop-release ]; do sleep 300; done'])
loop_ns=time.monotonic_ns()-loop_start
assert producer.wait()==0 and marker.read_text()=='ready'

read_fd,write_fd=os.pipe()
listener=subprocess.Popen(
    ['/bin/sh','-c',f'for i in $(seq 1 6); do sleep 120; done; printf done >&{write_fd}'],
    pass_fds=(write_fd,),
)
os.close(write_fd)
listener_start=time.monotonic_ns()
assert os.read(read_fd,4)==b'done'
os.close(read_fd)
listener_ns=time.monotonic_ns()-listener_start
assert listener.wait()==0

cron_marker=pathlib.Path('/home/user/cron-fired')
cron_marker.unlink(missing_ok=True)
subprocess.run(
    ['/usr/bin/crontab','-'],
    input=b'* * * * * echo cron-fired > /home/user/cron-fired\\n',
    check=True,
)
cron_start=time.monotonic_ns()
time.sleep(180)
cron_ns=time.monotonic_ns()-cron_start
assert cron_marker.is_file() and cron_marker.read_text().strip()=='cron-fired'
subprocess.run(['/usr/bin/crontab','-r'],check=True)

print(json.dumps({
    'single_sleep_ns':single_ns,
    'watched_loop_ns':loop_ns,
    'background_listener_ns':listener_ns,
    'cron_wait_ns':cron_ns,
    'host_wall_ns':time.time_ns(),
}),flush=True)
""",
                    ],
                    {},
                    "/home/user",
                    log_dir=work / "streams",
                    episode_primary=True,
                )
                first = await process.receive()
                chunks.append(first)
                async with process.clock.operation("fixture:initial-read"):
                    await process.acknowledge(first.receipt)
                    initial = await process.send(b"GO\n")
                    await guest.complete_bootstrap(initial)
                while True:
                    chunk = await process.receive()
                    if getattr(chunk, "kind", None) == "exit":
                        break
                    chunks.append(chunk)
                    async with process.clock.operation(
                        "fixture:read:" + str(chunk.receipt)
                    ):
                        await process.acknowledge(chunk.receipt)
                    if chunk.eof:
                        await process.wait_exit()
                        break
                exit_receipt = await process.close()
                frozen = calendar.now_ns
                await asyncio.sleep(0.15)  # Real host observation of the stopped guest.
                assert calendar.now_ns == frozen, (
                    "background desktop/timer moved the terminal cut"
                )
                assert exit_receipt.finalization_world_time_ns == EPOCH_NS + frozen
                rows = [
                    json.loads(line)
                    for line in b"".join(c.data for c in chunks).splitlines()
                ]
                assert rows[0]["uid"] == 1000
                assert (
                    "time-travel" not in rows[0]["cmdline"]
                    and str(work) not in rows[0]["cmdline"]
                )
                assert 600_000_000_000 <= rows[1]["single_sleep_ns"] < 601_000_000_000
                assert 600_000_000_000 <= rows[1]["watched_loop_ns"] < 901_000_000_000
                assert (
                    720_000_000_000
                    <= rows[1]["background_listener_ns"]
                    < 721_000_000_000
                )
                assert 180_000_000_000 <= rows[1]["cron_wait_ns"] < 190_000_000_000
                assert time.monotonic() - started < args.timeout - 1
                assert exit_receipt.returncode == 0
                args.output.write_text(
                    json.dumps(
                        {
                            "artifacts": {
                                name: value.sha256 for name, value in assets.items()
                            },
                            "host_elapsed_sec": time.monotonic() - started,
                            "handoff": guest.handoff,
                            "world_events": world.events,
                            "finalization_world_time_ns": exit_receipt.finalization_world_time_ns,
                            "root_exit_world_time_ns": exit_receipt.world_time_ns,
                            "cases": rows,
                            "messages": dict(calendar.messages),
                            "grant_sources": dict(calendar.grant_sources),
                            "grant_delta_bins": dict(calendar.grant_delta_bins),
                            "assertions_passed": True,
                            "scope": "Explicit native rootfs/COW/provider fixture; no Trial and no production network acceptance.",
                        },
                        indent=2,
                    )
                    + "\n"
                )
        finally:
            print(json.dumps({"retained_fixture_directory": str(work)}))
            args.output.with_suffix(".calendar.json").write_text(
                json.dumps(
                    {
                        "now_ns": calendar.now_ns,
                        "trace": list(calendar.trace),
                        "operations": {
                            k: v.value for k, v in calendar._operations.items()
                        },
                        "failure": repr(calendar._failure),
                        "handoff": guest.handoff,
                        "grant_sources": dict(calendar.grant_sources),
                        "grant_delta_bins": dict(calendar.grant_delta_bins),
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
            await guest.close()
            for name in ("kernel", "process", "network"):
                source = prepared.directory / f"{name}.log"
                if source.exists():
                    args.output.with_suffix(f".{name}.log").write_bytes(
                        source.read_bytes()
                    )
            for name in ("stdout.jsonl", "stderr.txt", "stdout.timing.jsonl"):
                source = work / "streams" / name
                if source.exists():
                    args.output.with_suffix("." + name).write_bytes(source.read_bytes())
        print(args.output.read_text())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("kernel", "rootfs", "process-device", "network-device", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--rootfs-sha256", required=True)
    parser.add_argument("--timeout", type=float, default=60)
    asyncio.run(run(parser.parse_args()))
