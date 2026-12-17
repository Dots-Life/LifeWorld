"""Offline World Data Pack discovery, digest verification, and shard loading."""

from __future__ import annotations

import hashlib
import json
import os
import re
from copy import deepcopy
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import shutil
from pathlib import Path
from typing import Any

from ..apps.package_schema import AppPackageError
from .schema import (
    ENGINE_VERSION,
    WORLD_DATA_PACK_SCHEMA_ID,
    WORLD_DATA_SHARD_SCHEMA_ID,
    content_digest,
    normalize_operation,
    normalize_provenance,
)


_PACK_CONTEXT: ContextVar[Path | None] = ContextVar("world_data_root", default=None)
_PACK_REF = re.compile(r"^world-data://([a-z0-9][a-z0-9._-]*)@([a-zA-Z0-9._-]+)$")


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AppPackageError(f"invalid World Data Pack JSON: {path}") from exc
    if not isinstance(value, dict):
        raise AppPackageError(f"World Data Pack file must be an object: {path}")
    return value


def _owned_file(root: Path, relative: str) -> Path:
    if not relative or Path(relative).is_absolute():
        raise AppPackageError("World Data Pack shard paths must be relative")
    root = root.resolve()
    target = (root / relative).resolve()
    if root not in target.parents or not target.is_file():
        raise AppPackageError(f"World Data Pack shard is unavailable: {relative}")
    return target


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_digest(path: Path, expected: str) -> None:
    expected = str(expected).strip().lower()
    if len(expected) != 64 or _file_sha256(path) != expected:
        raise AppPackageError(f"World Data Pack digest mismatch: {path.name}")


