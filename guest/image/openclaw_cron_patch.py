"""Pinned native cron corrections and observation of its outer reply completion.

No event or message is created by this patch. OpenClaw's own Cron service still
owns registering, cancelling, firing, queuing and consuming every system event.
"""

import hashlib
import json
from pathlib import Path


MANIFEST = Path(__file__).with_name("patches") / "openclaw-targeted-cron.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def patch_bytes(data, manifest):
    if digest(data) != manifest["source_sha256"]:
        raise ValueError(
            "OpenClaw targeted-cron patch requires its exact original source"
        )
    text = data.decode()
    for replacement in manifest["replacements"]:
        before = replacement["before"]
        if text.count(before) != 1:
            raise ValueError("OpenClaw targeted-cron correction is ambiguous")
        text = text.replace(before, replacement["after"])
    result = text.encode()
    if digest(result) != manifest["patched_sha256"]:
        raise ValueError(
            "OpenClaw targeted-cron correction result differs from its lock"
        )
    return result


def load_manifest(lock):
    correction = lock["correction"]
    raw = MANIFEST.read_bytes()
    if (
        digest(raw) != correction["manifest_sha256"]
        or digest(Path(__file__).read_bytes()) != correction["implementation_sha256"]
    ):
        raise ValueError("OpenClaw targeted-cron build inputs differ from their lock")
    manifest = json.loads(raw)
    if (
        manifest["package_version"] != lock["version"]
        or manifest["id"] != correction["id"]
    ):
        raise ValueError(
            "OpenClaw targeted-cron correction version differs from its package"
        )
    if manifest["patched_sha256"] != correction["patched_sha256"]:
        raise ValueError("OpenClaw current correction differs from source lock")
    return manifest


def install_patch(package, lock):
    manifest = load_manifest(lock)
    source = package / manifest["path"]
    source.write_bytes(patch_bytes(source.read_bytes(), manifest))
    return {
        "id": manifest["id"],
        "manifest_sha256": digest(MANIFEST.read_bytes()),
        "patched_sha256": manifest["patched_sha256"],
    }
