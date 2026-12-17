"""Native software recipes are data, with no Engine plugin or root build hook."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.core.package_identity import valid_package_id


REFERENCE = re.compile(
    r"native-software://([a-z0-9][a-z0-9._-]*)@([A-Za-z0-9][A-Za-z0-9._-]*)\Z"
)
SHA256 = re.compile(r"[a-f0-9]{64}\Z")


def load_package(root):
    root = Path(root)
    path = root / "software.json"
    if root.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("native software requires a real software.json")
    raw = path.read_bytes()
    if len(raw) > 64 * 1024:
        raise ValueError("native software manifest exceeds 64 KiB")
    value = json.loads(raw)
    if type(value) is not dict or set(value) != {
        "schema_id",
        "engine_version",
        "package_id",
        "release_id",
        "version",
        "display_name",
        "platform",
        "interfaces",
        "apt_packages",
        "commands",
        "probe",
    }:
        raise ValueError(
            "native software manifest fields differ from the current contract"
        )
    if (
        value["schema_id"] != "lifeworld.native-software-package"
        or value["engine_version"] != ENGINE_VERSION
    ):
        raise ValueError("native software requires the current LifeWorld format")
    if not valid_package_id(value["package_id"]) or not valid_package_id(
        value["release_id"]
    ):
        raise ValueError("invalid native software identity")
    for key in ("display_name", "version"):
        if (
            type(value[key]) is not str
            or not value[key].strip()
            or len(value[key]) > 120
        ):
            raise ValueError("invalid native software " + key)
    if value["platform"] != {
        "os": "Ubuntu 22.04",
        "architecture": "x86_64",
        "compute": "cpu",
    } or value["interfaces"] != ["cli"]:
        raise ValueError(
            "native software currently requires Ubuntu 22.04 x86_64 CPU/CLI"
        )
    packages = value["apt_packages"]
    if type(packages) is not dict or not 1 <= len(packages) <= 100:
        raise ValueError("native software requires exact distro packages")
    for name, version in packages.items():
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name)
            or type(version) is not str
            or not re.fullmatch(r"[0-9][A-Za-z0-9:~+.-]*", version)
        ):
            raise ValueError("native software APT selections must pin exact versions")
    commands = value["commands"]
    if type(commands) is not dict or not commands:
        raise ValueError("native software requires ordinary CLI commands")
    for name, path in commands.items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or path != "/usr/bin/" + name:
            raise ValueError("native software command must be its distro executable")
    if value["probe"] not in {"ffmpeg", "blender"}:
        raise ValueError(
            "native software requires a supported real CPU capability probe"
        )
    required = {"ffmpeg": {"ffmpeg", "ffprobe"}, "blender": {"blender"}}[value["probe"]]
    if set(commands) != required or value["probe"] not in packages:
        raise ValueError("native software commands differ from the capability probe")
    return {**value, "manifest_sha256": hashlib.sha256(raw).hexdigest()}


def requirement(package):
    return {
        key: package[key]
        for key in (
            "package_id",
            "release_id",
            "version",
            "manifest_sha256",
            "commands",
        )
    }


def resolve_packages(rows, registry):
    if type(rows) is not list or len(rows) > 32:
        raise ValueError("desktop.native_software must be at most 32 pinned packages")
    result = []
    identities = set()
    commands = set()
    registry = Path(registry).resolve()
    for row in rows:
        if type(row) is not dict or set(row) != {"ref", "manifest_sha256"}:
            raise ValueError(
                "native software selection requires ref and manifest_sha256"
            )
        match = REFERENCE.fullmatch(row["ref"]) if type(row["ref"]) is str else None
        if (
            not match
            or type(row["manifest_sha256"]) is not str
            or not SHA256.fullmatch(row["manifest_sha256"])
        ):
            raise ValueError("native software selection is not pinned")
        package_id, release_id = match.groups()
        if not valid_package_id(package_id) or not valid_package_id(release_id):
            raise ValueError("invalid native software reference")
        root = registry / "native-software" / package_id / release_id
        if registry not in root.resolve().parents or any(
            p.is_symlink() for p in (root, root.parent, root.parent.parent)
        ):
            raise ValueError("native software reference escapes the registry")
        package = load_package(root)
        if (
            package["package_id"],
            package["release_id"],
            package["manifest_sha256"],
        ) != (package_id, release_id, row["manifest_sha256"]):
            raise ValueError(
                "native software source identity differs from the Task pin"
            )
        if package_id in identities or commands.intersection(package["commands"]):
            raise ValueError(
                "native software contains conflicting revisions or commands"
            )
        identities.add(package_id)
        commands.update(package["commands"])
        result.append(requirement(package))
    return result
