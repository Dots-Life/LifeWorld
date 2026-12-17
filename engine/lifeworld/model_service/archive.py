"""Publish sealed evidence without holding a runtime lock across shared I/O."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from .blobs import scope_owner
from .dump import _publish_event, trial_directory, write_json


def _indexes(root, scope, trial):
    participants = [
        path
        for path in (root / "participant-archives").glob("*.json")
        if json.loads(path.read_bytes())["scope"]["trial"] == trial
    ]
    paths = (
        sorted(scope.glob("*/head.json"))
        + sorted(scope.glob("*/segments/*.json"))
        + sorted(participants)
    )
    signature = hashlib.sha256(
        b"".join(str(p.relative_to(root)).encode() + p.read_bytes() for p in paths)
    ).hexdigest()
    return signature, participants


def archive_trial_models(root, archive, trial):
    from harbor.content_development.trial_archive import copy_verified

    scope = trial_directory(root, trial)
    if not scope.is_dir():
        return False
    # A local hardlink snapshot takes ownership of immutable file contents.
    # The network copy holds no lock needed by model callbacks or compaction.
    with tempfile.TemporaryDirectory(prefix="cold-snapshot-", dir=root) as temporary:
        snapshot = Path(temporary)
        links = []
        identities = {}
        marker = scope / ".cold-archive.json"
        destination_root = archive / root.name
        with scope_owner(scope, exclusive=True, nonblocking=True):
            signature, participant_indexes = _indexes(root, scope, trial)
            if (
                marker.exists()
                and json.loads(marker.read_bytes())["signature"] == signature
            ):
                return False
            files = []
            for directory in (scope, root / "sealed" / scope.name):
                if directory.exists():
                    files.extend(
                        p
                        for p in directory.rglob("*")
                        if p.name not in {".archive.lock", ".cold-archive.json"}
                        and (p.is_symlink() or p.is_file())
                    )
            for index in participant_indexes:
                files.extend(
                    (
                        index,
                        Path(
                            os.path.normpath(
                                index.parent / json.loads(index.read_bytes())["archive"]
                            )
                        ),
                    )
                )
            if (root / "provenance.json").is_file():
                files.append(root / "provenance.json")
            for source in files:
                relative = source.relative_to(root)
                if source.is_symlink():
                    if source.readlink() != destination_root / relative:
                        raise ValueError("model archive link changed authority")
                    links.append(relative)
                    continue
                target = snapshot / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(source, target)
                stat = source.stat()
                identities[relative] = (stat.st_dev, stat.st_ino)
        manifest_path = destination_root / "manifests" / (scope.name + ".json")
        manifest = (
            json.loads(manifest_path.read_bytes())["files"]
            if manifest_path.exists()
            else {}
        )
        for relative in links:
            if (
                str(relative) not in manifest
                or not (destination_root / relative).is_file()
            ):
                raise ValueError("model archive lost committed evidence")
        for relative in identities:
            source = snapshot / relative
            manifest[str(relative)] = {
                "sha256": copy_verified(source, destination_root / relative),
                "bytes": source.stat().st_size,
            }
        manifest_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _publish_event(
            manifest_path,
            (
                json.dumps({"trial": trial, "signature": signature, "files": manifest})
                + "\n"
            ).encode(),
            replace=manifest_path.exists(),
        )
        with scope_owner(scope, exclusive=True, nonblocking=True):
            if _indexes(root, scope, trial)[0] != signature:
                # A late provider receipt or local compaction made a new cut.
                # Keep its complete local evidence for the next pass.
                return False
            for relative, identity in identities.items():
                source = root / relative
                if source.suffix != ".gz" or source.is_symlink():
                    continue
                stat = source.stat()
                if (stat.st_dev, stat.st_ino) != identity:
                    raise ValueError(
                        "immutable model evidence changed during publication"
                    )
                link = source.with_name("." + uuid4().hex + ".link")
                link.symlink_to(destination_root / relative)
                link.replace(source)
            write_json(marker, {"trial": trial, "signature": signature})
            return True
