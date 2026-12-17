"""Static quality checks for versioned World Package release manifests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from ..core.events import ENGINE_VERSION

WORLD_PACKAGE_SCHEMA_ID = "lifeworld.world-package"


def load_world_package_manifest(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid world package manifest: {source}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"world package manifest must be an object: {source}")
    return value


def validate_world_package_manifest(
    value: Mapping[str, Any], *, source: str = "world"
) -> list[str]:
    """Validate release metadata against the current engine ABI."""
    issues: list[str] = []
    if value.get("schema_id") != WORLD_PACKAGE_SCHEMA_ID:
        issues.append(f"{source}: schema_id must be {WORLD_PACKAGE_SCHEMA_ID}")
    if value.get("engine_version") != ENGINE_VERSION:
        issues.append(f"{source}: engine_version must remain {ENGINE_VERSION}")
    for key in ("package_id", "version"):
        if not str(value.get(key, "")).strip():
            issues.append(f"{source}: missing {key}")
    packs = value.get("base_packs")
    if not isinstance(packs, list) or not packs:
        issues.append(f"{source}: base_packs must be a non-empty list")
    else:
        for index, pack in enumerate(packs):
            if not isinstance(pack, dict) or not str(pack.get("ref", "")).strip():
                issues.append(f"{source}: base_packs[{index}] requires ref")
    return issues


def validate_current_world_packages(root: str | Path) -> list[str]:
    root = Path(root)
    issues: list[str] = []
    paths = sorted(root.glob("packages/world/*/*/package.json"))
    if not paths:
        return ["no World Package manifests found"]
    for path in paths:
        try:
            value = load_world_package_manifest(path)
        except ValueError as exc:
            issues.append(str(exc))
            continue
        issues.extend(validate_world_package_manifest(value, source=str(path)))
    return issues
