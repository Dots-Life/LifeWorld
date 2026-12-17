"""Prepare kernel-backed device nodes in an owned privileged carrier only."""

import json
import os
import re
import stat
from pathlib import Path


def prepare_devices(*, dev=Path("/dev"), sys=Path("/sys")):
    devices = [
        ("loop-control", sys / "devices/virtual/misc/loop-control/dev", stat.S_IFCHR),
        ("net/tun", sys / "class/misc/tun/dev", stat.S_IFCHR),
    ]
    loops = sorted(
        path
        for path in (sys / "block").glob("loop*")
        if re.fullmatch(r"loop[0-9]+", path.name)
    )
    if not loops:
        raise RuntimeError("native carrier kernel has no loop block devices")
    devices.extend((path.name, path / "dev", stat.S_IFBLK) for path in loops)
    prepared = []
    for name, source, kind in devices:
        try:
            major, minor = (
                int(value) for value in source.read_text().strip().split(":")
            )
        except (OSError, ValueError) as error:
            raise RuntimeError(
                f"native carrier kernel device unavailable: {name}"
            ) from error
        number = os.makedev(major, minor)
        target = dev / name
        # Never follow a replacement device or parent symlink. The private
        # carrier owns /dev; this helper must never be invoked inside the guest.
        parent = target.parent
        if parent.is_symlink() or dev.is_symlink():
            raise RuntimeError("native carrier device directory is a symlink")
        parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        try:
            info = target.lstat()
        except FileNotFoundError:
            os.mknod(target, kind | 0o600, number)
            info = target.lstat()
        if stat.S_IFMT(info.st_mode) != kind or info.st_rdev != number:
            raise RuntimeError(f"native carrier device identity mismatch: {name}")
        prepared.append(name)
    return prepared


if __name__ == "__main__":
    print(json.dumps({"devices": prepare_devices()}))
