"""Unit tests for P-5 archive upload and expanded-size limits (256 MiB / 1 GiB)."""

from __future__ import annotations

import struct
import zipfile

import pytest

from lifeworld.plugins.packaging import (
    MAX_ARCHIVE_BYTES,
    MAX_EXPANDED_BYTES,
    PackageBuildError,
    unpack_source,
)
from lifeworld.plugins.task_submission import unpack_task


def test_archive_limit_constants():
    assert MAX_ARCHIVE_BYTES == 256 * 1024 * 1024
    assert MAX_EXPANDED_BYTES == 1024 * 1024 * 1024


def test_unpack_source_and_task_reject_over_256_mib(tmp_path):
    oversize = tmp_path / "oversize.zip"
    with oversize.open("wb") as handle:
        handle.truncate(MAX_ARCHIVE_BYTES + 1)

    with pytest.raises(PackageBuildError):
        unpack_source(oversize, tmp_path / "out-src")
    with pytest.raises(PackageBuildError, match="256 MiB"):
        unpack_task(oversize, tmp_path / "out-task")


def test_unpack_source_and_task_reject_expanded_over_1_gib(tmp_path):
    zip_path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("worldengine.json", "{}")
    patched = bytearray(zip_path.read_bytes())
    offset = patched.index(b"PK\x01\x02")
    struct.pack_into("<I", patched, offset + 24, MAX_EXPANDED_BYTES + 1)
    zip_path.write_bytes(patched)

    with pytest.raises(PackageBuildError, match="archive budget"):
        unpack_source(zip_path, tmp_path / "out-src")
    with pytest.raises(PackageBuildError, match="archive budget"):
        unpack_task(zip_path, tmp_path / "out-task")
