"""Data-only client builds; author code is never executed by this module.

The adapters pin runtime ABIs. Their concrete libraries belong to the sealed
guest image. A Python syntax check is deliberately not a security sandbox.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import zipfile

TARGET = "linux-x86_64"
ADAPTERS = {
    "gtk-webkit": ("web_desktop", ["python-3.10", "gtk-3.0", "webkit2-4.1"]),
    "python-tk": ("native", ["python-3.10", "tk-8.6"]),
}
MAX_BYTES = 16 * 1024 * 1024
_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
_ASSETS = {
    ".html",
    ".js",
    ".mjs",
    ".css",
    ".json",
    ".svg",
    ".png",
    ".jpg",
    ".txt",
    ".woff2",
    ".woff",
    ".mjs",
    ".wasm",
    ".bcmap",
    ".pfb",
}


def _error(message):
    from .package_schema import AppPackageError

    raise AppPackageError("client_delivery: " + message)


def owned_file(root: Path, name: str) -> Path:
    if type(name) is not str or not name or "\\" in name:
        _error("file names must be canonical relative paths")
    path = PurePosixPath(name)
    if (
        path.is_absolute()
        or path.as_posix() != name
        or any(p in {".", ".."} for p in path.parts)
    ):
        _error("file names must be canonical relative paths")
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            _error("client files and directories cannot be symlinks")
    if not current.is_file():
        _error("missing client file: " + name)
    return current


def validate_variants(value, package_root: Path) -> tuple[dict, ...]:
    if type(value) is not list:
        _error("delivery_variants must be a list")
    result, seen = [], set()
    for item in value:
        if type(item) is not dict or set(item) != {
            "id",
            "kind",
            "adapter",
            "target",
            "entrypoint",
            "files",
            "dependencies",
            "capabilities",
        }:
            _error(
                "variant requires id, kind, adapter, target, entrypoint, files, dependencies and capabilities"
            )
        identity = item["id"]
        if (
            type(identity) is not str
            or not _ID.fullmatch(identity)
            or identity == "website"
            or identity in seen
        ):
            _error("invalid or duplicate variant id")
        seen.add(identity)
        adapter = item["adapter"]
        if type(adapter) is not str or adapter not in ADAPTERS:
            _error("unsupported adapter")
        kind, dependencies = ADAPTERS[adapter]
        if item["kind"] != kind or item["target"] != TARGET:
            _error("unsupported client kind or target (requires linux-x86_64)")
        if item["dependencies"] != dependencies:
            _error("dependencies must match the adapter runtime ABI lock")
        if item["capabilities"] != []:
            _error(
                "notifications, background residency and file associations are not implemented"
            )
        names = item["files"]
        if (
            type(names) is not list
            or not names
            or any(type(n) is not str for n in names)
            or len(names) != len(set(names))
            or len(names) > 256
        ):
            _error("files must be a nonempty unique list of at most 256 files")
        if item["entrypoint"] not in names or "icon.svg" not in names:
            _error("files must include entrypoint and icon.svg")
        if not item["entrypoint"].endswith(
            ".py" if adapter == "python-tk" else ".html"
        ):
            _error("entrypoint extension does not match adapter")
        total = 0
        for name in names:
            # A separate source namespace prevents recursive export of backend
            # or website sources. Only these explicit files enter an artifact.
            path = owned_file(package_root, f"clients/{identity}/{name}")
            suffix = path.suffix.lower()
            if (
                suffix not in _ASSETS | ({".py"} if adapter == "python-tk" else set())
                and not PurePosixPath(name).name.startswith("LICENSE")
            ):
                _error("unsupported client file type: " + name)
            raw = path.read_bytes()
            total += len(raw)
            if total > MAX_BYTES:
                _error("client artifact exceeds 16 MiB")
            if suffix == ".py":
                try:
                    ast.parse(raw, filename=name, feature_version=(3, 10))
                except (SyntaxError, ValueError) as exc:
                    _error("invalid Python client syntax: " + str(exc))
        result.append(json.loads(json.dumps(item)))
    return tuple(result)


def build_artifact(package_root: Path, variant: dict) -> bytes:
    """Canonical stored ZIP: deterministic without dependency downloads/builds."""
    validate_variants([variant], package_root)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        files = {
            "client.json": json.dumps(
                variant, sort_keys=True, separators=(",", ":")
            ).encode()
        }
        for name in variant["files"]:
            files["payload/" + name] = owned_file(
                package_root, f"clients/{variant['id']}/{name}"
            ).read_bytes()
        for name, raw in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100444 << 16
            archive.writestr(info, raw)
    return output.getvalue()


def artifact_digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def variant_catalog(package_root: Path, variants) -> list[dict]:
    return [
        {**row, "artifact_digest": artifact_digest(build_artifact(package_root, row))}
        for row in variants
    ]


def select_client(package, interfaces, choice=None) -> dict:
    if "gui" not in interfaces:
        if choice is not None:
            _error("CLI-only installations cannot select a GUI client")
        return {}
    # Website is the current base client contract, not an obsolete format.
    if choice is None or choice == {"variant": "website"}:
        if not package.client.website_enabled:
            _error("App has no website; explicitly select a declared desktop client")
        return {"variant": "website", "kind": "website", "adapter": package.client.mode}
    if type(choice) is not dict or set(choice) != {"variant", "artifact_digest"}:
        _error("desktop selection requires variant and artifact_digest")
    for row in package.client.delivery_variants:
        if row["id"] == choice["variant"]:
            digest = artifact_digest(build_artifact(package.package_root, row))
            if choice["artifact_digest"] != digest:
                _error("selected artifact digest does not match this software revision")
            return {
                "variant": row["id"],
                "kind": row["kind"],
                "adapter": row["adapter"],
                "target": row["target"],
                "dependencies": row["dependencies"],
                "artifact_digest": digest,
            }
    _error("selected GUI client variant is not declared")


def materialize_client(installation, destination: Path) -> None:
    """Export only the selected product UI; never copy an entire client tree."""
    if "gui" not in installation.interfaces:
        return
    package = installation.package
    destination.mkdir(parents=True, exist_ok=True)
    if installation.gui_client["kind"] != "website":
        variant = next(
            row
            for row in package.client.delivery_variants
            if row["id"] == installation.gui_client["variant"]
        )
        raw = build_artifact(package.package_root, variant)
        if artifact_digest(raw) != installation.gui_client["artifact_digest"]:
            _error("artifact changed after composition")
        (destination / "client.zip").write_bytes(raw)
        return
    for name in sorted(
        {
            package.client.entrypoint,
            package.client.icon,
            package.client.receipt,
            *package.client.assets,
        }
        - {""}
    ):
        source = owned_file(package.package_root, package.client.root + "/" + name)
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
