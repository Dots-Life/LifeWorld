"""Deduplicate repeated prompt/image strings inside one private Trial's spool."""

from __future__ import annotations

import gzip
import fcntl
from contextlib import contextmanager
import hashlib
from pathlib import Path

_PAYLOADS = {"raw", "request", "response", "event", "data"}
_MIN_BYTES = 16384


def encode_event(directory: Path, event: dict) -> dict:
    from .dump import _publish_event

    references = []
    encoded_strings = {}

    def encode(value, path):
        if isinstance(value, str) and len(value) >= _MIN_BYTES:
            cached = encoded_strings.get(value)
            if cached is not None:
                references.append({"path": path, "sha256": cached})
                return {"sha256": cached}
            data = value.encode()
            digest = hashlib.sha256(data).hexdigest()
            blob = directory / "blobs" / (digest + ".gz")
            if not blob.exists():
                blob.parent.mkdir(exist_ok=True, mode=0o700)
                try:
                    _publish_event(blob, gzip.compress(data, compresslevel=1, mtime=0))
                except FileExistsError:
                    # Identical content can be admitted by independent Actor
                    # and Agent requests. Verify the winning immutable value.
                    if (
                        hashlib.sha256(gzip.decompress(blob.read_bytes())).hexdigest()
                        != digest
                    ):
                        raise ValueError(
                            "model blob publication differs from its identity"
                        )
            references.append({"path": path, "sha256": digest})
            encoded_strings[value] = digest
            return {"sha256": digest}
        if isinstance(value, dict):
            return {key: encode(item, path + [key]) for key, item in value.items()}
        if isinstance(value, list):
            return [encode(item, path + [index]) for index, item in enumerate(value)]
        return value

    if "_evidence_blobs" in event:
        raise ValueError("reserved model evidence metadata")
    result = {
        key: encode(value, [key]) if key in _PAYLOADS else value
        for key, value in event.items()
    }
    if references:
        result["_evidence_blobs"] = references
    return result


def decode_event(directory: Path, event: dict, *, cache=None) -> dict:
    # One request repeats the same screenshot in original input, provider
    # attempts and stream events. Share verified immutable strings only for
    # that read; never retain evidence from previous requests globally.
    cache = {} if cache is None else cache
    for reference in event.pop("_evidence_blobs", []):
        path, digest = reference["path"], reference["sha256"]
        if (
            not path
            or path[0] not in _PAYLOADS
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError("invalid model blob reference")
        target = event
        for component in path[:-1]:
            target = target[component]
        if target[path[-1]] != {"sha256": digest}:
            raise ValueError("model blob reference differs from its event")
        if digest not in cache:
            data = gzip.decompress(
                (directory / "blobs" / (digest + ".gz")).read_bytes()
            )
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("model blob digest mismatch")
            cache[digest] = data.decode()
        target[path[-1]] = cache[digest]
    return event


@contextmanager
def scope_owner(directory, *, exclusive=False, nonblocking=False):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".archive.lock").open("a") as stream:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(stream, flags | (fcntl.LOCK_NB if nonblocking else 0))
        yield
