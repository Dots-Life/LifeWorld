"""Private, file-backed transport of a validated Engine task.

The controller streams the archive to disk. Publication and the lifetime of
shared artifacts belong to engine_artifact_store, not to this packager.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import stat
import tarfile
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TaskFile:
    relative: str
    path: Path
    identity: tuple[int, int, int, int, int]

    @property
    def size(self) -> int:
        return self.identity[2]


def _identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def task_files(
    environment_dir: Path, selected: Sequence[str], maximum_bytes: int
) -> tuple[TaskFile, ...]:
    """Validate paths and capacity before reading any task contents."""
    root = environment_dir.resolve()
    files: list[TaskFile] = []
    seen: set[str] = set()
    total = 0

    def resolve(path: Path) -> Path:
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"engine task file escapes environment directory: {path}")
        return resolved

    for relative in selected:
        candidate = resolve(root / relative)
        candidates = sorted(candidate.rglob("*")) if candidate.is_dir() else [candidate]
        for path in candidates:
            path = resolve(path)
            info = path.stat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"engine task path is not a regular file: {path}")
            name = path.relative_to(root).as_posix()
            if name in seen:
                raise ValueError(f"engine task file is selected more than once: {name}")
            seen.add(name)
            total += info.st_size
            if total > maximum_bytes:
                raise ValueError(
                    "engine task artifact exceeds the configured capacity: "
                    f"{total} > {maximum_bytes} uncompressed bytes. "
                    "Reduce package assets or increase engine_task_total_max_bytes "
                    "in the platform deployment."
                )
            files.append(TaskFile(name, path, _identity(info)))
    if not files:
        raise ValueError("Engine task bundle is empty")
    return tuple(files)


@dataclass(frozen=True)
class TaskArtifact:
    path: Path
    files: tuple[TaskFile, ...]
    compressed_bytes: int
    sha256: str

    @property
    def uncompressed_bytes(self) -> int:
        return sum(item.size for item in self.files)


@contextmanager
def prepare_task_artifact(
    environment_dir: Path,
    selected: Sequence[str],
    *,
    maximum_bytes: int,
    staging_dir: Path,
) -> Iterator[TaskArtifact]:
    if maximum_bytes <= 0:
        raise ValueError("engine_task_total_max_bytes must be positive")
    files = task_files(environment_dir, selected, maximum_bytes)
    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=staging_dir) as directory:
        target = Path(directory) / "task.tar.gz"
        with (
            target.open("wb") as output,
            gzip.GzipFile(
                filename="", fileobj=output, mode="wb", mtime=0
            ) as compressed,
            tarfile.open(fileobj=compressed, mode="w|") as archive,
        ):
            for item in files:
                with item.path.open("rb") as source:
                    if _identity(os.fstat(source.fileno())) != item.identity:
                        raise ValueError(f"Engine task file changed: {item.relative}")
                    info = tarfile.TarInfo(item.relative)
                    info.size = item.size
                    info.mode = 0o644
                    archive.addfile(info, source)
                    if _identity(os.fstat(source.fileno())) != item.identity:
                        raise ValueError(f"Engine task file changed: {item.relative}")
        with target.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        yield TaskArtifact(target, files, target.stat().st_size, digest)
