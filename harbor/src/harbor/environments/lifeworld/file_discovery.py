"""Bounded metadata discovery in visible persona folders, without link traversal.

The same source runs against a frozen VM root and, as the unprivileged persona,
against an ordinary desktop root. No document bytes or executable code are read.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import re
import stat
import sys

_FIELDS = {
    "extensions",
    "max_files",
    "max_total_bytes",
    "max_depth",
    "max_directories",
    "max_entries",
}


def validate_policy(policy):
    if type(policy) is not dict or set(policy) != _FIELDS:
        raise ValueError("file discovery requires the closed bounded policy")
    extensions = policy["extensions"]
    if (
        type(extensions) is not list
        or not extensions
        or len(extensions) > 8
        or len(extensions) != len(set(extensions))
        or any(
            type(x) is not str or not re.fullmatch(r"\.[a-z0-9]{1,8}", x)
            for x in extensions
        )
    ):
        raise ValueError("file discovery extensions must be exact lowercase suffixes")
    for key, low, high in [
        ("max_files", 1, 128),
        ("max_total_bytes", 1, 32 * 1024 * 1024),
        ("max_depth", 0, 8),
        ("max_directories", 1, 256),
        ("max_entries", 1, 32768),
    ]:
        if type(policy[key]) is not int or not low <= policy[key] <= high:
            raise ValueError(
                "file discovery limit is outside its supported range: " + key
            )
    return policy


def discover_files(
    root: Path, path: str, policy: dict, *, persona_user="user", uid=1000, gid=1000
):
    validate_policy(policy)
    if type(persona_user) is not str or not re.fullmatch(
        r"[a-z_][a-z0-9_-]{0,31}", persona_user
    ):
        raise ValueError("invalid discovery persona user")
    prefixes = ("/home/" + persona_user, "/media/" + persona_user)
    if (
        type(path) is not str
        or not any(path == p or path.startswith(p + "/") for p in prefixes)
        or any(
            not part
            or part.startswith(".")
            or "\\" in part
            or any(ord(c) < 32 for c in part)
            for part in path.split("/")[1:]
        )
    ):
        raise ValueError("file discovery is restricted to visible persona paths")
    result = dict(
        status="listed",
        files=[],
        directory_count=0,
        entry_count=0,
        total_bytes=0,
        error=None,
    )
    descriptors = []

    def accessible(info, bit):
        shift = 6 if info.st_uid == uid else 3 if info.st_gid == gid else 0
        return ((info.st_mode >> shift) & bit) == bit

    def limited(reason):
        result.update(status="limit_exceeded", files=[], error=reason)

    def visit(fd, relative, depth):
        result["directory_count"] += 1
        if result["directory_count"] > policy["max_directories"]:
            limited("directory_limit")
            return
        entries = []
        with os.scandir(fd) as scan:
            for entry in scan:
                result["entry_count"] += 1
                if result["entry_count"] > policy["max_entries"]:
                    limited("entry_limit")
                    return
                if not entry.name.startswith("."):
                    entries.append(entry.name)
        for name in sorted(entries):
            if result["status"] != "listed":
                return
            if "/" in name or "\\" in name or any(ord(c) < 32 for c in name):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            child = relative + "/" + name
            if stat.S_ISDIR(info.st_mode):
                if depth >= policy["max_depth"]:
                    continue
                if not accessible(info, 5):
                    result.update(
                        status="unreadable", files=[], error="directory_unreadable"
                    )
                    return
                try:
                    child_fd = os.open(
                        name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                    )
                except OSError as error:
                    if error.errno in {errno.ELOOP, errno.ENOTDIR, errno.ENOENT}:
                        continue
                    if error.errno == errno.EACCES:
                        result.update(
                            status="unreadable", files=[], error="directory_unreadable"
                        )
                        return
                    raise
                try:
                    visit(child_fd, child, depth + 1)
                finally:
                    os.close(child_fd)
            elif (
                stat.S_ISREG(info.st_mode)
                and Path(name).suffix.lower() in policy["extensions"]
            ):
                result["files"].append(dict(path=child, size_bytes=info.st_size))
                result["total_bytes"] += info.st_size
                if len(result["files"]) > policy["max_files"]:
                    limited("file_count_limit")
                    return
                if result["total_bytes"] > policy["max_total_bytes"]:
                    limited("total_byte_limit")
                    return

    try:
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(descriptor)
        for part in path.split("/")[1:]:
            descriptor = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            descriptors.append(descriptor)
            if not accessible(os.fstat(descriptor), 5):
                raise PermissionError("persona cannot list this directory")
        visit(descriptor, path, 0)
    except FileNotFoundError:
        result.update(status="missing", files=[], error=None)
    except OSError as error:
        result.update(
            status="unsafe_path"
            if error.errno in {errno.ELOOP, errno.ENOTDIR}
            else "unreadable",
            files=[],
            error=None,
        )
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("discovery requires a persona directory and policy")
    path = sys.argv[1]
    parts = path.split("/")
    if len(parts) < 3:
        raise SystemExit("invalid persona path")
    result = discover_files(
        Path("/"),
        path,
        json.loads(sys.argv[2]),
        persona_user=parts[2],
        uid=os.getuid(),
        gid=os.getgid(),
    )
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
