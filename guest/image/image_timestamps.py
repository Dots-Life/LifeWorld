"""Reproducible installation dates, before the first supported desktop epoch."""

import os
from pathlib import Path
import subprocess


def normalize_tree(root: Path, installed_at: int):
    if type(installed_at) is not int or installed_at <= 0:
        raise ValueError("image installation time must be explicit Unix seconds")
    paths = [root, *root.rglob("*")]
    for path in paths:
        stat = path.lstat()
        os.utime(path, ns=(min(stat.st_atime_ns, installed_at * 10**9),
                           min(stat.st_mtime_ns, installed_at * 10**9)), follow_symlinks=False)
    return ["/" + str(path.relative_to(root)) if path != root else "/" for path in paths]


def normalize_inode_times(image: Path, paths: list[str], installed_at: int):
    # mkfs -d imports host ctime, which utime cannot set. Apply the installation
    # date to inode change/birth times inside the offline image, never on the
    # developer filesystem. Individual data mtimes remain those of the files.
    commands = []
    for path in [*paths, "/lost+found"]:
        if any(character in path for character in ("\n", "\r", "\x00")):
            raise ValueError("unsupported control character in image path")
        quoted = '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'
        for field in ("ctime", "crtime"):
            commands.append(f"set_inode_field {quoted} {field} @{installed_at}")
    script = image.with_suffix(".timestamps.debugfs")
    script.write_text("\n".join(commands) + "\n")
    try:
        result = subprocess.run(["debugfs", "-w", "-f", str(script), str(image)],
                                text=True, capture_output=True, check=True)
        errors = [line for line in result.stderr.splitlines() if not line.startswith("debugfs ")]
        if errors:
            raise RuntimeError("image timestamp update failed: " + "\n".join(errors[:10]))
    finally:
        script.unlink()
