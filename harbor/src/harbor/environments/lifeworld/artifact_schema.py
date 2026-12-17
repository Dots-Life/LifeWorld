"""World-owned file selection contract, mirrored into the controller verifier.

Selections refer only to ordinary persona files. They never describe executable
verifier code or paths in the Engine/controller filesystem.
"""

from __future__ import annotations

import re
from typing import Any

ROOTS = frozenset(
    {"home", "desktop", "documents", "downloads", "pictures", "removable_media"}
)
FORMATS = frozenset({"text", "json", "csv", "pdf", "docx", "xlsx"})
VIEWS = frozenset(
    {
        "exists",
        "readable",
        "status",
        "size_bytes",
        "sha256",
        "text",
        "changed",
        "json_value",
        "csv_cell",
        "page_count",
        "files",
        "changed_files",
    }
)
_ID = re.compile(r"[a-z][a-z0-9_.-]{0,127}")


def _object(value: Any, required: set[str], optional: set[str], label: str) -> dict:
    if (
        type(value) is not dict
        or not required <= set(value)
        or set(value) - required - optional
    ):
        raise ValueError(
            f"{label}: fields must be {sorted(required)} with optional {sorted(optional)}"
        )
    return value


def _text(value: Any, label: str, empty: bool = False) -> str:
    if type(value) is not str or value != value.strip() or (not empty and not value):
        raise ValueError(f"{label} must be a canonical string")
    return value


def validate_artifacts(value: Any) -> list[dict[str, Any]]:
    if type(value) is not list or len(value) > 32:
        raise ValueError("artifacts must be a list of at most 32 file selections")
    result = []
    ids = set()
    for raw in value:
        row = _object(
            raw,
            {"id", "target", "format", "initial_state"},
            {"description", "max_bytes", "max_chars", "candidates", "target_required"},
            "artifact",
        )
        artifact_id = _text(row["id"], "artifact.id")
        if not _ID.fullmatch(artifact_id) or artifact_id in ids:
            raise ValueError("artifact id must be unique and canonical")
        ids.add(artifact_id)
        target = _object(row["target"], {"root", "path"}, set(), "artifact.target")
        root = _text(target["root"], "artifact.target.root")
        path = _text(target["path"], "artifact.target.path")
        if (
            root not in ROOTS
            or any(
                not part or part.startswith(".") or part == "~"
                for part in path.split("/")
            )
            or "\\" in path
            or any(ord(c) < 32 for c in path)
        ):
            raise ValueError(
                "artifact target must be a visible relative file in a registered persona root"
            )
        fmt = _text(row["format"], "artifact.format")
        initial = _text(row["initial_state"], "artifact.initial_state")
        if fmt not in FORMATS or initial not in {"present", "absent", "any"}:
            raise ValueError("unregistered artifact format or initial_state")
        limits = {
            "max_bytes": row.get("max_bytes", 4 * 1024 * 1024),
            "max_chars": row.get("max_chars", 100000),
        }
        for key, maximum in [("max_bytes", 16 * 1024 * 1024), ("max_chars", 200000)]:
            if type(limits[key]) is not int or not 1 <= limits[key] <= maximum:
                raise ValueError(f"artifact {key} must be an integer in 1..{maximum}")
        # False when the task does not require a location: the instruction only
        # asks for a document and the target is the conventional name. The
        # task author keeps the instruction and this declaration consistent.
        target_required = row.get("target_required", True)
        if type(target_required) is not bool:
            raise ValueError("artifact target_required must be a boolean")
        if not target_required and (
            fmt != "text" or initial != "absent" or "candidates" in row
        ):
            raise ValueError(
                "target_required false applies to an absent text deliverable "
                "without explicit candidates"
            )
        candidates = None
        if "candidates" in row:
            selected = _object(
                row["candidates"],
                {"roots"},
                {"max_files", "max_total_bytes", "max_depth", "max_directories"},
                "artifact.candidates",
            )
            roots = selected["roots"]
            if type(roots) is not list or not 1 <= len(roots) <= 8:
                raise ValueError(
                    "artifact candidates require 1..8 visible persona directories"
                )
            normalized_roots = []
            for directory in roots:
                directory = _object(
                    directory,
                    {"root", "path_prefix"},
                    set(),
                    "artifact.candidates.root",
                )
                directory_root = _text(
                    directory["root"], "artifact.candidates.root.root"
                )
                prefix = _text(
                    directory["path_prefix"],
                    "artifact.candidates.root.path_prefix",
                    True,
                )
                if (
                    directory_root not in ROOTS
                    or prefix
                    and any(
                        not part or part.startswith(".") or part == "~"
                        for part in prefix.split("/")
                    )
                    or "\\" in prefix
                    or any(ord(c) < 32 for c in prefix)
                ):
                    raise ValueError(
                        "artifact candidates must name visible relative persona directories"
                    )
                entry = dict(root=directory_root, path_prefix=prefix)
                if entry in normalized_roots:
                    raise ValueError("artifact candidate roots must be unique")
                normalized_roots.append(entry)
            bounds = {
                "max_files": selected.get("max_files", 32),
                "max_total_bytes": selected.get("max_total_bytes", 16 * 1024 * 1024),
                "max_depth": selected.get("max_depth", 5),
                "max_directories": selected.get("max_directories", 128),
            }
            for name, low, high in [
                ("max_files", 1, 128),
                ("max_total_bytes", 1, 32 * 1024 * 1024),
                ("max_depth", 0, 8),
                ("max_directories", 1, 256),
            ]:
                if type(bounds[name]) is not int or not low <= bounds[name] <= high:
                    raise ValueError(
                        "artifact candidate bound is outside its supported range: "
                        + name
                    )
            if bounds["max_total_bytes"] < limits["max_bytes"]:
                raise ValueError(
                    "candidate total byte limit must cover the per-file limit"
                )
            candidates = dict(roots=normalized_roots, **bounds)
        result.append(
            {
                "id": artifact_id,
                "target": dict(target),
                "format": fmt,
                "initial_state": initial,
                "description": _text(
                    row.get("description", ""), "artifact.description", True
                ),
                **limits,
                **({"candidates": candidates} if candidates is not None else {}),
                **({} if target_required else {"target_required": False}),
            }
        )
    if (
        sum(
            row.get("candidates", {}).get("max_total_bytes", row["max_bytes"])
            for row in result
        )
        > 64 * 1024 * 1024
    ):
        raise ValueError("combined artifact byte limits exceed 64 MiB per snapshot")
    return result


