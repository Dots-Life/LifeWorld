"""Authoring metadata for the explicitly selected content registry.

The checked-in ``app.json`` Product Contract is the sole source of truth. This
Runtime HTTP uses each task's sealed manifest, never this registry.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Any

from .kernel_protocol import APP_KERNEL_PROTOCOL_ID
from .package_schema import AppPackageManifest


APP_PROTOCOL_ID = APP_KERNEL_PROTOCOL_ID


@dataclass(frozen=True)
class AppManifest:
    app_id: str
    name: str
    version: str
    domain: str
    category: str
    operating_model: str
    dependencies: tuple[str, ...] = ()
    command_protocol_id: str = APP_PROTOCOL_ID

    def public_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["dependencies"] = list(self.dependencies)
        return value


def manifests_for(packages: dict[str, AppPackageManifest]) -> dict[str, AppManifest]:
    """Metadata for an explicitly selected set; registries may contain many versions."""
    return {
        app_id: AppManifest(
            app_id=app_id,
            name=package.display_name,
            version=package.version,
            domain=package.domain,
            category=package.category,
            operating_model=package.operating_model,
            dependencies=tuple(
                grant.target_app_id for grant in package.requested_permissions.peers
            ),
            command_protocol_id=package.app_kernel_protocol_id,
        )
        for app_id, package in packages.items()
    }


_SPECIAL_USE_DOMAIN_SUFFIXES = (
    ".local",
    ".localhost",
    ".test",
    ".invalid",
    ".example",
)
_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _public_domain_error(domain: str) -> str | None:
    normalized = domain.strip().lower().rstrip(".")
    if not normalized:
        return "domain is empty"
    if any(
        normalized == suffix[1:] or normalized.endswith(suffix)
        for suffix in _SPECIAL_USE_DOMAIN_SUFFIXES
    ):
        return "domain uses a special-use/placeholder suffix"
    if "." not in normalized or len(normalized) > 253:
        return "domain must be a public DNS name"
    if any(not _DNS_LABEL.fullmatch(label) for label in normalized.split(".")):
        return "domain contains an invalid DNS label"
    return None


def validate_manifests(packages: dict[str, AppPackageManifest]) -> list[str]:
    manifests = manifests_for(packages)
    errors: list[str] = []
    ids = set(manifests)
    domains: set[str] = set()
    for manifest in manifests.values():
        if manifest.command_protocol_id != APP_PROTOCOL_ID:
            errors.append(f"{manifest.app_id} uses a stale command protocol")
        if manifest.domain in domains:
            errors.append(f"duplicate domain: {manifest.domain}")
        domains.add(manifest.domain)
        domain_error = _public_domain_error(manifest.domain)
        if domain_error:
            errors.append(
                f"{manifest.app_id} has invalid public domain: {domain_error}"
            )
        missing = set(manifest.dependencies) - ids
        if missing:
            errors.append(
                f"{manifest.app_id} has unknown dependencies: {sorted(missing)}"
            )
    return errors
