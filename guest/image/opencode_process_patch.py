"""Hash-locked build correction for OpenCode's detached-shell exit receipt.

The pinned CrossSpawnSpawner resolves exitCode only on the Node ``close``
event. A detached descendant can keep stdout open after its parent exits, so
the shell tool cannot return and the descendant's continuation never runs.
Resolve the real process exit on the next event-loop turn, allowing queued
output to drain without awaiting inherited pipe EOF. No prompt is injected.
"""

import hashlib
import json
from pathlib import Path


def load_pinned_manifest(source):
    correction = source["correction"]
    implementation = Path(__file__)
    manifest_path = implementation.with_name("opencode-process-patch.json")
    for path, expected in (
        (implementation, correction["implementation_sha256"]),
        (manifest_path, correction["manifest_sha256"]),
    ):
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(
                "OpenCode correction source differs from lock: " + path.name
            )
    manifest = json.loads(manifest_path.read_bytes())
    if (
        manifest["upstream_version"] != source["version"]
        or manifest["id"] != correction["id"]
        or manifest["patched_binary_sha256"] != correction["patched_binary_sha256"]
    ):
        raise ValueError("OpenCode correction identity differs from source lock")
    return manifest


def apply_patch_bytes(data, manifest=None):
    if manifest is None:
        manifest = json.loads(
            Path(__file__).with_name("opencode-process-patch.json").read_text()
        )
    if (
        manifest["schema_id"] != "lifeworld.native_opencode_correction"
        or manifest["engine_version"] != "lifeworld-v2.7"
    ):
        raise ValueError("unsupported native OpenCode correction manifest")
    digest = hashlib.sha256(data).hexdigest()
    if digest not in {
        manifest["upstream_binary_sha256"],
        manifest["patched_binary_sha256"],
    }:
        raise ValueError(
            "native OpenCode binary differs from the pinned correction input"
        )
    if digest == manifest["upstream_binary_sha256"]:
        for replacement in manifest["replacements"]:
            before, after = (
                replacement["before"].encode(),
                replacement["after"].encode(),
            )
            if not before or len(before) != len(after):
                raise ValueError(
                    "native OpenCode correction must preserve source length"
                )
            if data.count(before) != replacement["count"]:
                raise ValueError(
                    "native OpenCode correction source match count differs"
                )
            data = data.replace(before, after)
    if hashlib.sha256(data).hexdigest() != manifest["patched_binary_sha256"]:
        raise ValueError("native OpenCode correction output digest differs")
    return data, {
        "id": manifest["id"],
        "upstream_version": manifest["upstream_version"],
        "upstream_binary_sha256": manifest["upstream_binary_sha256"],
        "patched_binary_sha256": manifest["patched_binary_sha256"],
        "binary_size": len(data),
    }
