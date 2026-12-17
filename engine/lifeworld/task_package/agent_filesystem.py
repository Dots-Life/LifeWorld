"""Compile controller-only desktop filesystem overlays for one trial."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import shutil
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ..apps.package_schema import AppPackageError


AGENT_FILESYSTEM_SCHEMA_ID = "lifeworld.agent-filesystem"
LOGICAL_ROOTS = frozenset(
    {"home", "desktop", "documents", "downloads", "pictures", "removable_media", "browser"}
)
_OVERLAY_DIRECTORIES = {
    "Home": "home",
    "Desktop": "desktop",
    "Documents": "documents",
    "Downloads": "downloads",
    "Pictures": "pictures",
    "RemovableMedia": "removable_media",
}


def load_desktop_data_pack(root: Path, reference: str):
    from ..core.events import ENGINE_VERSION
    import json
    import re

    match = re.fullmatch(
        r"([a-z0-9][a-z0-9._-]*)@([A-Za-z0-9][A-Za-z0-9._-]*)", reference
    )
    if match is None:
        raise AppPackageError("invalid desktop data reference")
    root = Path(root).resolve()
    try:
        value = json.loads((root / "manifest.json").read_text())
    except (OSError, ValueError) as exc:
        raise AppPackageError(f"desktop data pack unavailable: {reference}") from exc
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "schema_id",
            "engine_version",
            "pack_id",
            "version",
            "default_mtime",
            "entries",
        }
        or value["schema_id"] != "lifeworld.desktop-data-pack"
        or value["engine_version"] != ENGINE_VERSION
        or value["pack_id"] != match[1]
        or value["version"] != match[2]
    ):
        raise AppPackageError(f"invalid desktop data pack: {reference}")
    if (
        type(value["default_mtime"]) is not int
        or value["default_mtime"] < 0
        or type(value["entries"]) is not list
    ):
        raise AppPackageError(
            "desktop pack requires entries and a nonnegative default_mtime"
        )
    for entry in value["entries"]:
        _entry(root, entry, origin="base", default_mtime=value["default_mtime"])
    return root, value


def _desktop_pack(reference: str, *, supplied_root: Path | None = None):
    """Resolve an exact desktop data pack.

    ``supplied_root`` is a registry-shaped directory (``desktop-data/<id>/<ver>``)
    shipped with the submission itself. It is consulted first so a submitter's
    package directory is self-sufficient; callers still verify the exact
    ``base_pack_digest``, so a supplied copy can never substitute other bytes.
    """
    from .content_packages import content_package_root
    import re

    match = re.fullmatch(
        r"([a-z0-9][a-z0-9._-]*)@([A-Za-z0-9][A-Za-z0-9._-]*)", reference
    )
    if match is None:
        raise AppPackageError("invalid desktop data reference")
    if supplied_root is not None:
        supplied = Path(supplied_root) / "desktop-data" / match[1] / match[2]
        if supplied.is_dir() and not supplied.is_symlink():
            return load_desktop_data_pack(supplied, reference)
    return load_desktop_data_pack(
        content_package_root() / "desktop-data" / match[1] / match[2], reference
    )


def _relative_visible_path(value: Any, *, label: str) -> PurePosixPath:
    raw = str(value or "").strip()
    path = PurePosixPath(raw)
    if (
        not raw
        or path.is_absolute()
        or path == PurePosixPath(".")
        or any(
            part in {"", ".", "..", "~"} or part.startswith(".") for part in path.parts
        )
        or any(ord(char) < 32 for char in raw)
    ):
        raise AppPackageError(f"{label} must be a visible relative path")
    return path


def _source_file(root: Path, value: Any) -> tuple[Path, str]:
    relative = _relative_visible_path(value, label="filesystem entry source")
    source = (root / relative).resolve()
    root = root.resolve()
    if root not in source.parents or not source.is_file() or source.is_symlink():
        raise AppPackageError(
            f"filesystem source is not an owned regular file: {relative}"
        )
    return source, relative.as_posix()


def _mode(value: Any) -> int:
    if value is None:
        return 0o644
    try:
        mode = int(str(value), 8) if isinstance(value, str) else int(value)
    except (TypeError, ValueError) as exc:
        raise AppPackageError(
            "filesystem entry mode must be an octal string or integer"
        ) from exc
    if mode < 0 or mode > 0o777:
        raise AppPackageError("filesystem entry mode must not contain privilege bits")
    return mode


def _target(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise AppPackageError("filesystem entry target must be an object")
    root = str(value.get("root", "")).strip()
    if root not in LOGICAL_ROOTS:
        raise AppPackageError(f"unsupported filesystem target root: {root!r}")
    path = _relative_visible_path(value.get("path"), label="filesystem target path")
    if root == "browser" and path.as_posix() not in {"History", "Bookmarks"}:
        raise AppPackageError("browser overlay permits only History and Bookmarks")
    return {"root": root, "path": path.as_posix()}


def _file_metadata(source: Path) -> dict[str, Any]:
    content = source.read_bytes()
    return {
        "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "mime": mimetypes.guess_type(source.name)[0] or "application/octet-stream",
    }


def _entry(
    root: Path,
    value: Any,
    *,
    origin: str,
    absolute_source: bool = False,
    default_mtime: int = 0,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AppPackageError("filesystem entries must be objects")
    op = str(value.get("op", "add")).strip()
    if op not in {"add", "replace", "remove"}:
        raise AppPackageError(f"unsupported filesystem operation: {op!r}")
    result: dict[str, Any] = {
        "op": op,
        "target": _target(value.get("target")),
        "origin": origin,
    }
    if op == "remove":
        if value.get("source"):
            raise AppPackageError("remove filesystem entry cannot have source")
        return result
    source, relative = _source_file(root, value.get("source"))
    result.update(
        {
            "source": (
                source.as_posix() if origin == "base" or absolute_source else relative
            ),
            "mode": _mode(value.get("mode")),
            "mtime": int(value.get("mtime", default_mtime)),
            **_file_metadata(source),
        }
    )
    return result


def _persona_entries(
    root: Path,
    value: Any,
    *,
    absolute_sources: bool = False,
    default_mtime: int = 0,
) -> list[dict[str, Any]]:
    if value in {None, ""}:
        return []
    relative = _relative_visible_path(value, label="persona_overlay")
    overlay = (root / relative).resolve()
    if root.resolve() not in overlay.parents or not overlay.is_dir():
        raise AppPackageError("persona_overlay must be an owned directory")
    entries: list[dict[str, Any]] = []
    for path in sorted(overlay.rglob("*")):
        if path.is_symlink():
            raise AppPackageError(f"persona overlay cannot contain symlinks: {path}")
        if not path.is_file():
            continue
        item = path.relative_to(overlay)
        if len(item.parts) < 2 or item.parts[0] not in _OVERLAY_DIRECTORIES:
            raise AppPackageError(
                "persona overlay files must be below Home, Desktop, Documents, "
                "Downloads, Pictures, or RemovableMedia"
            )
        entries.append(
            _entry(
                root,
                {
                    "op": "add",
                    "source": path.relative_to(root).as_posix(),
                    "target": {
                        "root": _OVERLAY_DIRECTORIES[item.parts[0]],
                        "path": PurePosixPath(*item.parts[1:]).as_posix(),
                    },
                },
                origin="persona",
                absolute_source=absolute_sources,
                default_mtime=default_mtime,
            )
        )
    return entries


@dataclass(frozen=True)
class AgentFilesystemPlan:
    base_pack: str
    entries: tuple[dict[str, Any], ...]

    @classmethod
    def empty(cls) -> "AgentFilesystemPlan":
        return cls("", ())

    def lock_dict(self) -> dict[str, Any]:
        rows = []
        for entry in self.entries:
            row = {key: value for key, value in entry.items() if key != "source"}
            rows.append(row)
        return {
            "schema_id": AGENT_FILESYSTEM_SCHEMA_ID,
            "base_pack": self.base_pack,
            "entries": rows,
        }

    def materialize(self, task_root: Path, output: Path) -> Path:
        output.mkdir(parents=True, exist_ok=True)
        blobs = output / "blobs"
        blobs.mkdir(exist_ok=True)
        rows = []
        for entry in self.entries:
            row = dict(entry)
            source = row.pop("source", "")
            if source:
                digest = str(row["digest"]).removeprefix("sha256:")
                blob_name = digest
                destination = blobs / blob_name
                source_path = Path(source)
                if not source_path.is_absolute():
                    source_path = (task_root / source_path).resolve()
                if not destination.exists():
                    shutil.copyfile(source_path, destination)
                row["source"] = f"blobs/{blob_name}"
            rows.append(row)
        manifest = output / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema_id": AGENT_FILESYSTEM_SCHEMA_ID,
                    "base_pack": self.base_pack,
                    "entries": rows,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return manifest


def resolve_composed_agent_filesystem(
    *,
    persona_root: Path,
    persona_filesystem: dict[str, Any],
    task_root: Path,
    task_entries: Any,
) -> AgentFilesystemPlan:
    """Compose a v3 Persona Package filesystem with Task-owned entries.

    Package source paths remain controller-only absolute paths until the normal
    content-addressed materialization step.  The Agent bundle still receives
    only blobs and the public filesystem manifest.
    """

    if not isinstance(persona_filesystem, dict):
        raise AppPackageError("Persona Package filesystem must be an object")
    unknown = set(persona_filesystem) - {"base_pack", "base_pack_digest", "overlay"}
    if unknown:
        raise AppPackageError(
            f"unknown Persona Package filesystem fields: {sorted(unknown)}"
        )
    base_pack = str(persona_filesystem.get("base_pack", "")).strip()
    pack_root, pack = _desktop_pack(base_pack)
    from .content_packages import _directory_digest
    if persona_filesystem.get("base_pack_digest") != _directory_digest(pack_root):
        raise AppPackageError("Persona/Task desktop data digest differs from the selected exact base_pack")
    default_mtime = pack["default_mtime"]
    entries = [
        _entry(pack_root, item, origin="base", default_mtime=default_mtime)
        for item in pack["entries"]
    ]
    entries.extend(
        _persona_entries(
            persona_root,
            persona_filesystem.get("overlay"),
            absolute_sources=True,
            default_mtime=default_mtime,
        )
    )
    rows = task_entries or []
    if not isinstance(rows, list):
        raise AppPackageError("Task filesystem entries must be a list")
    entries.extend(
        _entry(task_root, row, origin="task", default_mtime=default_mtime)
        for row in rows
    )

    occupied: set[tuple[str, str]] = set()
    for entry in entries:
        target = entry["target"]
        key = (target["root"], target["path"])
        if entry["op"] == "remove":
            occupied.discard(key)
        elif entry["op"] == "replace":
            occupied.add(key)
        elif key in occupied:
            raise AppPackageError(
                "filesystem target collision requires explicit replace: "
                f"{key[0]}/{key[1]}"
            )
        else:
            occupied.add(key)
    return AgentFilesystemPlan(base_pack, tuple(entries))
