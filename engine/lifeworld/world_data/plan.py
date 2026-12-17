"""Resolve and validate the data-layer plan embedded in an Engine Bundle."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..apps.package_schema import AppPackageError
from .packs import resolve_world_data_pack
from .schema import (
    ENGINE_VERSION,
    WORLD_DATA_PLAN_SCHEMA_ID,
    content_digest,
    normalize_overlay,
)


def _selectors(value: Any) -> dict[str, list[str]]:
    value = value or {}
    if not isinstance(value, dict):
        raise AppPackageError("World Data Pack selectors must be an object")
    unknown = sorted(set(value) - {"regions", "domains"})
    if unknown:
        raise AppPackageError(f"unknown World Data Pack selectors: {unknown}")
    result: dict[str, list[str]] = {}
    for field in ("regions", "domains"):
        rows = value.get(field) or []
        if not isinstance(rows, list) or not all(
            isinstance(item, str) and item for item in rows
        ):
            raise AppPackageError(
                f"World Data Pack selectors.{field} must contain strings"
            )
        result[field] = list(rows)
    return result


def _validated_selectors(loaded, selectors: Any) -> dict[str, list[str]]:
    result = _selectors(selectors)
    for field in ("regions", "domains"):
        declared = set(loaded.manifest.get(field) or [])
        unknown = sorted(set(result[field]) - declared)
        if unknown:
            raise AppPackageError(
                f"World Data Pack {loaded.reference} does not declare "
                f"{field}: {unknown}"
            )
    return result


def _validate_header(value: dict[str, Any], *, context: str) -> None:
    if (
        value.get("engine_version") != ENGINE_VERSION
        or value.get("schema_id") != WORLD_DATA_PLAN_SCHEMA_ID
    ):
        raise AppPackageError(
            f"{context} must use engine_version={ENGINE_VERSION} and "
            f"schema_id={WORLD_DATA_PLAN_SCHEMA_ID}"
        )


def resolve_world_data_plan(
    value: dict[str, Any] | None,
    *,
    persona_overlay: dict[str, Any] | None,
    task_overlay: dict[str, Any] | None,
    organization_overlays: list[dict[str, Any]] | None = None,
    allow_empty_base_packs: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AppPackageError("world_data must be an explicit object")
    value = deepcopy(value)
    allowed = {"engine_version", "schema_id", "base_packs"}
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise AppPackageError(f"unknown world_data fields: {unknown}")
    if value:
        value.setdefault("engine_version", ENGINE_VERSION)
        value.setdefault("schema_id", WORLD_DATA_PLAN_SCHEMA_ID)
        _validate_header(value, context="world_data")
    rows = value.get("base_packs")
    if not isinstance(rows, list) or (not rows and not allow_empty_base_packs):
        raise AppPackageError("world_data.base_packs must be a non-empty list")
    packs = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise AppPackageError("world_data.base_packs entries must be objects")
        unknown_pack_fields = sorted(set(row) - {"ref", "selectors"})
        if unknown_pack_fields:
            raise AppPackageError(
                f"unknown world_data.base_packs fields: {unknown_pack_fields}"
            )
        reference = str(row.get("ref", "")).strip()
        if reference in seen:
            raise AppPackageError(f"duplicate World Data Pack reference: {reference}")
        loaded = resolve_world_data_pack(reference)
        selectors = _validated_selectors(loaded, row.get("selectors"))
        packs.append(loaded.lock_dict(selectors))
        seen.add(reference)
    resolved = {
        "engine_version": ENGINE_VERSION,
        "schema_id": WORLD_DATA_PLAN_SCHEMA_ID,
        "base_packs": packs,
        "organization_overlays": [
            normalize_overlay(overlay, expected_scope="organization")
            for overlay in (organization_overlays or [])
        ],
        "persona_overlay": normalize_overlay(persona_overlay, expected_scope="persona"),
        "task_overlay": normalize_overlay(task_overlay, expected_scope="task"),
    }
    resolved["content_digest"] = content_digest(resolved)
    return resolved


def validate_resolved_world_data_plan(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AppPackageError("Engine Bundle world_data must be an object")
    allowed = {
        "engine_version",
        "schema_id",
        "base_packs",
        "organization_overlays",
        "persona_overlay",
        "task_overlay",
        "content_digest",
    }
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise AppPackageError(f"unknown resolved world_data fields: {unknown}")
    _validate_header(value, context="Engine Bundle world_data")
    packs = value.get("base_packs")
    if not isinstance(packs, list) or not packs:
        raise AppPackageError("resolved world_data requires base_packs")
    normalized_packs = []
    for row in packs:
        if not isinstance(row, dict):
            raise AppPackageError("resolved World Data Pack entry must be an object")
        allowed_lock = {"ref", "pack_id", "version", "content_digest", "selectors"}
        unknown_lock = sorted(set(row) - allowed_lock)
        if unknown_lock:
            raise AppPackageError(
                f"unknown resolved World Data Pack fields: {unknown_lock}"
            )
        loaded = resolve_world_data_pack(str(row.get("ref", "")))
        if loaded.content_digest != row.get("content_digest"):
            raise AppPackageError(
                f"World Data Pack changed after compilation: {loaded.reference}"
            )
        selectors = _validated_selectors(loaded, row.get("selectors"))
        expected_lock = loaded.lock_dict(selectors)
        if row != expected_lock:
            raise AppPackageError(
                f"World Data Pack lock is not canonical: {loaded.reference}"
            )
        normalized_packs.append(expected_lock)
    result = {
        "engine_version": ENGINE_VERSION,
        "schema_id": WORLD_DATA_PLAN_SCHEMA_ID,
        "base_packs": normalized_packs,
        "organization_overlays": [
            normalize_overlay(overlay, expected_scope="organization")
            for overlay in (value.get("organization_overlays") or [])
        ],
        "persona_overlay": normalize_overlay(
            value.get("persona_overlay"), expected_scope="persona"
        ),
        "task_overlay": normalize_overlay(
            value.get("task_overlay"), expected_scope="task"
        ),
    }
    expected = str(value.get("content_digest", ""))
    result["content_digest"] = content_digest(result)
    if expected != result["content_digest"]:
        raise AppPackageError("Engine Bundle world_data digest mismatch")
    return result
