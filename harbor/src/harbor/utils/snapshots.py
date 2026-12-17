"""Append-only evidence files with verified publication.

Appends are written in place and read back; only a failed readback (CPFS has
returned zero-filled ranges) republishes the verified prefix plus the new bytes
through an atomic replacement. In-process readers share a per-file lock with
the writer, so they never observe an unverified tail.
"""

import errno
import os
import threading
from collections.abc import Callable
from pathlib import Path
import time
from uuid import uuid4

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(path: Path) -> threading.Lock:
    key = os.path.abspath(path)
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _reopen_retired[T](read: Callable[[], T]) -> T:
    for attempt in range(8):
        try:
            return read()
        except OSError as error:
            if error.errno not in {errno.EIO, errno.ESTALE} or attempt == 7:
                raise
            time.sleep(0.01 * (attempt + 1))
    raise AssertionError("snapshot read did not return or raise")


def _read_range(path: Path, offset: int, length: int) -> bytes:
    def read() -> bytes:
        with path.open("rb") as handle:
            handle.seek(offset)
            return handle.read(length)

    return _reopen_retired(read)


def read_snapshot(path: Path) -> bytes:
    with _lock(path):
        return _reopen_retired(path.read_bytes)


class SnapshotCache:
    """One reader's current published files, extended by appended tails only."""

    def __init__(self):
        self._files: dict[Path, tuple[tuple[int, int, int], bytes]] = {}

    def read(self, path: Path, *, final: bool = False) -> bytes:
        with _lock(path):
            metadata = _reopen_retired(path.stat)
            stamp = (metadata.st_ino, metadata.st_mtime_ns, metadata.st_size)
            previous = self._files.get(path)
            if not final and previous is not None:
                (inode, _, size), data = previous
                if previous[0] == stamp:
                    return data
                if inode == metadata.st_ino and metadata.st_size > size:
                    tail = _read_range(path, size, metadata.st_size - size)
                    if len(tail) == metadata.st_size - size:
                        data += tail
                        self._files[path] = (stamp, data)
                        return data
            data = _reopen_retired(path.read_bytes)
            self._files[path] = (stamp, data)
            return data


def _republish(path: Path, prefix_size: int, data: bytes) -> None:
    from harbor.models.trial.outcome import EvidenceFaultError

    prefix = _read_range(path, 0, prefix_size) if prefix_size else b""
    if len(prefix) != prefix_size:
        raise EvidenceFaultError("Published evidence prefix is shorter than admitted")
    snapshot = prefix + data
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.pending")
    try:
        with temporary.open("xb") as handle:
            handle.write(snapshot)
            handle.flush()
            os.fsync(handle.fileno())
        if temporary.read_bytes() != snapshot:
            raise EvidenceFaultError("Published snapshot differs from admitted bytes")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def append_snapshot(path: Path, data: bytes) -> None:
    if not data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock(path):
        with path.open("ab") as handle:
            start = os.fstat(handle.fileno()).st_size
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # One extra byte detects writes that landed beyond the admitted end.
        if _read_range(path, start, len(data) + 1) != data:
            _republish(path, start, data)
