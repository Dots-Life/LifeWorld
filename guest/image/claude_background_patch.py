"""Build-time, hash-locked Claude background, shell and Cron storage corrections.

Only an unbound native image may install this correction. It keeps the native
scheduler, input queue, background registry, task notifications and EOF cleanup
owner; no controller creates or resubmits a scheduled prompt.
The shell keeps the image's ordinary grep, whose permanent read errors terminate
normally, instead of replacing it with the native ugrep that spins on EPERM.
Durable Cron mutations run without an asynchronous read/write gap and publish
by atomic rename. Native firing, task ownership and expiry policies are retained.
"""

import argparse
import hashlib
import json
from pathlib import Path


def load_pinned_manifest(source):
    """Verify the exact build implementation and correction declared by the lock."""
    correction = source["correction"]
    implementation = Path(__file__)
    manifest_path = implementation.with_name("claude-background-patch.json")
    manifest_bytes = manifest_path.read_bytes()
    for path, content, expected in (
        (
            implementation,
            implementation.read_bytes(),
            correction["implementation_sha256"],
        ),
        (manifest_path, manifest_bytes, correction["manifest_sha256"]),
    ):
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError(
                "Claude correction build source differs from lock: " + path.name
            )
    manifest = json.loads(manifest_bytes)
    if (
        manifest["upstream_version"] != source["version"]
        or manifest["id"] != correction["id"]
        or manifest["patched_binary_sha256"] != correction["patched_binary_sha256"]
    ):
        raise ValueError("Claude correction identity differs from source lock")
    return manifest


def apply_patch_bytes(data, manifest=None):
    """Return the corrected binary and its provenance; reject every unknown input."""
    if manifest is None:
        manifest = json.loads(
            Path(__file__).with_name("claude-background-patch.json").read_text()
        )
    if (
        manifest["schema_id"] != "lifeworld.native_claude_correction"
        or manifest["engine_version"] != "lifeworld-v2.7"
    ):
        raise ValueError("unsupported native Claude correction manifest")
    digest = hashlib.sha256(data).hexdigest()
    if digest not in {
        manifest["upstream_binary_sha256"],
        manifest["patched_binary_sha256"],
    }:
        raise ValueError(
            "native Claude binary differs from the pinned correction input"
        )
    if digest == manifest["upstream_binary_sha256"]:
        for replacement in manifest["replacements"]:
            before = replacement["before"].encode()
            after = replacement["after"].encode()
            if not before or len(before) != len(after):
                raise ValueError("native Claude correction must preserve source length")
            if data.count(before) != replacement["count"]:
                raise ValueError("native Claude correction source match count differs")
            data = data.replace(before, after)
    if hashlib.sha256(data).hexdigest() != manifest["patched_binary_sha256"]:
        raise ValueError("native Claude correction output digest differs")
    return data, {
        "id": manifest["id"],
        "upstream_version": manifest["upstream_version"],
        "upstream_binary_sha256": manifest["upstream_binary_sha256"],
        "patched_binary_sha256": manifest["patched_binary_sha256"],
        "binary_size": len(data),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.input.resolve() == args.output.resolve():
        parser.error("provide a separate output; never patch a live executable")
    corrected, receipt = apply_patch_bytes(args.input.read_bytes())
    with args.output.open("xb") as stream:
        stream.write(corrected)
    args.output.chmod(args.input.stat().st_mode & 0o777)
    print(json.dumps(receipt, sort_keys=True))
