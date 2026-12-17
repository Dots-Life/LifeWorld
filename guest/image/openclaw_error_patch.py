"""Preserve the pinned SDK's observed error through native overflow recovery.

The coding SDK removes an overflow assistant from its replay context before
compacting. Its terminal event still owns that error; a previous tool-call
assistant must not replace it when the outer runner decides whether to recover.
"""

import hashlib
import json
from pathlib import Path

MANIFEST = Path(__file__).with_name("patches") / "openclaw-attempt-error.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def patch_bytes(data, manifest):
    if digest(data) != manifest["source_sha256"]:
        raise ValueError("OpenClaw attempt-error correction requires exact upstream")
    text = data.decode()
    for replacement in manifest["replacements"]:
        if text.count(replacement["before"]) != 1:
            raise ValueError("OpenClaw attempt-error correction is ambiguous")
        text = text.replace(replacement["before"], replacement["after"])
    result = text.encode()
    if digest(result) != manifest["patched_sha256"]:
        raise ValueError("OpenClaw attempt-error correction differs from lock")
    return result


def load_manifest(lock):
    correction = lock["attempt_error"]
    raw = MANIFEST.read_bytes()
    if (
        digest(raw) != correction["manifest_sha256"]
        or digest(Path(__file__).read_bytes()) != correction["implementation_sha256"]
    ):
        raise ValueError("OpenClaw attempt-error build inputs differ from lock")
    manifest = json.loads(raw)
    if manifest["package_version"] != lock["version"] or any(
        manifest[key] != correction[key]
        for key in ("id", "source_sha256", "patched_sha256")
    ):
        raise ValueError("OpenClaw attempt-error version differs from lock")
    return manifest


def install_patch(package, lock):
    manifest = load_manifest(lock)
    source = package / manifest["path"]
    source.write_bytes(patch_bytes(source.read_bytes(), manifest))
    return {key: manifest[key] for key in ("id", "source_sha256", "patched_sha256")}
