"""Exercise a real UML time participant and the desktop's kernel ABI."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from lifeworld.time_runtime.calendar import Calendar

EPOCH_NS = 1_790_000_000_000_000_000


def build_image(root: Path, image: Path, *, cpu_check: bool, busybox: Path):
    (root / "bin").mkdir(parents=True)
    for name in ("dev", "proc", "sys", "tmp"):
        (root / name).mkdir()
    shutil.copy2(busybox, root / "bin/busybox")
    for name in ("sh", "mount", "poweroff", "sleep", "date", "cat", "true"):
        (root / "bin" / name).symlink_to("busybox")

    def binary(source, target):
        destination = root / target.lstrip("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        import re

        for dependency in re.findall(
            r"(/[^ ()\n]+)", subprocess.check_output(["ldd", str(source)], text=True)
        ):
            src = Path(dependency)
            if not src.is_file():
                continue
            dst = root / str(src).lstrip("/")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    binary("/usr/bin/python3.10", "/usr/bin/python3.10")
    shutil.copytree(
        "/usr/lib/python3.10",
        root / "usr/lib/python3.10",
        ignore=shutil.ignore_patterns("__pycache__", "test", "tests", "dist-packages"),
    )
    binary(shutil.which("node"), "/usr/bin/node")
    (root / "language.py").write_text(
        'import time, json\ns=time.monotonic_ns()\nc=time.process_time_ns()\ntime.sleep(.125)\nprint("PROBE "+json.dumps({"case":"python_sleep_125ms","elapsed_ns":time.monotonic_ns()-s,"cpu_ns":time.process_time_ns()-c}),flush=True)\n'
    )
    (root / "language.js").write_text(
        'const s=process.hrtime.bigint();const c=process.cpuUsage();setTimeout(()=>{console.log("PROBE "+JSON.stringify({case:"node_setTimeout_125ms",elapsed_ns:Number(process.hrtime.bigint()-s),cpu_ns:(process.cpuUsage(c).user+process.cpuUsage(c).system)*1000}));},125);\n'
    )
    source = Path(__file__).with_name("timers.c")
    subprocess.run(
        [
            "cc",
            "-static",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            *(["-DCPU_CHECK"] if cpu_check else []),
            str(source),
            "-o",
            str(root / "timers"),
        ],
        check=True,
    )
    for name in ("io_uring_fork", "seccomp_trap"):
        subprocess.run(
            [
                "cc",
                "-static",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                str(Path(__file__).parents[1] / "native_desktop" / f"{name}.c"),
                "-o",
                str(root / name),
            ],
            check=True,
        )
    (root / "init").write_text(r"""#!/bin/sh
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
/timers
rc=$?
for test in io_uring_fork seccomp_trap; do
  if /$test; then
    echo "PROBE {\"case\":\"$test\",\"passed\":true}"
  else
    rc=1
    echo "PROBE {\"case\":\"$test\",\"passed\":false}"
  fi
