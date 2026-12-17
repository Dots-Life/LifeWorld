"""Canonical regular-file inventories without repeated shared-filesystem stats."""

import hashlib
import os
from pathlib import Path
import stat


def file_inventory(root, *, exclude=()):
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("inventory root must be a real directory")
    result = {}

    def visit(directory, prefix):
        with os.scandir(directory) as entries:
            for entry in entries:
                relative = prefix + entry.name
                if relative in exclude:
                    continue
                metadata = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(metadata.st_mode):
                    raise ValueError("inventory contains symlink: " + relative)
                if stat.S_ISDIR(metadata.st_mode):
                    result[relative] = {"kind": "directory"}
                    visit(entry.path, relative + "/")
                elif stat.S_ISREG(metadata.st_mode):
                    descriptor = os.open(
                        entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
                    )
                    with os.fdopen(descriptor, "rb") as stream:
                        current = os.fstat(stream.fileno())
                        if not stat.S_ISREG(current.st_mode):
                            raise ValueError(
                                "inventory entry changed type: " + relative
                            )
                        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
                    result[relative] = {
                        "kind": "file",
                        "sha256": checksum,
                        "executable": bool(current.st_mode & 0o111),
                    }
                else:
                    raise ValueError(
                        "inventory contains unsupported entry: " + relative
                    )

    visit(root, "")
    return dict(sorted(result.items()))
