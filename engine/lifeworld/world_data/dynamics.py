"""Deterministic merge of Base Pack, persona, and Task process declarations."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..apps.package_schema import AppPackageError
from .schema import content_digest


WORLD_DYNAMICS_SCHEMA_ID = "lifeworld.world-dynamics"
WORLD_DYNAMICS_OVERLAY_SCHEMA_ID = "lifeworld.world-dynamics-overlay"


def _deep_merge(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(left)
    for key, value in right.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def _merge_profiles(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Named external profiles compose across packages; never replace a list."""
    if not isinstance(right, dict):
        raise AppPackageError("world dynamics profiles must be an object")
    result = _deep_merge(
        left,
        {
            key: value
            for key, value in right.items()
            if key != "external_driver_profiles"
        },
    )
    if "external_driver_profiles" in right:
        rows = right["external_driver_profiles"]
        if not isinstance(rows, list):
            raise AppPackageError("external_driver_profiles must be an array")
        combined = deepcopy(left.get("external_driver_profiles", []))
        seen = {row["profile_ref"] for row in combined}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("profile_ref"), str):
                raise AppPackageError("external driver profile requires profile_ref")
            ref = row["profile_ref"]
            if not ref.startswith("scenario-profile:") or ref == "scenario-profile:":
                raise AppPackageError(
                    "external driver profile requires scenario-profile namespace"
                )
            if ref in seen:
                raise AppPackageError(f"duplicate external driver profile_ref: {ref}")
            seen.add(ref)
            combined.append(deepcopy(row))
        result["external_driver_profiles"] = sorted(
            combined, key=lambda row: row["profile_ref"]
        )
    return result


def _process_rows(value: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for row in value.get("macro_drivers") or []:
        if not isinstance(row, dict):
            raise AppPackageError("world dynamics macro drivers must be objects")
        item = deepcopy(row)
        item.setdefault("kind", "macro_signal")
        rows.append(item)
    for row in value.get("background_processes") or []:
        if not isinstance(row, dict):
            raise AppPackageError("world dynamics processes must be objects")
        rows.append(deepcopy(row))
    return rows


def merge_world_dynamics(
    layers: list[tuple[str, str, dict[str, Any]]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Merge dynamics once, before SimulationHost receives any process."""

    profiles: dict[str, Any] = {}
    processes: dict[str, dict[str, Any]] = {}
    process_sources: dict[str, str] = {}
    summaries: list[dict[str, Any]] = []
    for layer_id, layer_kind, declaration in layers:
        declaration = deepcopy(declaration or {})
        if not declaration:
            continue
        schema_id = declaration.get("schema_id")
        changed: list[str] = []
        if schema_id == WORLD_DYNAMICS_SCHEMA_ID:
            profiles = _merge_profiles(profiles, declaration.get("profiles", {}))
            for process in _process_rows(declaration):
                process_id = str(process.get("process_id", "")).strip()
                if not process_id:
                    raise AppPackageError("world dynamics process requires process_id")
                if process_id in processes:
                    raise AppPackageError(
                        f"duplicate process_id {process_id!r} across full dynamics declarations; use an explicit expected_digest overlay"
                    )
                processes[process_id] = process
                process_sources[process_id] = layer_id
                changed.append(process_id)
        elif schema_id == WORLD_DYNAMICS_OVERLAY_SCHEMA_ID:
            profiles = _merge_profiles(profiles, declaration.get("profiles", {}))
            operations = declaration.get("operations") or []
            if not isinstance(operations, list):
                raise AppPackageError("dynamics overlay operations must be a list")
            for operation in operations:
                if not isinstance(operation, dict):
                    raise AppPackageError(
                        "dynamics overlay operation must be an object"
                    )
                verb = str(operation.get("operation", ""))
                process_id = str(operation.get("process_id", "")).strip()
                if verb not in {"add", "patch", "replace", "mask"} or not process_id:
                    raise AppPackageError("invalid dynamics overlay operation")
                current = processes.get(process_id)
                expected = str(operation.get("expected_digest", "")).strip()
                if verb == "add":
                    if current is not None:
                        raise AppPackageError(
                            f"dynamics process already exists: {process_id}"
                        )
                else:
                    if current is None:
                        raise AppPackageError(
                            f"dynamics process does not exist: {process_id}"
                        )
                    if not expected or expected != content_digest(current):
                        raise AppPackageError(
                            f"dynamics expected_digest mismatch: {process_id}"
                        )
                if verb == "mask":
                    del processes[process_id]
                    process_sources.pop(process_id, None)
                else:
                    body = operation.get("process") or {}
                    if not isinstance(body, dict):
                        raise AppPackageError(
                            "dynamics operation process must be an object"
                        )
                    if verb == "patch":
                        body = _deep_merge(current or {}, body)
                    body = deepcopy(body)
                    body["process_id"] = process_id
                    processes[process_id] = body
                    process_sources[process_id] = layer_id
                changed.append(process_id)
        else:
            raise AppPackageError(
                "dynamics layer must use lifeworld.world-dynamics or "
                "lifeworld.world-dynamics-overlay"
            )
        summaries.append(
            {
                "layer_id": layer_id,
                "layer_kind": layer_kind,
                "content_digest": content_digest(declaration),
                "process_ids": sorted(changed),
            }
        )

    macro = []
    background = []
    for process_id in sorted(processes):
        process = deepcopy(processes[process_id])
        if process.get("kind") in {"macro_signal", "coupled_macro"}:
            macro.append(process)
        else:
            background.append(process)
    return (
        {
            "schema_id": WORLD_DYNAMICS_SCHEMA_ID,
            "profiles": profiles,
            "macro_drivers": macro,
            "background_processes": background,
        },
        summaries,
    )
