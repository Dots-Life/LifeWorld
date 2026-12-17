"""Validation helpers for generated app packages and cross-app fixtures."""

from __future__ import annotations

import json
from dataclasses import dataclass

from .manifests import validate_manifests


@dataclass(frozen=True)
class ValidationIssue:
    app_id: str
    path: str
    message: str


class AppPackageValidator:
    def validate_world(self, world) -> list[ValidationIssue]:
        issues = []
        packages = {}
        for app_id, app in world.apps.items():
            package = getattr(app, "_package_manifest", None)
            if package is None:
                issues.append(
                    ValidationIssue(
                        app_id, "manifest", "missing explicit package manifest"
                    )
                )
            else:
                packages[app_id] = package
        issues.extend(
            ValidationIssue("platform", "manifest", message)
            for message in validate_manifests(packages)
        )
        for app_id, app in world.apps.items():
            if not app.current_user:
                issues.append(
                    ValidationIssue(app_id, "current_user", "missing app user")
                )
            try:
                json.dumps(app._snapshot_runtime(), ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                issues.append(ValidationIssue(app_id, "snapshot", str(exc)))

        return issues

    def assert_valid(self, world) -> None:
        issues = self.validate_world(world)
        if issues:
            detail = "; ".join(
                f"{item.app_id}.{item.path}: {item.message}" for item in issues
            )
            raise ValueError(f"invalid app package: {detail}")
