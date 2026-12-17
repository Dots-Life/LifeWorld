"""Executed only inside the owned trusted carrier, before native provisioning."""

import json
import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path


def probe():
    if os.geteuid() != 0 or platform.machine() != "x86_64":
        raise RuntimeError("native carrier requires root on Linux x86_64")
    required = (
        "ip",
        "nft",
        "unshare",
        "mount",
        "umount",
        "mkfs.ext4",
        "truncate",
        "tar",
        "zstd",
        "setpriv",
        "timeout",
        "stat",
    )
    missing = [tool for tool in required if shutil.which(tool) is None]
    if missing:
        raise RuntimeError("native carrier tools missing: " + ", ".join(missing))
    # This checks kernel privileges, not persistent-storage throughput. After
    # importing the carrier and native bundle, even an empty ext4 file's first
    # fsync can wait behind the DinVM disk's dirty inode buffers. Keep this tiny
    # disposable filesystem in memory; the native disks still use /var/lib.
    scratch = Path("/dev/shm")
    filesystem = subprocess.check_output(
        ["stat", "-f", "-c", "%T", str(scratch)], text=True, timeout=5
    ).strip()
    if filesystem != "tmpfs":
        raise RuntimeError("native capability probe requires tmpfs at /dev/shm")
    with tempfile.TemporaryDirectory(
        prefix="lifeworld-capabilities-", dir=scratch
    ) as directory:
        root = Path(directory)
        image = root / "probe.ext4"
        image.touch()
        with image.open("wb") as stream:
            stream.truncate(16 * 1024 * 1024)
        subprocess.run(["mkfs.ext4", "-q", str(image)], check=True, timeout=30)
        target = root / "mount"
        target.mkdir()
        # All mount/network changes are confined to a temporary child namespace.
        command = 'set -eu; mount --make-rprivate /; ip link add lw-probe type veth peer name lw-peer; nft add table inet lw_probe; mount -o loop,ro "$1" "$2"; umount "$2"'
        subprocess.run(
            [
                "unshare",
                "--mount",
                "--net",
                "/bin/sh",
                "-c",
                command,
                "probe",
                str(image),
                str(target),
            ],
            check=True,
            timeout=30,
        )
    # Do not mistake the 64 MiB scratch mount for the native disk capacity.
    usage = shutil.disk_usage("/var/lib")
    return {
        "machine": platform.machine(),
        "uid": os.geteuid(),
        "mount_namespace": True,
        "network_namespace": True,
        "veth": True,
        "nftables": True,
        "readonly_ext4": True,
        "probe_filesystem": filesystem,
        "free_bytes": usage.free,
        "vm_max_map_count": int(Path("/proc/sys/vm/max_map_count").read_text()),
    }


if __name__ == "__main__":
    print(json.dumps(probe()))
