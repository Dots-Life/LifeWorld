"""The single current Python project format, independent of package releases."""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.core.package_identity import valid_package_id
from .packaging import PackageBuildError


@dataclass(frozen=True)
class PythonPackageManifest:
    root: Path
    package_id: str
    release_id: str
    version: str
    kind: str
    app: str
    organization: str
    entrypoint: str
    value: dict[str, Any]


def load_manifest(root: str | Path) -> PythonPackageManifest:
    root = Path(root).resolve()
    try:
        value = json.loads((root / "worldengine.json").read_text())
        project = tomllib.loads((root / "pyproject.toml").read_text())
    except (OSError, ValueError) as exc:
        raise PackageBuildError(f"Invalid Python project: {exc}") from exc
    allowed = {
        "schema_id",
        "engine_version",
        "package_id",
        "release_id",
        "display_name",
        "version",
        "kind",
        "app",
        "app_contract",
        "organization",
        "entrypoint",
        "private_data",
        "record_schemas",
        "event_schemas",
        "binding",
        "data_views",
        "templates",
        "service_exports",
        "service_requirements",
        "initialize_after",
        "initialization_contracts",
        # Optional: which business records carry simulated world money.
        "money_records",
    }
    if not isinstance(value, dict) or set(value) - allowed:
        raise PackageBuildError("worldengine.json contains unknown fields")
    if (
        value.get("schema_id") != "lifeworld.python-package"
        or value.get("engine_version") != ENGINE_VERSION
    ):
        raise PackageBuildError(
            f"Python package requires engine_version={ENGINE_VERSION!r}"
        )
    package_id = value.get("package_id", "")
    if not valid_package_id(package_id):
        raise PackageBuildError("package_id must be an ASCII software ID")
    display_name = value.get("display_name")
    if (
        not isinstance(display_name, str)
        or not display_name.strip()
        or display_name != display_name.strip()
        or len(display_name) > 120
    ):
        raise PackageBuildError(
            "display_name must be the fixed software name (1–120 characters)"
        )
    version = value.get("version", "")
    if (
        not isinstance(version, str)
        or not version
        or "/" in version
        or version in {".", ".."}
    ):
        raise PackageBuildError("package requires a release version")
    release_id = value.get("release_id")
    if not valid_package_id(release_id):
        raise PackageBuildError("release_id must be a portable ASCII package ID")
    kind = value.get("kind")
    if kind not in {"app", "organization", "bundle", "component"}:
        raise PackageBuildError("kind must be app, organization, bundle or component")
    if kind == "component" and (
        value.get("app")
        or value.get("organization")
        or not value.get("entrypoint")
        or not value.get("templates")
    ):
        raise PackageBuildError(
            "component requires an SDK entrypoint and instance templates, without App or organization metadata"
        )
    for field in ("app", "organization"):
        relative = value.get(field, "")
        if kind in {field, "bundle"} and not relative:
            raise PackageBuildError(f"{kind} package requires {field}")
        if relative:
            path = (root / relative).resolve()
            if root not in path.parents:
                raise PackageBuildError(f"{field} must name a project-local JSON file")
            if field == "app" and value.get("app_contract"):
                # app.json is a compiler output. An exported previous output
                # must not override the author's current project and contract.
                contract = (root / value["app_contract"]).resolve()
                if root not in contract.parents or not contract.is_file():
                    raise PackageBuildError(
                        "app_contract must name a project-local JSON file"
                    )
                continue
            if not path.is_file():
                raise PackageBuildError(f"{field} must name a project-local JSON file")
            component = json.loads(path.read_text())
            identity = component.get("app_id" if field == "app" else "package_id")
            if not identity or component.get("version") != version:
                raise PackageBuildError(
                    f"{field} identity/version does not match Python project"
                )
    if project.get("project", {}).get("version") != version:
        raise PackageBuildError(
            "pyproject.toml project.version must match worldengine.json version"
        )
    from .private_data import sources

    sources(root, value)
    from .service_contracts import service_contracts, initialization_dependencies
    from .initialization import initialization_contracts

    try:
        initialization_contracts(value.get("initialization_contracts", {}))
        service_contracts(value.get("service_exports", {}))
        requirements = service_contracts(
            value.get("service_requirements", {}), requirements=True
        )
        initialization_dependencies(
            value.get("initialize_after", []), requirements, label=package_id
        )
    except ValueError as exc:
        raise PackageBuildError(f"invalid service contract: {exc}") from exc
    if "money_records" in value:
        from lifeworld.verifier.world_money import validate_declaration

        try:
            validate_declaration(value["money_records"])
        except ValueError as exc:
            raise PackageBuildError(f"invalid money_records: {exc}") from exc
    if (
        value.get("service_exports") or value.get("service_requirements") or value.get("initialization_contracts")
    ) and not value.get("entrypoint"):
        raise PackageBuildError("service and initialization contracts require an SDK entrypoint")
    if (root / "development").exists():
        raise PackageBuildError(
            "Software no longer embeds development Tasks; upload a standalone Task and move private data to private_data.datasets"
        )
    return PythonPackageManifest(
        root,
        package_id,
        release_id,
        version,
        kind,
        str(value.get("app", "")),
        str(value.get("organization", "")),
        str(value.get("entrypoint", "")),
        value,
    )