done
/usr/bin/python3.10 /language.py || rc=$?
/usr/bin/node /language.js || rc=$?
/bin/sleep 0.125 || rc=$?
echo PROBE_EXIT=$rc
poweroff -f
""")
    (root / "init").chmod(0o755)
    listing = subprocess.check_output(["find", ".", "-print0"], cwd=root)
    with image.open("wb") as stream:
        subprocess.run(
            ["cpio", "--null", "--create", "--format=newc", "--owner=0:0"],
            cwd=root,
            input=listing,
            stdout=stream,
            stderr=subprocess.PIPE,
            check=True,
        )


def validate_cases(rows, *, cpu_check):
    cases = {row["case"]: row for row in rows}
    for name in ("io_uring_fork", "seccomp_trap"):
        if cases[name]["passed"] is not True:
            raise AssertionError(f"{name} kernel ABI regression failed")
    expected = {
        "concurrent_600_a": 600,
        "concurrent_600_b": 600,
        "concurrent_600_join": 600,
        "fractional_10x100ms": 1,
        "poll_250ms": 0.250,
        "local_kernel_observers_250ms": 0.250,
        "controlled_epoll_timeout_250ms": 0.250,
        "timerfd_epoll_2s": 2,
        "cancel_day_wait": 0.100,
        "python_sleep_125ms": 0.125,
        "node_setTimeout_125ms": 0.125,
        "futex_timeout_175ms": 0.175,
        "stagger_first_600s": 600,
        "stagger_join_700s": 700,
    }
    if cpu_check:
        expected["busy_cpu_alarm_100ms"] = 0.1
        expected["foreground_150ms_background_waiting"] = 0.15
        expected["foreground_then_background_600s"] = 600
    for name, seconds in expected.items():
        actual = cases[name]["elapsed_ns"] / 1e9
        if not seconds <= actual <= seconds + 0.025:
            raise AssertionError(
                f"{name} elapsed {actual}, expected {seconds} within 25ms"
            )
    # Both children request the same absolute native deadline. Their observed
    # returns may differ by a real CPU scheduling tick; the individual and join
    # bounds above prove the shared 600s cut without demanding simultaneous CPU.
    if not 0 <= cases["file_realtime"]["delta_ns"] < 25_000_000:
        raise AssertionError("filesystem timestamp differs from guest realtime")
    if (
        cpu_check
        and not 80_000_000 <= cases["busy_cpu_alarm_100ms"]["cpu_ns"] <= 120_000_000
    ):
        raise AssertionError("guest CPU clock did not account for busy work")
    if any(
        cases[name]["cpu_ns"] > 25_000_000
        for name in ("concurrent_600_a", "concurrent_600_b", "stagger_join_700s")
    ):
        raise AssertionError(
            "sleep incorrectly accrued hundreds of seconds of CPU time"
        )


async def run(args):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lw-uml-") as temporary:
        work = Path(temporary)
        root = work / "root"
        root.mkdir()
        image = work / "initramfs.cpio"
        build_image(root, image, cpu_check=args.cpu_check, busybox=args.busybox)
        from world_calendar import WorldCalendar

        world_calendar = WorldCalendar(EPOCH_NS)
        calendar = Calendar(
            EPOCH_NS,
            world_calendar.settle,
            world_calendar.next_event,
            participant_roles={1: "kernel"},
            world_resolution_ns=1_000_000_000,
        )
        clients = set()
        failure = asyncio.get_running_loop().create_future()

        async def connected(reader, writer):
            task = asyncio.current_task()
            clients.add(task)
            try:
                await calendar.serve(reader, writer)
            except Exception as error:
                if not failure.done():
                    failure.set_result(error)
            finally:
                clients.remove(task)

        socket_path = work / "calendar.sock"
        server = await asyncio.start_unix_server(connected, path=str(socket_path))
        command = [
            str(args.kernel),
            f"initrd={image}",
            "mem=512M",
            "con0=fd:0,fd:1",
            "con=none",
            "ssl=none",
            "root=/dev/ram0",
            "rdinit=/init",
            f"time-travel={args.mode}:1:{socket_path}",
            "umid=probe",
            f"uml_dir={work}/uml",
        ]
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "TMPDIR": str(work)},
            start_new_session=True,
        )
        communication = asyncio.create_task(process.communicate())
        try:
            done, _ = await asyncio.wait(
                (communication, failure),
                timeout=args.timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if failure in done:
                raise failure.result()
            if communication not in done:
                raise TimeoutError("guest exceeded real host experiment deadline")
            output, _ = communication.result()
            log = output.decode(errors="replace")
            args.output.with_suffix(".log").write_text(log)
            rows = [
                json.loads(line.split("PROBE ", 1)[1])
                for line in log.splitlines()
                if "PROBE {" in line
            ]
            result = {
                "kernel": str(args.kernel),
                "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
                "host_elapsed_sec": time.monotonic() - started,
                "calendar_ns": calendar.now_ns,
                "messages": dict(calendar.messages),
                "grants": calendar.grants,
                "world_settlements": calendar.world_settlements,
                "unchanged_world_cuts": calendar.unchanged_world_cuts,
                "world_events": world_calendar.events,
                "cases": rows,
                "exit_code": process.returncode,
                "guest_success": "PROBE_EXIT=0" in log and "PROBE_DONE" in log,
                "scope": "Explicit isolated UML experiment; no platform Trial or production time switch.",
            }
            validate_cases(rows, cpu_check=args.cpu_check)
            result["numeric_assertions_passed"] = True
            args.output.write_text(json.dumps(result, indent=2) + "\n")
            print(json.dumps(result, indent=2))
            if not result["guest_success"]:
                raise RuntimeError(
                    "guest experiment did not finish successfully; inspect log"
                )
        except BaseException:
            if process.returncode is None:
                import signal

                os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
            if not communication.done():
                output, _ = await communication
                args.output.with_suffix(".log").write_text(
                    output.decode(errors="replace")
                )
            raise
        finally:
            if process.returncode is None:
                import signal

                os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
            communication.cancel()
            await asyncio.gather(communication, return_exceptions=True)
            for task in tuple(clients):
                task.cancel()
            await asyncio.gather(*tuple(clients), return_exceptions=True)
            await calendar.close()
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--busybox", type=Path, default=Path("/bin/busybox"))
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--mode", choices=("ext-cpu",), default="ext-cpu")
    parser.add_argument("--cpu-check", action="store_true")
    asyncio.run(run(parser.parse_args()))
