"""Versioned, offline content packages composed by Task Package.

A content package is an immutable definition.  The Task compiler resolves every
reference before a World starts, validates package-local files, and writes a
content digest into the composition lock.  No package lookup happens at runtime.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..actors.authority import (
    ActorAuthorityError,
    ActorRoleAuthorityCeiling,
)
from ..apps.package_schema import AppPackageError
from ..core.events import ENGINE_VERSION
from ..organization_processes import validate_organization_processes


WORLD_PACKAGE_SCHEMA_ID = "lifeworld.world-package"
PERSONA_PACKAGE_SCHEMA_ID = "lifeworld.persona-package"
ORGANIZATION_PACKAGE_SCHEMA_ID = "lifeworld.organization-package"
GEOGRAPHY_PACKAGE_SCHEMA_ID = "lifeworld.geography-package"

PACKAGE_SCHEMAS = {
    "world": WORLD_PACKAGE_SCHEMA_ID,
    "persona": PERSONA_PACKAGE_SCHEMA_ID,
    "organization": ORGANIZATION_PACKAGE_SCHEMA_ID,
    "geography": GEOGRAPHY_PACKAGE_SCHEMA_ID,
}
_PACKAGE_REF = re.compile(
    r"^(world|persona|organization|geography)://"
    r"([a-z0-9][a-z0-9._-]*)@([a-zA-Z0-9][a-zA-Z0-9._-]*)$"
)
_DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "packages" / "team-v1"

PRIVATE_REFERENCE_TARGETS = {
    "asset",
    "employment",
    "identity",
    "information_source",
    "institution",
    "inventory",
    "market",
    "network_layer",
    "network_node",
    "offer",
    "organization",
    "place",
    "product",
    "resource",
    "sku",
    "worker",
}


def content_package_root() -> Path:
    """Return the immutable, offline package registry selected for compilation."""

    configured = os.environ.get("LIFEWORLD_CONTENT_PACKAGE_ROOT", "").strip()
    return Path(configured).resolve() if configured else _DEFAULT_ROOT.resolve()


def _read_object(path: Path, *, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AppPackageError(f"invalid {label} JSON: {path}") from exc
    if not isinstance(value, dict):
        raise AppPackageError(f"{label} must be an object: {path}")
    return value


def _owned_path(
    root: Path,
    value: Any,
    *,
    label: str,
    directory: bool = False,
) -> Path:
    relative = str(value or "").strip()
    if not relative or Path(relative).is_absolute():
        raise AppPackageError(f"{label} must be a non-empty relative path")
    root = root.resolve()
    path = (root / relative).resolve()
    if root not in path.parents:
        raise AppPackageError(f"{label} escapes its package root: {relative}")
    exists = path.is_dir() if directory else path.is_file()
    if not exists or path.is_symlink():
        raise AppPackageError(f"{label} is unavailable: {relative}")
    return path


def _directory_digest(root: Path) -> str:
    digest = hashlib.sha256()
    files = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise AppPackageError(f"content packages cannot contain symlinks: {path}")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            files.append(path)
    for path in sorted(files, key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        content = path.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _string_list(value: Any, *, label: str, non_empty: bool = False) -> list[str]:
    rows = value or []
    if not isinstance(rows, list) or not all(
        isinstance(item, str) and item.strip() for item in rows
    ):
        raise AppPackageError(f"{label} must contain non-empty strings")
    result = [item.strip() for item in rows]
    if non_empty and not result:
        raise AppPackageError(f"{label} must not be empty")
    if len(set(result)) != len(result):
        raise AppPackageError(f"{label} cannot contain duplicates")
    return result


def _exact_fields(value: dict[str, Any], allowed: set[str], *, label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise AppPackageError(f"unknown {label} fields: {unknown}")


@dataclass(frozen=True)
class LoadedContentPackage:
    kind: str
    reference: str
    root: Path
    manifest: dict[str, Any]
    content_digest: str

    @property
    def package_id(self) -> str:
        return str(self.manifest["package_id"])

    @property
    def version(self) -> str:
        return str(self.manifest["version"])

    def component(self, field: str, *, required: bool = False) -> dict[str, Any] | None:
        relative = self.manifest.get(field)
        if not relative:
            if required:
                raise AppPackageError(f"{self.reference} requires {field}")
            return None
        return _read_object(
            _owned_path(self.root, relative, label=f"{self.kind}.{field}"),
            label=f"{self.kind}.{field}",
        )

    def directory(self, field: str) -> Path | None:
        relative = self.manifest.get(field)
        if not relative:
            return None
        return _owned_path(
            self.root,
            relative,
            label=f"{self.kind}.{field}",
            directory=True,
        )

    def lock_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref": self.reference,
            "package_id": self.package_id,
            "version": self.version,
            "content_digest": self.content_digest,
            **(
                {"release_id": self.manifest["release_id"]}
                if self.kind == "persona"
                else {}
            ),
        }


def _validate_world(manifest: dict[str, Any]) -> None:
    _exact_fields(
        manifest,
        {
            "schema_id",
            "engine_version",
            "package_id",
            "version",
            "description",
            "base_packs",
            "datasets",
            "organization_dependencies",
        },
        label="World Package",
    )
    rows = manifest.get("base_packs")
    if not isinstance(rows, list) or not rows:
        raise AppPackageError("World Package base_packs must be a non-empty list")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise AppPackageError("World Package base_packs entries must be objects")
        _exact_fields(row, {"ref", "selectors"}, label="World Package base pack")
        ref = str(row.get("ref", "")).strip()
        if not ref or ref in seen:
            raise AppPackageError("World Package base pack refs must be unique")
        selectors = row.get("selectors") or {}
        if not isinstance(selectors, dict):
            raise AppPackageError("World Package base pack selectors must be an object")
        _exact_fields(selectors, {"regions", "domains"}, label="World selector")
        for key in ("regions", "domains"):
            _string_list(selectors.get(key), label=f"World selector.{key}")
        seen.add(ref)


def _validate_persona(root: Path, manifest: dict[str, Any]) -> None:
    from .persona_schema import validate_strategy
    from ..core.package_identity import valid_package_id

    _exact_fields(
        manifest,
        {
            "schema_id",
            "engine_version",
            "package_id",
            "release_id",
            "version",
            "display_name",
            "description",
            "persona",
            "strategy",
            "world_overlay",
            "filesystem",
            "initial_facts",
        },
        label="Persona Package",
    )
    if not valid_package_id(manifest.get("release_id")):
        raise AppPackageError(
            "Persona release_id must be a portable ASCII publication ID"
        )
    if (
        not isinstance(manifest.get("display_name"), str)
        or not manifest["display_name"].strip()
    ):
        raise AppPackageError("Persona display_name must be non-empty")
    persona = _read_object(
        _owned_path(root, manifest.get("persona"), label="Persona persona"),
        label="Persona persona",
    )
    from ..actors.authority import validate_actor_identifier

    try:
        validate_actor_identifier(persona.get("persona_id"), "Persona persona_id")
    except (TypeError, ValueError) as error:
        raise AppPackageError(str(error)) from error
    if (
        not isinstance(persona.get("identity"), dict)
        or not str(persona["identity"].get("name", "")).strip()
    ):
        raise AppPackageError("Persona requires identity.name")
    forbidden = {
        "principal",
        "actor_package_ref",
        "policy_ref",
        "authority",
        "projection",
        "scenario",
        "role_ref",
    } & set(persona)
    if forbidden:
        raise AppPackageError(
            f"Persona facts cannot declare runtime roles or grants: {sorted(forbidden)}"
        )
    validate_strategy(manifest.get("strategy"))
    if manifest.get("world_overlay"):
        _owned_path(root, manifest["world_overlay"], label="Persona world_overlay")
    if "initial_facts" in manifest:
        from ..plugins.initialization import fact_definitions

        definitions = _read_object(
            _owned_path(root, manifest["initial_facts"], label="Persona initial_facts"),
            label="Persona initial_facts",
        )
        fact_definitions(definitions)
    filesystem = manifest.get("filesystem") or {}
    if not isinstance(filesystem, dict):
        raise AppPackageError("Persona filesystem must be an object")
    _exact_fields(
        filesystem,
        {"base_pack", "base_pack_digest", "overlay"},
        label="Persona filesystem",
    )
    if filesystem and not str(filesystem.get("base_pack", "")).strip():
        raise AppPackageError("Persona filesystem requires base_pack")
    if filesystem and not re.fullmatch(
        r"[0-9a-f]{64}", str(filesystem.get("base_pack_digest", ""))
    ):
        raise AppPackageError("Persona filesystem requires an exact base_pack_digest")
    if filesystem.get("overlay"):
        _owned_path(
            root,
            filesystem["overlay"],
            label="Persona filesystem overlay",
            directory=True,
        )


def _validate_role(value: Any, *, package_ref: str) -> None:
    if not isinstance(value, dict):
        raise AppPackageError(f"{package_ref}: actor roles must be objects")
    _exact_fields(
        value,
        {
            "role_id",
            "actor_kinds",
            "authority_ceiling",
            "default_attributes",
            "default_projection",
        },
        label=f"{package_ref} actor role",
    )
    if not str(value.get("role_id", "")).strip():
        raise AppPackageError(f"{package_ref}: actor role requires role_id")
    _string_list(
        value.get("actor_kinds"),
        label=f"{package_ref} actor_kinds",
        non_empty=True,
    )
    try:
        ActorRoleAuthorityCeiling.from_dict(
            value.get("authority_ceiling"),
            label=f"{package_ref} authority_ceiling",
        )
    except ActorAuthorityError as exc:
        raise AppPackageError(str(exc)) from exc
    if not isinstance(value.get("default_attributes") or {}, dict):
        raise AppPackageError(f"{package_ref}: default_attributes must be an object")
    if "availability" in value.get("default_attributes", {}):
        from ..actors.availability import schedule

        try:
            schedule(value["default_attributes"]["availability"])
        except ValueError as exc:
            raise AppPackageError(f"{package_ref}: {exc}") from exc
    projection = value.get("default_projection") or {}
    if not isinstance(projection, dict):
        raise AppPackageError(f"{package_ref}: default_projection must be an object")
    allowed_projection = {
        "subject_refs",
        "area_refs",
        "jurisdiction_refs",
        "organization_refs",
        "institution_refs",
        "route_refs",
        "resource_patterns",
        "allow_public",
        "allowed_fields",
        "denied_fields",
    }
    _exact_fields(projection, allowed_projection, label=f"{package_ref} projection")
    for field in allowed_projection - {"allow_public"}:
        _string_list(projection.get(field), label=f"{package_ref} projection.{field}")
    if "allow_public" in projection and not isinstance(
        projection["allow_public"], bool
    ):
        raise AppPackageError(f"{package_ref}: projection.allow_public must be boolean")


def _validate_organization(
    root: Path, manifest: dict[str, Any], reference: str
) -> None:
    _exact_fields(
        manifest,
        {
            "schema_id",
            "engine_version",
            "package_id",
            "version",
            "description",
            "world_overlay",
            "actor_roles",
            "app_dependencies",
            "organization_dependencies",
            "data_views",
            "processes",
            "initial_facts",
        },
        label="Organization Package",
    )
    _owned_path(
        root,
        manifest.get("world_overlay"),
        label="Organization Package world_overlay",
    )
    if "initial_facts" in manifest:
        from ..plugins.initialization import fact_definitions

        facts = _read_object(
            _owned_path(
                root, manifest["initial_facts"], label="Organization initial_facts"
            ),
            label="Organization initial_facts",
        )
        for subject, definitions in facts.items():
            if not subject or subject != subject.strip() or any(mark in subject for mark in "*?[]"):
                raise AppPackageError(
                    "Organization initial facts require an exact subject reference"
                )
            # Subject kind comes from the source contract. Assembly checks the
            # actual organization owned by this package, independently of how
            # that organization's identifier is spelled.
            fact_definitions(definitions)
    from ..datasets.plan import normalize_views

    normalize_views(manifest.get("data_views", {}), path=reference + "/data_views")
    if manifest.get("processes"):
        process_path = _owned_path(
            root,
            manifest["processes"],
            label="Organization Package processes",
        )
        processes = _read_object(process_path, label="Organization processes")
        validate_organization_processes(processes, reference=reference)
    roles = manifest.get("actor_roles") or []
    if not isinstance(roles, list):
        raise AppPackageError("Organization Package actor_roles must be a list")
    for role in roles:
        _validate_role(role, package_ref=reference)
    role_ids = [str(role["role_id"]) for role in roles]
    if len(set(role_ids)) != len(role_ids):
        raise AppPackageError(f"{reference}: duplicate actor role IDs")
    _string_list(
        manifest.get("app_dependencies"),
        label=f"{reference} app_dependencies",
    )


def _validate_geography(root: Path, manifest: dict[str, Any], reference: str) -> None:
    from ..geography.schema import GeographyBundleError, validate_geography_bundle

    _exact_fields(
        manifest,
        {
            "schema_id",
            "engine_version",
            "package_id",
            "version",
            "description",
            "geography",
        },
        label="Geography Package",
    )
    if not str(manifest.get("description", "")).strip():
        raise AppPackageError(f"{reference}: description must be non-empty")
    bundle = _read_object(
        _owned_path(root, manifest.get("geography"), label="Geography Package bundle"),
        label="Geography Package bundle",
    )
    try:
        validate_geography_bundle(bundle)
    except GeographyBundleError as exc:
        raise AppPackageError(str(exc)) from exc


def resolve_content_package(
    reference: str,
    *,
    expected_kind: str | None = None,
) -> LoadedContentPackage:
    reference = str(reference or "").strip()
    match = _PACKAGE_REF.fullmatch(reference)
    if not match:
        raise AppPackageError(
            "content package ref must be "
            "world|persona|organization|geography://<package-id>@<version>"
        )
    kind, package_id, version = match.groups()
    if expected_kind and kind != expected_kind:
        raise AppPackageError(f"expected {expected_kind} package, got {reference}")
    if kind == "organization":
        from ..plugins.source_registry import resolve_component

        root = resolve_component(kind, package_id, version)
    else:
        root = (content_package_root() / kind / package_id / version).resolve()
    if not root.is_dir() or root.is_symlink():
        raise AppPackageError(f"content package is not installed: {reference}")
    return load_content_package_directory(root, reference=reference)


def load_content_package_directory(
    root: str | Path, *, reference: str | None = None
) -> LoadedContentPackage:
    """Validate an author checkout using the same contract as registry resolution."""
    root = Path(root).resolve()
    manifest = _read_object(root / "package.json", label="content package")
    schema = manifest.get("schema_id")
    kinds = [kind for kind, schema_id in PACKAGE_SCHEMAS.items() if schema_id == schema]
    if len(kinds) != 1:
        raise AppPackageError("unsupported content package schema")
    kind = kinds[0]
    package_id, version = manifest.get("package_id"), manifest.get("version")
    reference_version = manifest.get("release_id") if kind == "persona" else version
    actual_reference = f"{kind}://{package_id}@{reference_version}"
    if not _PACKAGE_REF.fullmatch(actual_reference) or (
        reference is not None and reference != actual_reference
    ):
        raise AppPackageError("content package identity disagrees with reference")
    reference = actual_reference
    common = {
        "schema_id": PACKAGE_SCHEMAS[kind],
        "engine_version": ENGINE_VERSION,
        "package_id": package_id,
        "version": version,
    }
    for field, expected in common.items():
        if manifest.get(field) != expected:
            raise AppPackageError(f"{reference}: {field} must be {expected!r}")
    if kind == "world":
        _validate_world(manifest)
    elif kind == "persona":
        _validate_persona(root, manifest)
    elif kind == "organization":
        _validate_organization(root, manifest, reference)
    elif kind == "geography":
        _validate_geography(root, manifest, reference)
    return LoadedContentPackage(
        kind=kind,
        reference=reference,
        root=root,
        manifest=deepcopy(manifest),
        content_digest=_directory_digest(root),
    )


def resolve_package_list(value: Any, *, kind: str) -> tuple[LoadedContentPackage, ...]:
    rows = value or []
    if not isinstance(rows, list):
        raise AppPackageError(f"Task {kind} packages must be a list")
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise AppPackageError(f"Task {kind} package entries must be objects")
        _exact_fields(row, {"ref"}, label=f"Task {kind} package")
        package = resolve_content_package(row.get("ref"), expected_kind=kind)
        if package.reference in seen:
            raise AppPackageError(f"duplicate package reference: {package.reference}")
        seen.add(package.reference)
        result.append(package)
    return tuple(result)


def geography_package_catalog() -> dict[str, Any]:
    """List immutable geography releases with their exact Task selection locks."""

    root = content_package_root() / "geography"
    rows: list[dict[str, Any]] = []
    if not root.is_dir():
        return {"schema_id": "lifeworld.geography-catalog", "packages": rows}
    for manifest_path in sorted(root.glob("*/*/package.json")):
        package = load_content_package_directory(
            manifest_path.parent,
            reference=(
                f"geography://{manifest_path.parent.parent.name}@"
                f"{manifest_path.parent.name}"
            ),
        )
        bundle = package.component("geography", required=True)
        assert bundle is not None
        geography_manifest = bundle["manifest"]
        nodes = bundle["nodes"].values()
        latitudes = [float(node["lat"]) for node in nodes]
        longitudes = [float(node["lon"]) for node in nodes]
        places = bundle["places"].values()
        districts = sorted(
            {
                str(place["district"]).strip()
                for place in places
                if isinstance(place.get("district"), str) and place["district"].strip()
            }
        )
        transit = bundle.get("transit") or {}
        rows.append(
            {
                "package_id": package.package_id,
                "version": package.version,
                "ref": package.reference,
                "description": package.manifest["description"],
                "content_digest": package.content_digest,
                "bundle_digest": geography_manifest["content_digest"],
                "bundle_id": geography_manifest["bundle_id"],
                "city": {
                    "id": geography_manifest["city_id"],
                    "name": geography_manifest["city_name"],
                    "districts": districts,
                },
                "mode": geography_manifest["mode"],
                "provenance": deepcopy(geography_manifest.get("provenance")),
                "bounds": {
                    "south": min(latitudes),
                    "west": min(longitudes),
                    "north": max(latitudes),
                    "east": max(longitudes),
                },
                "counts": {
                    "nodes": len(bundle["nodes"]),
                    "links": len(bundle["links"]),
                    "places": len(bundle["places"]),
                    "buildings": len((bundle.get("map") or {}).get("buildings") or []),
                    "transit_stops": len(transit.get("stops") or {}),
                    "transit_routes": len(transit.get("routes") or {}),
                },
                "source_files": {
                    "notes": (package.root / "SOURCE.md").is_file(),
                    "snapshot_manifest": (
                        package.root / "sources/source-manifest.json"
                    ).is_file(),
                },
                "selection": package.lock_dict(),
            }
        )
    return {
        "schema_id": "lifeworld.geography-catalog",
        "engine_version": ENGINE_VERSION,
        "packages": rows,
    }
