"""Build-time backport of Xserver's bounded EnqueueEvent copy.

Upstream commit 2ef5ef57bd37a8bec2ac454053b283c6f87c3b40 changes one
memcpy to CopyPartialInternalEvent. Preserve this pinned Ubuntu executable's
ABI and other distro fixes: load the event's byte length, then use REP MOVSB.
Only an offline, unbound image may install these hash-locked instructions.
"""

import hashlib
import json
from pathlib import Path


def apply_patch_bytes(data, manifest=None):
    if manifest is None:
        manifest = json.loads(
            Path(__file__).with_name("xvfb-event-copy-patch.json").read_text()
        )
    if manifest["schema_id"] != "lifeworld.native_xvfb_correction":
        raise ValueError("unsupported Xvfb correction manifest")
    digest = hashlib.sha256(data).hexdigest()
    if digest not in {
        manifest["upstream_binary_sha256"],
        manifest["patched_binary_sha256"],
    }:
        raise ValueError("Xvfb differs from the pinned correction input")
    if digest == manifest["upstream_binary_sha256"]:
        result = bytearray(data)
        for replacement in manifest["replacements"]:
            offset = replacement["offset"]
            before = bytes.fromhex(replacement["before"])
            after = bytes.fromhex(replacement["after"])
            if not before or len(before) != len(after):
                raise ValueError("Xvfb correction must preserve executable length")
            if result[offset : offset + len(before)] != before:
                raise ValueError("Xvfb correction instruction differs")
            result[offset : offset + len(before)] = after
        data = bytes(result)
    if hashlib.sha256(data).hexdigest() != manifest["patched_binary_sha256"]:
        raise ValueError("Xvfb correction output digest differs")
    return data, {
        key: manifest[key]
        for key in (
            "id",
            "upstream_commit",
            "upstream_binary_sha256",
            "patched_binary_sha256",
        )
    }


def load_pinned_manifest(source):
    for name, expected in (
        ("xvfb_event_copy_patch.py", source["implementation_sha256"]),
        ("xvfb-event-copy-patch.json", source["manifest_sha256"]),
    ):
        if (
            hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
            != expected
        ):
            raise ValueError("Xvfb correction build source differs from lock")
    manifest = json.loads(
        Path(__file__).with_name("xvfb-event-copy-patch.json").read_text()
    )
    if manifest["patched_binary_sha256"] != source["patched_binary_sha256"]:
        raise ValueError("Xvfb correction identity differs from source lock")
    abi = manifest.get("event_abi", {})
    if abi.get("type_offset") != 4 or abi.get("length_offset") != 8:
        raise ValueError("Xvfb correction disagrees with the verified Xserver ABI")
    return manifest


def install(root, source):
    manifest = load_pinned_manifest(source)
    binary = root / "usr/bin/Xvfb"
    if binary.is_symlink() or binary.stat().st_uid != 0:
        raise ValueError("Xvfb must be a root-owned regular executable")
    corrected, receipt = apply_patch_bytes(binary.read_bytes(), manifest)
    binary.write_bytes(corrected)
    binary.chmod(0o755)
    destination = root / "usr/local/share/desktop-helpers/xvfb-correction.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ValueError("Xvfb correction receipt must not be a symlink")
    destination.write_text(json.dumps(receipt, sort_keys=True) + "\n")
    destination.chmod(0o444)
    return receipt
