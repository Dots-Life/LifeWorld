"""Exercise runtime and procfs boundaries inside one disposable native guest."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import time

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest, PreparedGuest

EPOCH_NS = 1794186000000000000


CHECK = r"""
import json,os,pathlib,subprocess,sys
control=int(sys.argv[1])
client=pathlib.Path('/usr/local/lib/desktop-helpers/clients/persistent_runtime_client.mjs')
def readable(path):
    try:
        with open(path,'rb') as stream: stream.read(1)
        return True
    except (PermissionError,FileNotFoundError): return False
child=subprocess.Popen(['/usr/bin/sleep','60'])
try:
    group=pathlib.Path('/proc/self/cgroup').read_text().strip()
    long=pathlib.Path('/home/user/Documents')
    if group=='0::/user.slice/user-1000.slice': long=long/('a'*120)/('b'*120)/('c'*80)
    long.mkdir(parents=True,exist_ok=True)
    ordinary=long/'document.txt';ordinary.write_text('ordinary document')
    report={
        'uid':os.getuid(),
        'cgroup':group,
        'client_readable':readable(client),
        'client_via_proc_root':readable('/proc/self/root'+str(client)),
        'control_enumerated':str(control) in os.listdir('/proc'),
        'root_enumerated':'1' in os.listdir('/proc'),
        'control_paths':{name:readable(f'/proc/{control}/{name}') for name in ('status','stat','cmdline','environ')},
        'root_status':readable('/proc/1/status'),
        'self_status':readable('/proc/self/status'),
        'ordinary_app_status':readable(f'/proc/{child.pid}/status'),
        'ordinary_long_path':ordinary.read_text()=='ordinary document',
    }
    try:
        report['boot_arguments_expose_runtime']='time-travel' in pathlib.Path('/proc/cmdline').read_text()
    except PermissionError:
        report['boot_arguments_expose_runtime']=False
    print(json.dumps(report),flush=True)
finally:
    child.terminate();child.wait()
"""


def primary_program():
    return r"""
