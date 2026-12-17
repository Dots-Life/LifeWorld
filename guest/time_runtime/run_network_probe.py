"""Real guest TCP reads of World state through a time-aware UML device.

An explicit experiment: HTTP connections close per response. Persistent/TLS/
streaming/desktop and network isolation are not established by this probe.
"""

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
from uuid import uuid4

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.control import ControlServer
from run_probe import EPOCH_NS, build_image
from world_calendar import WorldCalendar


async def run(args):
    with tempfile.TemporaryDirectory(prefix="lw-uml-net-") as temporary:
        work = Path(temporary)
        world = WorldCalendar(EPOCH_NS)
        calendar = Calendar(
            EPOCH_NS,
            world.settle,
            world.next_event,
            participant_roles={1: "kernel", 2: "device"},
            world_resolution_ns=1_000_000_000,
        )
        control = ControlServer(
            calendar, work / "private-control" / "control.sock", owner_uid=os.getuid()
        )
        await control.start()
        error = asyncio.get_running_loop().create_future()
        clients = set()

        async def connected(reader, writer):
            task = asyncio.current_task()
            clients.add(task)
            try:
                await calendar.serve(reader, writer)
            except Exception as exc:
                if not error.done():
                    error.set_result(exc)
            finally:
                clients.discard(task)

        async def http(reader, writer):
            index = 0
            connection_id = uuid4().hex
            try:
                while True:
                    try:
                        request = await reader.readuntil(b"\r\n\r\n")
                    except asyncio.IncompleteReadError:
                        return
                    index += 1
                    # This is the actual request executor, not a traffic observer.
                    async with calendar.operation(f"fixture-http:{connection_id}:{index}"):
                        if request.startswith(b"GET /mail "):

                            def read():
                                with world.coordinator.lifecycle("probe_mail_http"):
                                    return {
                                        "world_sec": world.world.clock.seconds(),
                                        "messages": world.inbox(),
                                    }

                            payload = await asyncio.to_thread(read)
                            keepalive = False
                        elif request.startswith(b"GET /compute "):
                            started_compute = time.monotonic_ns()
                            # Actual host computation verifies budget separation;
                            # no artificial network latency is introduced.
                            value = await asyncio.to_thread(
                                hashlib.pbkdf2_hmac,
                                "sha256",
                                b"fixture",
                                b"native-operation",
                                400_000,
                            )
                            payload = {
                                "result": value.hex(),
                                "host_compute_ns": time.monotonic_ns()
                                - started_compute,
                            }
                            keepalive = True
                        else:
                            raise ValueError("unexpected fixture request")
                        body = json.dumps(payload).encode()
                        writer.write(
                            b"HTTP/1.1 200 OK\r\nConnection: "
                            + (b"keep-alive" if keepalive else b"close")
                            + b"\r\nContent-Type: application/json\r\nContent-Length: "
                            + str(len(body)).encode()
                            + b"\r\n\r\n"
                            + body
                        )
                        await writer.drain()
                    if not keepalive:
                        return
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_unix_server(
            connected, path=str(work / "calendar.sock")
        )
        http_server = await asyncio.start_server(http, "127.0.0.1", 0)
        port = http_server.sockets[0].getsockname()[1]
        udp_tasks = set()

        class Echo(asyncio.DatagramProtocol):
            sequence = 0

            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, address):
                self.sequence += 1
                operation = calendar.operation(f"fixture-udp:{self.sequence}")

                async def reply():
                    async with operation:
                        self.transport.sendto(data, address)

                task = asyncio.create_task(reply())
                udp_tasks.add(task)
                task.add_done_callback(udp_tasks.discard)

        udp_transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            Echo, local_addr=("127.0.0.1", port)
        )
        root = work / "root"
        root.mkdir()
        image = work / "initramfs.cpio"
        build_image(root, image, cpu_check=True)
        (root / "bin/ip").symlink_to("busybox")
        (root / "network.py").write_text(
            Path(__file__).with_name("network_waits.py").read_text()
        )
        (root / "init").write_text(f"""#!/bin/sh
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
ip link set lo up
ip link set eth0 up
ip addr add 192.168.1.42/24 dev eth0
ip route add default via 192.168.1.1
/usr/bin/python3.10 /network.py {port} {args.scenario}
rc=$?
echo NETWORK_EXIT=$rc
poweroff -f
""")
        listing = subprocess.check_output(["find", ".", "-print0"], cwd=root)
        with image.open("wb") as out:
            subprocess.run(
                ["cpio", "--null", "--create", "--format=newc", "--owner=0:0"],
                cwd=root,
                input=listing,
                stdout=out,
                stderr=subprocess.PIPE,
                check=True,
            )
        device = await asyncio.create_subprocess_exec(
            str(args.device),
            str(work / "calendar.sock"),
            str(work / "vhost.sock"),
            str(control.path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        device_log = asyncio.create_task(device.communicate())
        started = time.monotonic()
        while not (work / "vhost.sock").exists():
            if device_log.done() or time.monotonic() - started > 5:
                if device.returncode is None:
                    os.killpg(device.pid, signal.SIGKILL)
                dev_output, _ = await device_log
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.with_suffix(".device.log").write_bytes(dev_output)
                http_server.close()
                udp_transport.close()
                await http_server.wait_closed()
                server.close()
                await server.wait_closed()
                await calendar.close()
                raise RuntimeError(
                    "network device failed to start: "
                    + dev_output.decode(errors="replace")
                )
            await asyncio.sleep(0.01)
        command = [
            str(args.kernel),
            f"initrd={image}",
            "mem=512M",
            "con0=fd:0,fd:1",
            "con=none",
            "ssl=none",
            "root=/dev/ram0",
            "rdinit=/init",
            f"time-travel=ext-cpu:1:{work}/calendar.sock",
            f"virtio_uml.device={work}/vhost.sock:1",
            "umid=net-probe",
            f"uml_dir={work}/uml",
        ]
        guest = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "TMPDIR": str(work)},
            start_new_session=True,
        )
        guest_log = asyncio.create_task(guest.communicate())
        failed = None
        try:
            done, _ = await asyncio.wait(
                (guest_log, error),
                timeout=args.timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if error in done:
                raise error.result()
            if guest_log not in done:
                raise TimeoutError("guest network probe exceeded host deadline")
        except BaseException as exc:
            failed = exc
        finally:
            diagnostic = {
                "trace": list(calendar.trace),
                "now_ns": calendar.now_ns,
                "messages": dict(calendar.messages),
                "host_operations": {
                    key: value.value for key, value in calendar._operations.items()
                },
                "failure": repr(calendar._failure),
                "participants": [
                    {
                        "identity": peer.identity,
                        "waiting": peer.waiting,
                        "wait_flags": peer.wait_flags,
                        "requested_ns": peer.requested_ns,
                        "outstanding": list(peer.outstanding),
                    }
                    for peer in calendar._participants
                ],
            }
            control._closing = True  # Provider-owned shutdown, not an owner loss.
            udp_transport.close()
            for task in tuple(udp_tasks):
                task.cancel()
            await asyncio.gather(*tuple(udp_tasks), return_exceptions=True)
            for process in (guest, device):
                if process.returncode is None:
                    os.killpg(process.pid, signal.SIGKILL)
            output, _ = await guest_log
            dev_output, _ = await device_log
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.with_suffix(".calendar.json").write_text(
                json.dumps(diagnostic, indent=2)
            )
            args.output.with_suffix(".log").write_bytes(output)
            args.output.with_suffix(".device.log").write_bytes(dev_output)
            http_server.close()
            await http_server.wait_closed()
            for task in tuple(clients):
                task.cancel()
            await asyncio.gather(*tuple(clients), return_exceptions=True)
            await control.close()
            server.close()
            await server.wait_closed()
        if failed:
            raise failed
        log = output.decode(errors="replace")
        rows = [
            json.loads(line.split("NETWORK ", 1)[1])
            for line in log.splitlines()
            if "NETWORK {" in line
        ]
        assert "NETWORK_EXIT=0" in log and len(rows) == (
            3 if args.scenario == "polling" else 1
        ), "guest did not complete network assertions"
        assert calendar.barriers >= (1 if args.scenario == "mixed" else 3), (
            "native post-commit fences were not exercised"
        )
        result = {
            "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
            "device_sha256": hashlib.sha256(args.device.read_bytes()).hexdigest(),
            "host_elapsed_sec": time.monotonic() - started,
            "virtual_ns": calendar.now_ns,
            "messages": dict(calendar.messages),
            "barriers": calendar.barriers,
            "world_settlements": calendar.world_settlements,
            "unchanged_world_cuts": calendar.unchanged_world_cuts,
            "world_events": world.events,
            "cases": rows,
            "assertions_passed": True,
            "scenario": args.scenario,
            "scope": "Isolated real guest TCP/FD program and actual host work; not production acceptance.",
        }
        args.output.write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--device", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--scenario",
        choices=("polling", "sleep", "pipe", "external", "mixed"),
        default="polling",
    )
    parser.add_argument("--timeout", type=float, default=30)
    asyncio.run(run(parser.parse_args()))
