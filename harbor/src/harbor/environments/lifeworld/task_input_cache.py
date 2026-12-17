"""One local snapshot per sealed Task, shared by the platform's Trial workers.

Only immutable inputs are cached. Every Trial still performs its full runtime
contract validation against the local snapshot before creating providers.
"""

from __future__ import annotations

from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat

from harbor.environments.lifeworld.runtime_capabilities import (
    BUILD_MANIFEST_FILENAME,
    BUILD_MANIFEST_SCHEMA_ID,
    RuntimeCapabilityError,
    _case_inventory,
    _json_digest,
)
from harbor.models.trial.outcome import WorldEngineFaultError


def _invalid(message: str) -> RuntimeCapabilityError:
    return RuntimeCapabilityError("runtime_contract_invalid", message)


def _private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode) or mode & 0o077:
        raise _invalid(f"Task input cache must be a private directory: {path}")


def local_task_root(source: Path) -> Path:
    """Materialize formal inputs once when the platform uses a local spool."""
    spool = os.environ.get("LIFEWORLD_TRIAL_SPOOL_ROOT")
    if not spool or not (source / BUILD_MANIFEST_FILENAME).exists():
        return source
    if not Path(spool).is_absolute():
        raise _invalid("Task input cache requires an absolute local spool root")
    try:
        return _snapshot(source, Path(spool).parent / "task-inputs")
    except OSError as error:
        raise WorldEngineFaultError(
            f"Task input snapshot failed: {type(error).__name__}: {error}",
            code="task_input_snapshot_failed",
            phase="runtime_capability_negotiation",
        ) from error


def _snapshot(source: Path, root: Path) -> Path:
    if source.is_symlink() or not source.is_dir():
        raise _invalid("Task input source must be a real directory")
    raw = (source / BUILD_MANIFEST_FILENAME).read_bytes()
    try:
        manifest = json.loads(raw)
    except ValueError as error:
        raise _invalid("Task input manifest is malformed") from error
    if not isinstance(manifest, dict):
        raise _invalid("Task input manifest must be an object")
    digest = manifest.get("bundle_digest")
    if (
        manifest.get("schema_id") != BUILD_MANIFEST_SCHEMA_ID
        or not isinstance(digest, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
    ):
        raise _invalid("Task input snapshot requires a current sealed manifest")
    # The manifest itself is excluded from bundle_digest. Bind its exact bytes
    # too, so changes to runtime policy cannot silently reuse an older manifest.
    source = source.resolve()
    key = hashlib.sha256(str(source).encode() + b"\0" + raw).hexdigest()
    owner = {
        "schema_id": "lifeworld.task-input-cache",
        "source": str(source),
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
    }
    _private_directory(root)
    destination = root / key
    pending = root / (".pending-" + key)
    with (root / (".lock-" + key)).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if destination.exists() or destination.is_symlink():
            _private_directory(destination)
            if json.loads((destination / "owner.json").read_bytes()) != owner:
                raise _invalid("Task input cache ownership changed")
            task = destination / source.name
            if task.is_symlink() or not task.is_dir():
                raise _invalid("Task input cache snapshot is invalid")
            if (task / BUILD_MANIFEST_FILENAME).read_bytes() != raw:
                raise _invalid("Task input cache manifest changed")
            return task
        # This derived staging directory belongs to this key under its lock;
        # a crashed copy never becomes a visible, usable Task.
        if pending.exists() or pending.is_symlink():
            _private_directory(pending)
            shutil.rmtree(pending)
        _private_directory(pending)
        try:
            task = pending / source.name
            shutil.copytree(source, task, symlinks=True)
            if (task / BUILD_MANIFEST_FILENAME).read_bytes() != raw:
                raise _invalid("Task manifest changed during local snapshot")
            if _json_digest(_case_inventory(task)) != digest:
                raise _invalid("Task input snapshot does not match bundle_digest")
            (pending / "owner.json").write_text(json.dumps(owner) + "\n")
            pending.rename(destination)
        finally:
            if pending.exists():
                shutil.rmtree(pending)
    return destination / source.name


def reclaim_completed_task_inputs(database: str, root: Path) -> int:
    """Release derived inputs only after all referencing Trials finish cleanup.

    Admission persists queued Trials before a worker can acquire the key lock.
    Recheck the database while holding that lock: a new worker either keeps an
    existing snapshot alive or creates it again after reclamation completes.
    """
    if not root.exists():
        return 0
    _private_directory(root)
    completed = 0
    with closing(
        sqlite3.connect("file:" + database + "?mode=ro", uri=True)
    ) as connection:
        for entry in sorted(root.iterdir()):
            if re.fullmatch(r"[0-9a-f]{64}", entry.name) is None:
                continue
            with (root / (".lock-" + entry.name)).open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if not entry.exists() and not entry.is_symlink():
                    continue
                _private_directory(entry)
                owner = json.loads((entry / "owner.json").read_bytes())
                if (
                    set(owner) != {"schema_id", "source", "manifest_sha256"}
                    or owner["schema_id"] != "lifeworld.task-input-cache"
                    or not Path(owner["source"]).is_absolute()
                ):
                    raise _invalid("Task input cache ownership is invalid")
                raw = (
                    entry / Path(owner["source"]).name / BUILD_MANIFEST_FILENAME
                ).read_bytes()
                if (
                    hashlib.sha256(raw).hexdigest() != owner["manifest_sha256"]
                    or hashlib.sha256(
                        owner["source"].encode() + b"\0" + raw
                    ).hexdigest()
                    != entry.name
                ):
                    raise _invalid("Task input cache identity changed")
                rows = connection.execute(
                    "SELECT json_extract(p.payload,'$.state'), "
                    "json_extract(p.payload,'$.cleanup_pending'), "
                    "json_extract(p.payload,'$.infra_retry_pending') "
                    "FROM records p JOIN records b ON b.kind='task_build' "
                    "AND b.id=json_extract(p.payload,'$.task_build_id') "
                    "WHERE p.kind='preview' "
                    "AND json_extract(b.payload,'$.report.task_dir')=?",
                    (owner["source"],),
                ).fetchall()
                if not rows or any(
                    state not in {"completed", "failed", "closed", "expired"}
                    or cleanup != 0
                    or retry
                    for state, cleanup, retry in rows
                ):
                    continue
                shutil.rmtree(entry)
                completed += 1
    return completed
