"""Resolve tracked author projects into immutable component build directories."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from lifeworld.core.events import ENGINE_VERSION
from .packaging import PackageBuildError, directory_digest


def _registry(root=None):
    if root is not None:
        return Path(root).resolve()
    from lifeworld.task_package.content_packages import content_package_root

    return content_package_root()


def _identifier(value, label):
    if (
        not isinstance(value, str)
        or not value
        or value in {".", ".."}
        or any(c in value for c in "/\\")
    ):
        raise PackageBuildError(f"Invalid {label}: {value!r}")
    return value


def registered_versions(kind, package_id, registry_root=None):
    root = _registry(registry_root)
    _identifier(package_id, "component ID")
    direct = root / kind / package_id
    registered = root / ".sources" / kind / package_id
    versions = (
        {
            p.name
            for p in direct.iterdir()
            if p.is_dir()
            and any(
                (p / name).is_file()
                for name in (
                    "worldengine.json",
                    "app.json" if kind == "app" else "package.json",
                )
            )
        }
        if direct.is_dir()
        else set()
    )
    if registered.is_dir():
        versions.update(p.stem for p in registered.glob("*.json"))
    return sorted(versions)


def resolve_component(kind, package_id, version, registry_root=None):
    """Resolve a current direct project or an explicit source registration.

    Source registrations let one bundle provide several components. Generated
    app metadata is built in a content-addressed cache, never in author sources.
    """
    if kind not in {"app", "organization", "component"}:
        raise PackageBuildError(
            "Source components must be app, organization or component"
        )
    root = _registry(registry_root)
    _identifier(package_id, "component ID")
    _identifier(version, "component version")
    registration = root / ".sources" / kind / package_id / (version + ".json")
    source = root / kind / package_id / version
    if registration.is_file():
        record = json.loads(registration.read_text())
        if not isinstance(record, dict) or set(record) != {
            "schema_id",
            "engine_version",
            "source",
            "component",
        }:
            raise PackageBuildError(f"Invalid source registration: {registration}")
        if (
            record["schema_id"] != "lifeworld.source-registration"
            or record["engine_version"] != ENGINE_VERSION
            or record["component"] != kind
        ):
            raise PackageBuildError(f"Unsupported source registration: {registration}")
        if (
            not isinstance(record["source"], str)
            or Path(record["source"]).is_absolute()
        ):
            raise PackageBuildError(
                "Registered source must be relative to the package registry"
            )
        registered_source = (root / record["source"]).resolve()
        if not registered_source.is_relative_to(root) or registered_source == root:
            raise PackageBuildError("Registered source is outside the package registry")
        if source.exists() and source.resolve() != registered_source:
            raise PackageBuildError(
                f"Conflicting author sources for {kind}://{package_id}@{version}"
            )
        source = registered_source
    if not source.is_dir():
        raise PackageBuildError(
            f"Component is not installed: {kind}://{package_id}@{version}"
        )
    descriptor = source / "worldengine.json"
    if not descriptor.is_file():
        if registration.is_file():
            raise PackageBuildError("Registered source lacks worldengine.json")
        return source
    from .manifest import load_manifest

    project = load_manifest(source)
    if kind == "component":
        if (
            project.kind != kind
            or project.package_id != package_id
            or project.version != version
        ):
            raise PackageBuildError(
                "Source component identity/version disagrees with selection"
            )
        return source
    component_path = project.app if kind == "app" else project.organization
    if not component_path or project.version != version:
        raise PackageBuildError(
            "Source project does not provide the requested component/version"
        )
    is_generated = kind == "app" and bool(project.value.get("app_contract"))
    metadata_path = source / (
        project.value["app_contract"] if is_generated else component_path
    )
    metadata = json.loads(metadata_path.read_text())
    identity = metadata.get("app_id") if kind == "app" else metadata.get("package_id")
    if identity != package_id:
        raise PackageBuildError("Source component identity disagrees with registration")
    canonical_name = "app.json" if kind == "app" else "package.json"
    if not is_generated and component_path == canonical_name:
        return source
    return _prepare_component(source, kind, project, canonical_name)


def _prepare_component(source, kind, project, canonical_name):
    cache = Path(
        os.environ.get("LIFEWORLD_SOURCE_CACHE")
        or Path(__file__).resolve().parents[2] / ".cache" / "source-components"
    )
    cache.mkdir(parents=True, exist_ok=True)
    from . import scaffold

    generator = hashlib.sha256(Path(scaffold.__file__).read_bytes()).hexdigest()
    digest = hashlib.sha256(
        (directory_digest(source) + generator + kind + ENGINE_VERSION).encode()
    ).hexdigest()
    destination = cache / digest
    with (cache / ".build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if destination.is_dir():
            return destination
        temporary = Path(tempfile.mkdtemp(prefix=".source-", dir=cache))
        try:
            shutil.copytree(
                source,
                temporary,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(
                    "__pycache__",
                    "*.pyc",
                    ".git",
                    ".venv",
                    "build",
                    "dist",
                    "*.egg-info",
                ),
            )
            if project.value.get("app_contract"):
                scaffold.compile_app_contract(temporary, project.value)
            component = project.app if kind == "app" else project.organization
            if component != canonical_name:
                shutil.copy2(temporary / component, temporary / canonical_name)
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return destination
