"""Explicit native shell credential and execution-lane probe."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import time

from run_probe import EPOCH_NS
from world_calendar import WorldCalendar

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest, PreparedGuest


PROGRAM = r"""
import base64,json,os,pathlib,subprocess,sys
print('READY',flush=True)
assert sys.stdin.readline()=='GO\n'
environment={
    **os.environ,
    'ANTHROPIC_API_KEY':'credential-sentinel',
    'DESKTOP_MODEL_API_KEY':'credential-sentinel',
    'LIFEWORLD_ACTOR_LLM_API_KEY':'credential-sentinel',
    'LIFEWORLD_MODEL_API_KEY':'credential-sentinel',
    'NEX_API_KEY':'credential-sentinel',
    'OPENAI_API_KEY':'credential-sentinel',
    'SAFE_VALUE':'visible',
}
probe=r'''
import json,os,pathlib,socket,subprocess,sys
parent=os.getppid()
grandparent=int(pathlib.Path(f'/proc/{parent}/stat').read_text().rsplit(')',1)[1].split()[1])
try:
    parent_bytes=pathlib.Path(f'/proc/{grandparent}/environ').read_bytes()
    parent_error=''
except OSError as error:
    parent_bytes=b''
    parent_error=f'{error.errno}:{error.strerror}'
try:
    socket.create_connection(('192.168.254.1',8000),timeout=.5)
    connect='unexpected-success'
except OSError as error:
    connect=f'{error.errno}:{error.strerror}'
print(json.dumps({
    'uid':os.getuid(),
    'cgroup':pathlib.Path('/proc/self/cgroup').read_text().strip(),
    'safe':os.environ.get('SAFE_VALUE'),
    'credentials':{name:os.environ.get(name) for name in (
        'ANTHROPIC_API_KEY','DESKTOP_MODEL_API_KEY',
        'LIFEWORLD_ACTOR_LLM_API_KEY','LIFEWORLD_MODEL_API_KEY',
        'NEX_API_KEY','OPENAI_API_KEY')},
    'parent_error':parent_error,
    'parent_leak':b'credential-sentinel' in parent_bytes,
    'model_connect':connect,
},ensure_ascii=False))
'''
encoded=base64.b64encode(probe.encode()).decode()
bash=subprocess.run(
    ['/bin/bash','-c',f"/usr/bin/python3 -c \"import base64;exec(base64.b64decode('{encoded}'))\""],
    env=environment,
    capture_output=True,
    text=True,
)
shell=subprocess.run(['/bin/sh','-c','printf "%s" "$SAFE_VALUE"'],env=environment,capture_output=True,text=True)
try:
    bash_payload=json.loads(bash.stdout)
except json.JSONDecodeError:
    bash_payload={
        'parse_error':'invalid JSON',
        'stdout':bash.stdout,
        'stderr':bash.stderr,
        'returncode':bash.returncode,
    }
try:
    subprocess.run(
        ['/usr/local/lib/desktop-helpers/shells/bash','-c','true'],
        env=environment,
        capture_output=True,
    )
    direct_blocked=False
except PermissionError:
    direct_blocked=True
print(json.dumps({
    'bash':bash_payload,
    'bash_stderr':bash.stderr,
    'bash_rc':bash.returncode,
    'sh_stdout':shell.stdout,
    'sh_rc':shell.returncode,
    'direct_shell_blocked':direct_blocked,
},ensure_ascii=False),flush=True)
"""


async def run(args):
    assets = {
        name: Artifact(
            getattr(args, name),
            hashlib.sha256(getattr(args, name).read_bytes()).hexdigest(),
        )
        for name in ("kernel", "process_device", "network_device")
    }
    assets["rootfs"] = Artifact(args.rootfs, args.rootfs_sha256)
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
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
            controller = await guest.open_native_process(
                ["/bin/sh", "-c", "cat /proc/self/cgroup"],
                {},
                "/home/user",
                unrestricted_work=True,
            )
            controller_chunks = []
            while True:
                chunk = await controller.receive()
                if getattr(chunk, "kind", None) == "exit":
                    break
                controller_chunks.append(chunk.data)
                async with controller.clock.operation(
                    "shell:controller:" + str(chunk.receipt)
                ):
                    await controller.acknowledge(chunk.receipt)
            await controller.wait_exit()
            controller_exit = await controller.close()
            controller_cgroup = b"".join(controller_chunks).decode().strip()
            assert controller_exit.returncode == 0
            assert controller_cgroup == "0::/user.slice/user-1000.slice"
            process = await guest.open_native_process(
                ["/usr/bin/python3", "-u", "-c", PROGRAM],
                {"DESKTOP_MODEL_API_KEY": "credential-sentinel"},
                "/home/user",
                log_dir=work / "streams",
                episode_primary=True,
            )
            ready = bytearray()
            while b"\n" not in ready:
                chunk = await process.receive()
                assert getattr(chunk, "kind", None) != "exit" and not chunk.eof
                ready.extend(chunk.data)
                async with process.clock.operation(
                    "shell:ready:" + str(chunk.receipt)
                ):
                    await process.acknowledge(chunk.receipt)
            if bytes(ready) != b"READY\n":
                raise AssertionError(bytes(ready))
            async with process.clock.operation("shell:initial-input"):
                initial = await process.send(b"GO\n")
                await guest.complete_bootstrap(initial)
            chunks = []
            while True:
                chunk = await process.receive()
                if getattr(chunk, "kind", None) == "exit":
                    break
                chunks.append(chunk)
                async with process.clock.operation("shell:read:" + str(chunk.receipt)):
                    await process.acknowledge(chunk.receipt)
                if chunk.eof:
                    await process.wait_exit()
                    break
            exit_receipt = await process.close()
            payload = json.loads(b"".join(chunk.data for chunk in chunks))
            bash = payload["bash"]
            assert exit_receipt.returncode == 0, payload
            assert bash["uid"] == 1000
            assert bash["cgroup"].endswith("/user-1000.slice/vte-spawn-1.scope")
            assert bash["safe"] == "visible"
            assert all(value is None for value in bash["credentials"].values())
            assert bash["parent_error"]
            assert bash["parent_leak"] is False
            assert bash["model_connect"].split(":", 1)[0] in {"101", "13"}
            assert payload["sh_stdout"] == "visible"
            assert payload["direct_shell_blocked"] is True
            result = {
                "artifacts": {
                    name: artifact.sha256 for name, artifact in assets.items()
                },
                "host_elapsed_sec": time.monotonic() - started,
                "payload": payload,
                "controller_cgroup": controller_cgroup,
                "assertions_passed": True,
            }
            args.output.write_text(json.dumps(result, indent=2) + "\n")
            print(json.dumps(result, indent=2))
    finally:
        print(json.dumps({"retained_fixture_directory": str(work)}), flush=True)
        await guest.close()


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
    parser.add_argument("--rootfs-sha256", required=True)
    parser.add_argument("--timeout", type=float, default=300)
    asyncio.run(run(parser.parse_args()))
