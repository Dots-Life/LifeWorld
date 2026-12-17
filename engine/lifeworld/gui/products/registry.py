"""Product assets resolved from the installed application package."""
from __future__ import annotations
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from jinja2 import Environment

@dataclass(frozen=True)
class ProductBundle:
    app_id: str
    display_name: str
    template: str
    receipt_template: str | None
    icon_path: Path
    design_signature: str
    metadata: dict[str, Any]
    root: Path

    def icon_svg(self) -> str:
        return self.icon_path.read_text(encoding="utf-8")


def _owned_template(root: Path, app_id: str, value: object, default: str) -> str:
    relative = str(value or default).removeprefix(f"{app_id}/")
    path = (root / relative).resolve()
    if root.resolve() not in path.parents or not path.is_file():
        raise ValueError(f"{app_id} product template is missing or leaves its package: {relative}")
    Environment().parse(path.read_text(encoding="utf-8"))
    return relative


def get_product_bundle(app_id: str, package=None) -> ProductBundle | None:
    if package is None:
        from lifeworld.apps.package_schema import load_installed_package
        package = load_installed_package(app_id)
    root = package.client_root()
    manifest = root / "product.json"
    if not manifest.is_file():
        return None
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    if metadata.get("app_id") != app_id:
        raise ValueError(f"product package id mismatch: {app_id}")
    return ProductBundle(
        app_id, package.display_name,
        _owned_template(root, app_id, metadata.get("template"), "index.html"),
        _owned_template(root, app_id, metadata["receipt_template"], "result.html") if metadata.get("receipt_template") else None,
        package.client_file(package.client.icon), str(metadata.get("design_signature", "")), metadata, root,
    )


def list_product_bundles() -> dict[str, ProductBundle]:
    from lifeworld.apps.package_schema import list_installed_packages
    return {app_id: product for app_id, package in list_installed_packages().items() if (product := get_product_bundle(app_id, package)) is not None}


def validate_product_bundles(app_ids: set[str]) -> list[str]:
    errors = []
    for app_id in sorted(app_ids):
        try:
            product = get_product_bundle(app_id)
            if product is None or not product.design_signature:
                errors.append(f"{app_id} has no complete product package")
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
    return errors