@dataclass(frozen=True)
class LoadedWorldDataPack:
    reference: str
    root: Path
    manifest: dict[str, Any]
    content_digest: str

    def lock_dict(self, selectors: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "ref": self.reference,
            "pack_id": self.manifest["pack_id"],
            "version": self.manifest["version"],
            "content_digest": self.content_digest,
            "selectors": deepcopy(selectors or {}),
        }

    def load_operations(
        self, selectors: dict[str, Any] | None = None
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        selectors = selectors or {}
        selected_regions = set(selectors.get("regions") or [])
        selected_domains = set(selectors.get("domains") or [])
        defaults = normalize_provenance(self.manifest.get("default_provenance"))
        operations: list[dict[str, Any]] = []
        for row in self.manifest["shards"]:
            shard_regions = set(row.get("regions") or [])
            shard_domains = set(row.get("domains") or [])
            if (
                selected_regions
                and shard_regions
                and not selected_regions & shard_regions
            ):
                continue
            if (
                selected_domains
                and shard_domains
                and not selected_domains & shard_domains
            ):
                continue
            path = _owned_file(self.root, str(row["path"]))
            _validate_digest(path, str(row["sha256"]))
            shard = _read_object(path)
            unknown_shard = sorted(
                set(shard) - {"engine_version", "schema_id", "operations"}
            )
            if unknown_shard:
                raise AppPackageError(
                    f"unknown World Data shard fields in {path}: {unknown_shard}"
                )
            if (
                shard.get("engine_version") != ENGINE_VERSION
                or shard.get("schema_id") != WORLD_DATA_SHARD_SCHEMA_ID
            ):
                raise AppPackageError(f"unsupported World Data shard: {path}")
            records = shard.get("operations") or []
            if not isinstance(records, list):
                raise AppPackageError(
                    f"World Data shard operations must be a list: {path}"
                )
            operations.extend(
                normalize_operation(
                    operation,
                    default_provenance=defaults,
                    pack=True,
                )
                for operation in records
            )
        dynamics = {}
        descriptor = self.manifest.get("dynamics")
        if descriptor:
            path = _owned_file(self.root, str(descriptor["path"]))
            _validate_digest(path, str(descriptor["sha256"]))
            dynamics = _read_object(path)
        return operations, dynamics

def _pack_root() -> Path:
    selected = _PACK_CONTEXT.get()
    if selected is not None:
        return selected
    configured = os.environ.get("LIFEWORLD_WORLD_DATA_ROOT", "").strip()
    if configured:
        return Path(configured).resolve()
    from ..task_package.content_packages import content_package_root

    return content_package_root() / "world-data"


@contextmanager
def world_data_source(root: Path | None):
    token = _PACK_CONTEXT.set(
        Path(root).resolve() if root is not None else _pack_root()
    )
    try:
        yield _PACK_CONTEXT.get()
    finally:
        _PACK_CONTEXT.reset(token)


def materialize_world_data(plan: dict, destination: Path, *, source_root=None) -> None:
    """Freeze selected data beside the private Engine bundle, outside its image."""
    destination.mkdir(parents=True, exist_ok=True)
    with world_data_source(source_root):
        for entry in plan["base_packs"]:
            pack = resolve_world_data_pack(entry["ref"])
            if pack.content_digest != entry["content_digest"]:
                raise AppPackageError(
                    f"World Data Pack changed before materialization: {pack.reference}"
                )
            target = destination / pack.manifest["pack_id"] / pack.manifest["version"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(pack.root, target)
            frozen = load_world_data_pack(target, reference=pack.reference)
            if frozen.content_digest != pack.content_digest:
                raise AppPackageError("World Data Pack changed while being frozen")


def load_world_data_pack(
    root: str | Path, *, reference: str = ""
) -> LoadedWorldDataPack:
    root = Path(root).resolve()
    manifest = _read_object(root / "manifest.json")
    allowed = {
        "schema_id",
        "engine_version",
        "pack_id",
        "version",
        "generated_at",
        "regions",
        "domains",
        "license",
        "default_provenance",
        "shards",
        "dynamics",
        "catalog",
    }
    unknown = sorted(set(manifest) - allowed)
    if unknown:
        raise AppPackageError(f"unknown World Data Pack manifest fields: {unknown}")
    if manifest.get("schema_id") != WORLD_DATA_PACK_SCHEMA_ID:
        raise AppPackageError("unsupported World Data Pack schema_id")
    if manifest.get("engine_version") != ENGINE_VERSION:
        raise AppPackageError(
            f"World Data Pack engine_version must be {ENGINE_VERSION}"
        )
    for field in ("pack_id", "version", "generated_at"):
        if not str(manifest.get(field, "")).strip():
            raise AppPackageError(f"World Data Pack requires {field}")
    for field in ("regions", "domains"):
        rows = manifest.get(field)
        if not isinstance(rows, list) or not all(
            isinstance(item, str) and item for item in rows
        ):
            raise AppPackageError(f"World Data Pack {field} must contain strings")
    license_value = manifest.get("license")
    if (
        not isinstance(license_value, dict)
        or not str(license_value.get("id", "")).strip()
    ):
        raise AppPackageError("World Data Pack requires license.id")
    normalize_provenance(manifest.get("default_provenance"))
    shards = manifest.get("shards")
    if not isinstance(shards, list):
        raise AppPackageError("World Data Pack shards must be a list")
    for shard in shards:
        if not isinstance(shard, dict):
            raise AppPackageError("World Data Pack shard descriptors must be objects")
        unknown_shard = sorted(set(shard) - {"path", "sha256", "regions", "domains"})
        if unknown_shard:
            raise AppPackageError(
                f"unknown World Data Pack shard fields: {unknown_shard}"
            )
        if not str(shard.get("path", "")).strip():
            raise AppPackageError("World Data Pack shard requires path and sha256")
        for field in ("regions", "domains"):
            selected = shard.get(field) or []
            if not isinstance(selected, list) or not all(
                isinstance(item, str) and item for item in selected
            ):
                raise AppPackageError(
                    f"World Data Pack shard {field} must contain strings"
                )
            undeclared = sorted(set(selected) - set(manifest[field]))
            if undeclared:
                raise AppPackageError(
                    f"World Data Pack shard has undeclared {field}: {undeclared}"
                )
        path = _owned_file(root, str(shard["path"]))
        _validate_digest(path, str(shard.get("sha256", "")))

    for artifact_kind in ("dynamics", "catalog"):
        if not manifest.get(artifact_kind):
            continue
        descriptor = manifest[artifact_kind]
        if not isinstance(descriptor, dict):
            raise AppPackageError(f"World Data Pack {artifact_kind} must be an object")
        unknown_artifact = sorted(set(descriptor) - {"path", "sha256"})
        if unknown_artifact:
            raise AppPackageError(
                f"unknown World Data Pack {artifact_kind} fields: {unknown_artifact}"
            )
        path = _owned_file(root, str(descriptor.get("path", "")))
        _validate_digest(path, str(descriptor.get("sha256", "")))
    if manifest.get("catalog"):
        from lifeworld.content.shared import validate_catalog

        validate_catalog(_read_object(_owned_file(root, manifest["catalog"]["path"])))
    reference = reference or (
        f"world-data://{manifest['pack_id']}@{manifest['version']}"
    )
    return LoadedWorldDataPack(
        reference,
        root,
        deepcopy(manifest),
        content_digest(manifest),
    )


def resolve_world_data_pack(reference: str) -> LoadedWorldDataPack:
    reference = str(reference).strip()
    match = _PACK_REF.fullmatch(reference)
    if not match:
        raise AppPackageError(
            "World Data Pack ref must be world-data://<pack-id>@<version>"
        )
    pack_id, version = match.groups()
    root = _pack_root() / pack_id / version
    loaded = load_world_data_pack(root, reference=reference)
    if loaded.manifest["pack_id"] != pack_id or loaded.manifest["version"] != version:
        raise AppPackageError(
            f"World Data Pack ref does not match manifest: {reference}"
        )
    return loaded
