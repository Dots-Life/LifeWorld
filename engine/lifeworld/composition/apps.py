"""Separate an App's source identity from its installed identity and address."""

from dataclasses import replace
import re

from lifeworld.apps.package_schema import AppPackageError
from .values import name


def install_identity(package, deployment):
    if deployment is None:
        return package
    if type(deployment) is not dict or set(deployment) != {
        "id",
        "domain",
        "display_name",
    }:
        raise AppPackageError("App deployment requires id, domain and display_name")
    app_id = name(deployment["id"], "App installation")
    domain = deployment["domain"]
    if (
        not isinstance(domain, str)
        or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", domain
        )
        or domain.endswith((".localhost", ".local", ".test", ".invalid", ".example"))
    ):
        raise AppPackageError(
            "App installation requires a routable fictional product hostname"
        )
    display = deployment["display_name"]
    if not isinstance(display, str) or not display.strip():
        raise AppPackageError("App installation requires a display name")
    product = package.product_contract

    def rebind(binding):
        return replace(binding, source=replace(binding.source, app_id=app_id))

    return replace(
        package,
        app_id=app_id,
        domain=domain,
        display_name=display,
        source_app_id=package.source_app_id or package.app_id,
        requested_permissions=replace(package.requested_permissions, app_id=app_id),
        product_contract=replace(
            product,
            presentation_bindings=tuple(
                rebind(v) for v in product.presentation_bindings
            ),
            selection_bindings=tuple(rebind(v) for v in product.selection_bindings),
        ),
    )
