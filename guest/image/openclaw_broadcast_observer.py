"""Pinned build-time observation of original Gateway broadcast frames.

No event is added, removed, renumbered or changed. Observer failure cannot
interrupt the native broadcaster and remains visible to the private query.
"""

import hashlib
import json
from pathlib import Path

MANIFEST = Path(__file__).with_name("patches") / "openclaw-broadcast-observer.json"


def patch_bytes(data, manifest):
    if hashlib.sha256(data).hexdigest() != manifest["source_sha256"]:
        raise ValueError("broadcast observer requires exact pinned upstream")
    before = manifest["before"].encode()
    if data.count(before) != 1:
        raise ValueError("broadcast observer patch is ambiguous")
    result = data.replace(before, manifest["after"].encode())
    if hashlib.sha256(result).hexdigest() != manifest["patched_sha256"]:
        raise ValueError("broadcast observer result differs from source lock")
    return result


def load_manifest(lock):
    correction = lock["broadcast_observer"]
    raw = MANIFEST.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest() != correction["manifest_sha256"]
        or hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        != correction["implementation_sha256"]
    ):
        raise ValueError("broadcast observer build sources differ from lock")
    manifest = json.loads(raw)
    if (
        manifest["id"] != correction["id"]
        or manifest["package_version"] != lock["version"]
        or manifest["patched_sha256"] != correction["patched_sha256"]
    ):
        raise ValueError("broadcast observer source version differs from lock")
    return manifest


def install_patch(package, lock):
    manifest = load_manifest(lock)
    source = package / manifest["path"]
    source.write_bytes(patch_bytes(source.read_bytes(), manifest))
    return {key: manifest[key] for key in ["id", "source_sha256", "patched_sha256"]}
