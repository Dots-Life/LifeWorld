"""Fixed private host logs, read as bytes without admitting World work.

The source files are append-only for one native lifetime. No caller chooses a
host pathname, and the guest/CUA surface never exposes this reader. Final seals
hash the complete stable source, so a retained tail cannot masquerade as a
complete archive.
"""

import base64
import hashlib
import os
from pathlib import Path
import stat


LOG_NAMES = ("host", "kernel", "process", "network")
MAX_LOG_CHUNK = 256 * 1024


class RuntimeLogSource:
    def __init__(self, directory):
        directory = Path(directory)
        self.paths = {
            "host": directory.with_suffix(".log"),
            **{name: directory / "guest" / (name + ".log") for name in LOG_NAMES[1:]},
        }

    def read(self, params):
        if type(params) is not dict or set(params) != {
            "name",
            "offset",
            "length",
            "identity",
            "seal",
        }:
            raise ValueError("invalid native diagnostic read")
        name, offset, length = params["name"], params["offset"], params["length"]
        expected, seal = params["identity"], params["seal"]
        if type(name) is not str or name not in self.paths:
            raise ValueError("unknown native diagnostic log")
        if type(offset) is not int or offset < 0:
            raise ValueError("invalid diagnostic offset")
        if type(length) is not int or not 0 <= length <= MAX_LOG_CHUNK:
            raise ValueError("invalid diagnostic chunk length")
        if type(seal) is not bool or (seal and length != 0):
            raise ValueError("invalid diagnostic seal request")
        if expected is not None and (
            type(expected) is not list
            or len(expected) != 2
            or any(type(value) is not int or value < 0 for value in expected)
        ):
            raise ValueError("invalid diagnostic source identity")
        if expected is None and offset:
            raise ValueError("diagnostic cursor requires source identity")
        result = {
            "name": name,
            "present": False,
            "identity": None,
            "size": 0,
            "offset": offset,
            "content_b64": "",
            "sha256": hashlib.sha256(b"").hexdigest(),
            "sealed": False,
            "complete_sha256": None,
        }
        try:
            descriptor = os.open(
                self.paths[name], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            )
        except FileNotFoundError:
            return result
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("native diagnostic source is not a regular file")
            source = [before.st_dev, before.st_ino]
            if expected is not None and source != expected:
                raise ValueError("native diagnostic source was replaced")
            if offset > before.st_size:
                raise ValueError("native diagnostic source was truncated")
            stream.seek(offset)
            wanted = min(length, before.st_size - offset)
            data = stream.read(wanted)
            if len(data) != wanted:
                raise ValueError("native diagnostic source changed during range read")
            result.update(
                present=True,
                identity=source,
                size=before.st_size,
                content_b64=base64.b64encode(data).decode("ascii"),
                sha256=hashlib.sha256(data).hexdigest(),
            )
            if seal and offset == before.st_size:
                stream.seek(0)
                digest = hashlib.sha256()
                remaining = before.st_size
                while remaining:
                    block = stream.read(min(MAX_LOG_CHUNK, remaining))
                    if not block:
                        raise ValueError("native diagnostic source changed during seal")
                    digest.update(block)
                    remaining -= len(block)
                after = os.fstat(stream.fileno())
                if (before.st_size, before.st_mtime_ns) == (
                    after.st_size,
                    after.st_mtime_ns,
                ):
                    result.update(sealed=True, complete_sha256=digest.hexdigest())
        return result
