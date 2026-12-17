from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from pathlib import Path, PurePosixPath

from harbor.storage.base import BaseStorage


def storage_path(root: Path, key: str) -> Path:
    relative = PurePosixPath(key)
    if not key or relative.is_absolute() or ".." in relative.parts or "\\" in key:
        raise ValueError("invalid storage key")
    path = root.joinpath(*relative.parts)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("storage key escapes root")
    return path


def atomic_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=".upload-")
    try:
        with os.fdopen(descriptor, "wb") as stream, source.open("rb") as incoming:
            shutil.copyfileobj(incoming, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
        parent = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(name).unlink(missing_ok=True)


class DirectoryStorage(BaseStorage):
    """Explicit storage backend for a persistent host/shared filesystem."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    async def upload_file(self, file_path: Path, remote_path: str) -> None:
        await asyncio.to_thread(
            atomic_copy, file_path, storage_path(self.root, remote_path)
        )

    async def download_file(self, remote_path: str, file_path: Path) -> None:
        await asyncio.to_thread(
            atomic_copy, storage_path(self.root, remote_path), file_path
        )