# Agents save a requested deliverable wherever seems natural, so one fixed text
# target is also satisfied by documents created after handoff. The file policy
# below stays within file_discovery.validate_policy (at most eight suffixes), so
# Engine images already deployed accept it. Hidden directories are never listed.
IMPLICIT_DOCUMENT_EXTENSIONS = (
    ".md",
    ".txt",
    ".text",
    ".csv",
    ".json",
    ".pdf",
    ".docx",
    ".xlsx",
)
IMPLICIT_DOCUMENT_ROOTS = (
    ("documents", 5),
    ("desktop", 5),
    ("downloads", 5),
    # Loose files only: one unreadable tool directory in the home folder would
    # otherwise make the whole scan fail closed.
    ("home", 0),
)
_IMPLICIT_DOCUMENT_BYTES = 32 * 1024 * 1024
_IMPLICIT_DOCUMENT_MINIMUM_BYTES = 1024 * 1024
_SNAPSHOT_BYTES = 64 * 1024 * 1024


def implicit_discovery_applies(spec: dict[str, Any]) -> bool:
    """A deliverable whose location the task does not require.

    Only an artifact declared with ``target_required: false`` widens its
    text/readable/exists views to documents the agent created or changed after
    handoff. A declared location is read exactly, with no discovery.
    """
    return spec.get("target_required") is False


def implicit_document_policy(specs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Derive the one shared scan from normalized artifacts, or None if unused.

    Derived rather than stored in the declaration, so canonical evaluations and
    existing task builds are unchanged. It takes only the byte budget left under
    the per-snapshot cap; without a useful budget views stay on the fixed target.
    """
    if not any(implicit_discovery_applies(spec) for spec in specs):
        return None
    declared = sum(
        spec.get("candidates", {}).get("max_total_bytes", spec["max_bytes"])
        for spec in specs
    )
    budget = min(_IMPLICIT_DOCUMENT_BYTES, _SNAPSHOT_BYTES - declared)
    if budget < _IMPLICIT_DOCUMENT_MINIMUM_BYTES:
        return None
    return {
        "extensions": list(IMPLICIT_DOCUMENT_EXTENSIONS),
        "roots": [
            {"root": root, "path_prefix": "", "max_depth": depth}
            for root, depth in IMPLICIT_DOCUMENT_ROOTS
        ],
        "max_files": 128,
        "max_total_bytes": budget,
        "max_directories": 256,
        "max_entries": 32768,
    }


def validate_artifact_selector(value: Any, artifacts: dict[str, Any]) -> dict[str, Any]:
    row = _object(
        value, {"id", "view"}, {"phase", "pointer", "row", "column"}, "truth.artifact"
    )
    artifact_id = _text(row["id"], "truth.artifact.id")
    view = _text(row["view"], "truth.artifact.view")
    phase = _text(row.get("phase", "final"), "truth.artifact.phase")
    if (
        artifact_id not in artifacts
        or view not in VIEWS
        or phase not in {"initial", "final"}
    ):
        raise ValueError(
            "artifact selector references an undeclared file, view or phase"
        )
    if view in {"changed", "changed_files"} and phase != "final":
        raise ValueError(
            "changed compares initial and final snapshots; phase must be final"
        )
    result = {"id": artifact_id, "view": view, "phase": phase}
    selectors = set(row) & {"pointer", "row", "column"}
    fmt = artifacts[artifact_id]["format"]
    is_collection = "candidates" in artifacts[artifact_id]
    if view in {"files", "changed_files"} and not is_collection:
        raise ValueError(
            "file-list views require a declared bounded candidate selection"
        )
    if is_collection and view in {"json_value", "csv_cell"}:
        raise ValueError(
            "cell/value selectors require one exact artifact; use file-list evidence for candidates"
        )
    if view == "json_value":
        if fmt != "json" or selectors != {"pointer"}:
            raise ValueError("json_value requires JSON format and pointer")
        pointer = _text(row["pointer"], "artifact.pointer", True)
        if (pointer and not pointer.startswith("/")) or re.search(
            r"~(?![01])", pointer
        ):
            raise ValueError("artifact pointer must be an RFC 6901 JSON pointer")
        result["pointer"] = pointer
    elif view == "csv_cell":
        if (
            fmt != "csv"
            or selectors != {"row", "column"}
            or type(row["row"]) is not int
            or row["row"] < 0
        ):
            raise ValueError(
                "csv_cell requires CSV format, a zero-based row and column name"
            )
        result.update(row=row["row"], column=_text(row["column"], "artifact.column"))
    elif selectors:
        raise ValueError("artifact view does not accept selectors")
    if view == "page_count" and fmt != "pdf":
        raise ValueError("page_count requires PDF format")
    return result
