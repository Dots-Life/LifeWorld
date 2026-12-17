"""Publish verified SQLite checkpoints without holding a live reader on CPFS.

The snapshot is completed and closed on local disk before any remote write.
A manifest is the commit point. Cold starts never create an empty database or
accept an uncommitted copy as a recovered platform.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def digest(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def validate_database(path):
    with closing(
        sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
    ) as database:
        if database.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("platform checkpoint failed SQLite integrity check")


def atomic_bytes(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".publish-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(value)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def backup_once(source, destination, keep=24):
    source, destination = Path(source).resolve(), Path(destination)
    if keep < 1:
        raise ValueError("checkpoint retention must be positive")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    name = f"development-{stamp}.sqlite3"
    final = destination / name
    pending = destination / (name + ".pending")
    with tempfile.TemporaryDirectory(prefix=".checkpoint-", dir=source.parent) as work:
        local = Path(work) / name
        with closing(
            sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=60)
        ) as live:
            with closing(sqlite3.connect(local)) as copy:
                live.backup(copy, pages=4096, sleep=0.05)
        validate_database(local)
        metadata = {
            "database": name,
            "sha256": digest(local),
            "bytes": local.stat().st_size,
            "created_at": datetime.now(UTC).isoformat(),
        }
        try:
            with local.open("rb") as read, pending.open("wb") as write:
                os.fchmod(write.fileno(), 0o600)
                shutil.copyfileobj(read, write, 1024 * 1024)
                write.flush()
                os.fsync(write.fileno())
            if digest(pending) != metadata["sha256"]:
                raise ValueError("published checkpoint differs from local snapshot")
            pending.replace(final)
            sync_directory(destination)
            atomic_bytes(
                destination / (name + ".json"), json.dumps(metadata).encode() + b"\n"
            )
        finally:
            pending.unlink(missing_ok=True)
    # A killed publisher leaves at most an uncommitted file, never a manifest
    # for bytes it has not verified. Retention only removes committed pairs.
    committed = sorted(destination.glob("development-*.sqlite3.json"))
    for manifest in committed[:-keep]:
        manifest.unlink()
        manifest.with_suffix("").unlink(missing_ok=True)
    return final


def restore_latest(destination, backups):
    destination, backups = Path(destination), Path(backups)
    if destination.exists():
        validate_database(destination.absolute())
        return None
    if destination.is_symlink():
        raise ValueError("restore destination must be the actual local database")
    manifests = sorted(backups.glob("development-*.sqlite3.json"))
    if not manifests:
        raise ValueError("no committed platform checkpoint; refusing an empty platform")
    manifest = manifests[-1]
    metadata = json.loads(manifest.read_bytes())
    name = manifest.name.removesuffix(".json")
    if metadata.get("database") != name or Path(name).name != name:
        raise ValueError("checkpoint manifest identity mismatch")
    source = backups / name
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = destination.with_name(".restore-" + uuid4().hex)
    try:
        with source.open("rb") as read, temporary.open("xb") as write:
            os.fchmod(write.fileno(), 0o600)
            shutil.copyfileobj(read, write, 1024 * 1024)
            write.flush()
            os.fsync(write.fileno())
        if temporary.stat().st_size != metadata.get("bytes") or digest(
            temporary
        ) != metadata.get("sha256"):
            raise ValueError("checkpoint content does not match its committed manifest")
        validate_database(temporary.absolute())
        # Boot owns this database exclusively. Never replace a concurrently
        # created live database even if an operator starts another launcher.
        os.link(temporary, destination)
        sync_directory(destination.parent)
        return metadata
    finally:
        temporary.unlink(missing_ok=True)
