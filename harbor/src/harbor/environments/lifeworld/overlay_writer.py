"""Apply bounded overlay blocks as the ordinary persona, in manifest order."""

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def apply(blocks):
    for block in blocks:
        path = Path(block["target"])
        if block["trash"] and os.path.lexists(path):
            subprocess.run(["gio", "trash", "--", str(path)], check=True)
        if block["op"] == "remove":
            continue
        data = base64.b64decode(block["data"], validate=True)
        if block["first"]:
            path.parent.mkdir(parents=True, exist_ok=True)
        if block["first"] and not block["trash"] and block["op"] == "replace":
            # In-place replacement (browser profile files): drop the old file.
            if os.path.lexists(path) and not os.path.isdir(path):
                os.unlink(path)
        flags = os.O_CREAT | os.O_EXCL if block["first"] else os.O_APPEND
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | flags, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        if block["last"]:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                digest = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                if "sha256:" + digest.hexdigest() != block["digest"]:
                    raise ValueError("native overlay digest mismatch")
                os.fchmod(stream.fileno(), block["mode"])
                os.utime(stream.fileno(), (block["mtime"], block["mtime"]))


if __name__ == "__main__":
    apply(json.loads(sys.argv[1]))
