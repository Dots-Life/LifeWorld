"""Capture bounded model file cuts before independent background publication."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time

from .blobs import scope_owner
from .dump import trial_directory

SNAPSHOT_FILES = 512


def participant_index(gateways):
    """Read each scope once per publisher pass, independently of Trial count."""
    from harbor.content_development.trial_archive import _archive_identity
    from .spool import participant_evidence_paths

    result, errors = {}, []
    count = 0
    for gateway in gateways:
        paths = [
            *(gateway / "participants").glob("*/scope.json"),
            *(gateway / "participant-archives").glob("*.json"),
        ]
        for path in paths:
            count += 1
            if count > 20_000:
                errors.append(
                    {"owner": "participants", "error": "scope scan budget exhausted"}
                )
                return result, errors
            try:
                value = _archive_identity(path, 64 * 1024)
                archived = path.parent.name == "participant-archives"
                scope = value.get("scope", {}) if archived else value
                trial = scope.get("trial")
                if not isinstance(trial, str) or not trial:
                    raise ValueError("participant has no Trial identity")
                if archived:
                    packed = Path(os.path.normpath(path.parent / value["archive"]))
                    if not packed.is_relative_to(gateway / "sealed" / "participants"):
                        raise ValueError(
                            "participant archive is outside its owned spool"
                        )
                    evidence = [path, packed]
                else:
                    evidence = participant_evidence_paths(path.parent)
                result.setdefault(trial, []).append((gateway, evidence))
            except (OSError, ValueError, KeyError, TypeError) as error:
                errors.append(
                    {
                        "owner": str(path),
                        "error": type(error).__name__ + ": " + str(error)[:200],
                    }
                )
    return result, errors


def _paths(root, limit):
    paths = []
    if not root.is_dir():
        return paths
    for parent, directories, names in os.walk(root):
        if any((Path(parent) / name).is_symlink() for name in directories):
            raise ValueError("model checkpoint has a symlink directory")
        paths.extend(Path(parent) / name for name in names if not name.startswith("."))
        if len(paths) > limit:
            raise ValueError("model checkpoint scan budget exhausted")
    return paths


def publish_running_trial(row, local, cold, gateways, *, participants=None):
    from contextlib import nullcontext
    from harbor.content_development.running_checkpoint import (
        SCAN_FILES,
        checkpoint_root,
        publish_checkpoint,
    )
    from harbor.content_development.trial_archive import _archive_identity

    errors, files, candidates = [], [], []
    if participants is None:
        index, index_errors = participant_index(gateways)
        participants = index.get(row["id"], [])
        errors.extend(index_errors)
    pointer = checkpoint_root(cold, row["id"]) / "checkpoint.json"
    previous = _archive_identity(pointer, 64 * 1024 * 1024) if pointer.exists() else {}
    cursor = previous.get("model_cursor", "")
    for gateway in gateways:
        scope = trial_directory(gateway, row["id"])
        if not scope.is_dir():
            continue
        try:
            paths = _paths(scope, SCAN_FILES) + _paths(
                gateway / "sealed" / scope.name, SCAN_FILES
            )
            for path in paths:
                candidates.append(
                    (
                        str(
                            Path("model-evidence")
                            / gateway.name
                            / path.relative_to(gateway)
                        ),
                        path,
                        scope,
                    )
                )
        except (OSError, ValueError) as error:
            errors.append(
                {
                    "file": "model-evidence/" + gateway.name,
                    "error": type(error).__name__ + ": " + str(error)[:200],
                }
            )
    for gateway, evidence in participants:
        for path in evidence:
            candidates.append(
                (
                    str(
                        Path("model-evidence")
                        / gateway.name
                        / path.relative_to(gateway)
                    ),
                    path,
                    None,
                )
            )
    # Do not spend the capture window revisiting immutable segments already
    # committed. Large unfinished files remain candidates until their final cut.
    needed = []
    saved = previous.get("files", {})
    for relative, path, scope in candidates:
        try:
            info = path.stat(follow_symlinks=False)
            signature = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
            prior = saved.get(relative, {})
            if prior.get("complete") and prior.get("signature") == signature:
                continue
            needed.append((relative, path, scope))
        except OSError as error:
            errors.append({"file": relative, "error": str(error)[:200]})
    candidates = needed
    candidates.sort(key=lambda item: item[0])
    pivot = next((i for i, item in enumerate(candidates) if item[0] > cursor), 0)
    selected = (candidates[pivot:] + candidates[:pivot])[:SNAPSHOT_FILES]
    groups = {}
    for relative, path, scope in selected:
        groups.setdefault(scope, []).append((relative, path))
    lock_seconds = 0.0
    with tempfile.TemporaryDirectory(
        prefix="running-cut-", dir=local.parent
    ) as directory:
        snapshot = Path(directory)
        for scope, paths in groups.items():
            try:
                # Enumeration is outside the callback lock. At most 512 local
                # hardlinks and a tiny scope read occur under ownership.
                owner = (
                    scope_owner(scope, exclusive=True, nonblocking=True)
                    if scope
                    else nullcontext()
                )
                with owner:
                    started = time.monotonic()
                    if scope:
                        identity = json.loads((scope / "scope.json").read_bytes())
                        if identity != {
                            "trial": row["id"],
                            "publication": "committed-events",
                        }:
                            raise ValueError(
                                "model checkpoint scope differs from Trial"
                            )
                    for relative, path in paths:
                        try:
                            _link(snapshot, relative, path, files)
                        except (OSError, ValueError) as error:
                            errors.append(
                                {
                                    "file": relative,
                                    "error": type(error).__name__
                                    + ": "
                                    + str(error)[:200],
                                }
                            )
                    if scope:
                        lock_seconds += time.monotonic() - started
            except (OSError, ValueError) as error:
                errors.append(
                    {
                        "file": str(scope),
                        "error": type(error).__name__ + ": " + str(error)[:200],
                    }
                )
        return publish_checkpoint(
            row,
            local,
            cold,
            extra_files=files,
            capture_errors=errors,
            capture_status={
                "model_lock_seconds": lock_seconds,
                "model_snapshot_files": len(files),
                "model_snapshot_deferred": len(candidates) > SNAPSHOT_FILES,
            },
        )


def _link(snapshot, relative, source, files):
    if source.is_symlink():
        raise ValueError("running model checkpoint must contain owned regular files")
    target = snapshot / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    os.link(source, target, follow_symlinks=False)
    files.append((relative, target))
