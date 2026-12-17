"""Reproducible, explicitly invoked UML kernel experiment build."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path


def build(destination: Path, jobs: int, manifest_name: str = "kernel-source.json"):
    source_dir = Path(__file__).resolve().parent
    manifest = json.loads((source_dir / manifest_name).read_text())
    destination.mkdir(parents=True, exist_ok=True)
    archive = destination / ("linux-" + manifest["version"] + ".tar.xz")
    if not archive.exists():
        with urllib.request.urlopen(manifest["url"], timeout=60) as response:
            archive.write_bytes(response.read())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != manifest["sha256"]:
        raise ValueError("kernel archive differs from the pinned source digest")
    root = destination / ("linux-" + manifest["version"])
    # Existing build trees may contain arbitrary patches/configuration. A build
    # starts in a new directory; interrupted builds are not silently reused.
    if root.exists():
        raise ValueError("build destination already contains a source tree")
    with tarfile.open(archive) as source:
        source.extractall(destination, filter="data")
    env = {
        **os.environ,
        # v3.6 F-11: `uname -a` inside the guest reads like an ordinary Ubuntu
        # desktop kernel rather than a hand-built one stamped with our build day.
        "KBUILD_BUILD_USER": "buildd",
        "KBUILD_BUILD_HOST": "lcy02-amd64-033",
        "KBUILD_BUILD_TIMESTAMP": "Tue Aug 12 14:21:39 UTC 2025",
        "KBUILD_BUILD_VERSION": "29~22.04.1-Ubuntu SMP PREEMPT_DYNAMIC",
    }

    def run(*args):
        subprocess.run(args, cwd=root, env=env, check=True)

    for patch in manifest["patches"]:
        if patch == "linux-6.16-cpu-slice-settle.patch":
            # Keep the exact pre-patch source as the counterexample baseline.
            (destination / "time.c.before-cpu-slice-settle").write_bytes(
                (root / "arch/um/kernel/time.c").read_bytes()
            )
        run("patch", "-p1", "--batch", "--forward", "-i", str(source_dir / patch))
    run(
        sys.executable,
        str(source_dir / "check_passive_deadlines.py"),
        "--select",
        str(root / "fs/select.c"),
        "--eventpoll",
        str(root / "fs/eventpoll.c"),
        "--timerfd",
        str(root / "fs/timerfd.c"),
    )
    for probe, path in (
        ("check_alarm_source.py", "arch/um/os-Linux/signal.c"),
        ("check_propagate_atomic.py", "arch/um/kernel/time.c"),
        ("check_controlled_gateway.py", "arch/um/kernel/time.c"),
        ("check_external_irq_poll.py", "arch/um/os-Linux/file.c"),
        ("check_event_queue.py", "arch/um/kernel/time.c"),
    ):
        run(sys.executable, str(source_dir / probe), "--source", str(root / path))
    run(
        sys.executable,
        str(source_dir / "check_current_cut.py"),
        "--source",
        str(root / "arch/um/kernel/time.c"),
        "--futex",
        str(root / "kernel/futex/core.c"),
    )
    run(
        sys.executable,
        str(source_dir / "check_work_network_boundary.py"),
        "--time-source",
        str(root / "arch/um/kernel/time.c"),
        "--inet",
        str(root / "net/ipv4/af_inet.c"),
        "--open",
        str(root / "fs/open.c"),
        "--namei",
        str(root / "fs/namei.c"),
    )
    run(
        sys.executable,
        str(source_dir / "check_wait_diagnostics.py"),
        "--root",
        str(root),
    )
    run(
        sys.executable,
        str(source_dir / "check_guest_control_visibility.py"),
        "--root",
        str(root),
    )
    if "linux-6.16-cpu-slice-settle.patch" in manifest["patches"]:
        run(
            sys.executable,
            str(source_dir / "check_cpu_slice_settle.py"),
            str(destination / "time.c.before-cpu-slice-settle"),
            str(root / "arch/um/kernel/time.c"),
        )
    run("make", "ARCH=um", "defconfig")
    for key, flag in (("enabled", "--enable"), ("disabled", "--disable")):
        for name in manifest["config"][key]:
            run("./scripts/config", flag, name)
    # Distro-style release string (`uname -r` -> 6.16.0-29-generic).
    run("./scripts/config", "--set-str", "LOCALVERSION", "-29-generic")
    run("./scripts/config", "--disable", "LOCALVERSION_AUTO")
    run("make", "ARCH=um", "olddefconfig")
    run("make", "ARCH=um", f"-j{jobs}", "linux")
    record = {
        **manifest,
        "patch_sha256": {
            name: hashlib.sha256((source_dir / name).read_bytes()).hexdigest()
            for name in manifest["patches"]
        },
        "config_sha256": hashlib.sha256((root / ".config").read_bytes()).hexdigest(),
        "kernel_sha256": hashlib.sha256((root / "linux").read_bytes()).hexdigest(),
        "compiler": subprocess.check_output(
            ["cc", "--version"], text=True
        ).splitlines()[0],
    }
    (destination / "build-result.json").write_text(json.dumps(record, indent=2) + "\n")
    print(root / "linux")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--manifest", default="kernel-source.json")
    args = parser.parse_args()
    build(args.destination.resolve(), args.jobs, args.manifest)