import json,os,pathlib,subprocess,sys
check=pathlib.Path('/home/user/Documents/visibility-check.py')
check.write_text(CHECK)
print(json.dumps({'ready':True,'pid':os.getpid()}),flush=True)
assert sys.stdin.readline()=='GO\n'
client=pathlib.Path('/usr/local/lib/desktop-helpers/clients/persistent_runtime_client.mjs')
assert client.read_bytes()
command=f'/usr/bin/python3 {check} {os.getpid()}'
shell=subprocess.run(['/bin/bash','-c',command],capture_output=True,text=True,check=True)
background=subprocess.run(['/bin/bash','-c',command+' & wait'],capture_output=True,text=True,check=True)
cron=subprocess.run(['/usr/bin/crontab','-'],input=f'* * * * * {command} > /home/user/Documents/visibility-cron.json\n',capture_output=True,text=True)
print(json.dumps({'primary_client_readable':True,'shell':json.loads(shell.stdout),'background_child':json.loads(background.stdout),'cron_installed':cron.returncode==0,'cron_error':cron.stderr}),flush=True)
assert sys.stdin.readline()=='FINISH\n'
subprocess.run(['/usr/bin/crontab','-r'],check=True)
""".replace("check.write_text(CHECK)", "check.write_text(" + repr(CHECK) + ")")


class Lines:
    def __init__(self, process):
        self.process = process
        self.pending = bytearray()

    async def next(self):
        while b"\n" not in self.pending:
            chunk = await self.process.receive()
            if getattr(chunk, "kind", None) == "exit" or chunk.eof:
                raise RuntimeError(f"probe exited before its receipt: {self.pending!r}")
            self.pending.extend(chunk.data)
            async with self.process.clock.operation(f"visibility:read:{chunk.receipt}"):
                await self.process.acknowledge(chunk.receipt)
        line, _, tail = self.pending.partition(b"\n")
        self.pending[:] = tail
        return json.loads(line)


async def collect(process):
    output = bytearray()
    while True:
        chunk = await process.receive()
        if getattr(chunk, "kind", None) == "exit":
            break
        output.extend(chunk.data)
        async with process.clock.operation(f"visibility:collect:{chunk.receipt}"):
            await process.acknowledge(chunk.receipt)
        if chunk.eof:
            await process.wait_exit()
            break
    receipt = await process.close()
    if receipt.returncode:
        raise RuntimeError(f"probe failed ({receipt.returncode}): {output.decode()}")
    return json.loads(output) if output.strip() else None


def verify(row):
    assert row["uid"] == 1000, row
    assert not row["client_readable"] and not row["client_via_proc_root"], row
    assert not row["control_enumerated"] and not row["root_enumerated"], row
    assert not any(row["control_paths"].values()) and not row["root_status"], row
    assert row["self_status"] and row["ordinary_app_status"], row
    assert row["ordinary_long_path"], row
    assert not row["boot_arguments_expose_runtime"], row


async def run(args):
    assets = {}
    for name in ("kernel", "rootfs", "process_device", "network_device"):
        path = getattr(args, name)
        with path.open("rb") as stream:
            assets[name] = Artifact(
                path, hashlib.file_digest(stream, "sha256").hexdigest()
            )
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    prepared = await PreparedGuest.prepare(work / "runtime", **assets)

    async def settle(cut, minimum):
        return cut

    async def next_event():
        return None

    calendar = Calendar(
        EPOCH_NS,
        settle,
        next_event,
        participant_roles={1: "kernel", 2: "device", 3: "device"},
        world_resolution_ns=1_000_000_000,
    )
    guest = NativeGuest(prepared, calendar)
    started = time.monotonic()
    result = {"artifacts": {name: item.sha256 for name, item in assets.items()}}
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
            primary = await guest.open_native_process(
                ["/usr/bin/python3", "-u", "-c", primary_program()],
                {},
                "/home/user",
                episode_primary=True,
                log_dir=work / "primary",
            )
            lines = Lines(primary)
            ready = await lines.next()
            async with primary.clock.operation("visibility:initial-input"):
                receipt = await primary.send(b"GO\n")
                await guest.complete_bootstrap(receipt)
            result.update(await lines.next())
            pid = ready["pid"]
            desktop = await guest.open_native_process(
                [
                    "/usr/bin/python3",
                    "/home/user/Documents/visibility-check.py",
                    str(pid),
                ],
                {},
                "/home/user",
                unrestricted_work=True,
                log_dir=work / "desktop",
            )
            result["desktop"] = await collect(desktop)
            waiter = await guest.open_native_process(
                [
                    "/usr/bin/python3",
                    "-u",
                    "-c",
                    "import pathlib,time; p=pathlib.Path('/home/user/Documents/visibility-cron.json'); "
                    "exec('while not p.exists() or not p.stat().st_size: time.sleep(2)'); print(p.read_text())",
                ],
                {},
                "/home/user",
                log_dir=work / "cron-wait",
            )
            result["cron"] = await collect(waiter)
            async with primary.clock.operation("visibility:finish"):
                await primary.send(b"FINISH\n")
            await collect(primary)
            assert result["primary_client_readable"] and result["cron_installed"], (
                result
            )
            for name in ("shell", "background_child", "desktop", "cron"):
                verify(result[name])
            assert result["desktop"]["cgroup"] == "0::/user.slice/user-1000.slice"
            # Cron invokes the setuid shell, which moves its job to work_cli.
            assert result["cron"]["cgroup"].endswith(("/background", "/work_cli"))
            result["assertions_passed"] = True
    finally:
        result["host_elapsed_sec"] = time.monotonic() - started
        try:
            args.output.write_text(json.dumps(result, indent=2) + "\n")
        finally:
            await guest.close()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "kernel",
        "rootfs",
        "process-device",
        "network-device",
        "work",
        "output",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=300)
    asyncio.run(run(parser.parse_args()))
