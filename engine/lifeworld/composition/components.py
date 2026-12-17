"""Stateful SDK components have pinned code and an explicit real owner.

They need no artificial organization or world overlay. Their private record
schemas, service contracts and instance templates come from their source package.
"""

import re

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.plugins.manifest import load_manifest
from lifeworld.plugins.source_registry import resolve_component
from lifeworld.task_package.content_packages import (
    LoadedContentPackage,
    _directory_digest,
)


def resolve_component_package(reference):
    if not isinstance(reference, str) or not re.fullmatch(
        r"component://[a-z0-9][a-z0-9._-]*@[a-zA-Z0-9][a-zA-Z0-9._-]*", reference
    ):
        raise AppPackageError(
            "component requires a pinned component://package@version reference"
        )
    package, version = reference.removeprefix("component://").split("@")
    root = resolve_component("component", package, version)
    manifest = load_manifest(root)
    return LoadedContentPackage(
        "component", reference, root, manifest.value, _directory_digest(root)
    )


def validate_owner(owner):
    if (
        type(owner) is not dict
        or set(owner) != {"kind", "ref"}
        or owner["kind"] not in {"app", "organization", "person"}
        or type(owner["ref"]) is not str
        or not owner["ref"]
        or owner["ref"] != owner["ref"].strip()
        or any(c in owner["ref"] for c in "*?[]")
    ):
        raise AppPackageError(
            "component owner requires an exact app, organization or person reference"
        )
    return dict(owner)
