"""Raise @deepseek-ai/dsh-llm-pi-ai default stream idle timeout from 300s to 900s (I-7b).

Slow reasoning turns and queued high-concurrency requests can exceed 300 seconds
before emitting the first/next SSE token. Keeping the fallback default aligned
with the 900s (15 minute) provider timeout prevents premature TIMEOUT aborts.
"""

import hashlib
import json
from pathlib import Path

MANIFEST = Path(__file__).with_name("patches") / "dsh-stream-timeout.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def patch_bytes(data, manifest):
    if digest(data) != manifest["source_sha256"]:
        raise ValueError("DSH stream-timeout correction requires exact upstream")
    text = data.decode()
    for replacement in manifest["replacements"]:
        if text.count(replacement["before"]) != 1:
            raise ValueError("DSH stream-timeout correction is ambiguous")
        text = text.replace(replacement["before"], replacement["after"])
    result = text.encode()
    if digest(result) != manifest["patched_sha256"]:
        raise ValueError("DSH stream-timeout correction differs from lock")
    return result


def load_manifest(lock):
    correction = lock["stream_timeout"]
    raw = MANIFEST.read_bytes()
    if (
        digest(raw) != correction["manifest_sha256"]
        or digest(Path(__file__).read_bytes()) != correction["implementation_sha256"]
    ):
        raise ValueError("DSH stream-timeout build inputs differ from lock")
    manifest = json.loads(raw)
    if manifest["package_version"] != lock["version"] or any(
        manifest[key] != correction[key]
        for key in ("id", "source_sha256", "patched_sha256")
    ):
        raise ValueError("DSH stream-timeout version differs from lock")
    return manifest


def install_patch(package, lock):
    manifest = load_manifest(lock)
    source = package / manifest["path"]
    source.write_bytes(patch_bytes(source.read_bytes(), manifest))
    return {key: manifest[key] for key in ("id", "source_sha256", "patched_sha256")}
