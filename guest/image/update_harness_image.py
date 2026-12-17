"""Maintain pinned harness files in an unbound, verified ext4 guest image.

This is an offline build operation, not a guest startup or runtime patch path.
The verified base remains unchanged; only the declared native patches, locked
client sources and their protected installation receipt may change.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from claude_background_patch import apply_patch_bytes, load_pinned_manifest
from guest_paths import AGENTS_RECEIPT, AGENTS_ROOT, CLIENT_ROOT
from install_harnesses import (
    HOST_ONLY_CLIENTS,
    OBSOLETE_GUEST_CLIENTS,
    SESSION_HOOK_CLIENTS,
    download,
    sha256,
)
from openclaw_broadcast_observer import (
    load_manifest as load_broadcast_manifest,
)
from openclaw_broadcast_observer import (
    patch_bytes as patch_broadcast_bytes,
)
from openclaw_cron_patch import (
    load_manifest as load_cron_manifest,
)
from openclaw_cron_patch import (
    patch_bytes as patch_cron_bytes,
)
from openclaw_error_patch import (
    load_manifest as load_error_manifest,
)
from openclaw_error_patch import (
    patch_bytes as patch_error_bytes,
)
from opencode_process_patch import (
    apply_patch_bytes as patch_opencode,
)
from opencode_process_patch import (
    load_pinned_manifest as load_opencode_manifest,
)

RECEIPT = AGENTS_RECEIPT
CLAUDE = AGENTS_ROOT + "/claude/claude"
OPENCODE = AGENTS_ROOT + "/opencode/bin/opencode"
CLIENTS = CLIENT_ROOT + "/"


def quote(value):
    value = str(value)
    if any(c in value for c in ("\n", "\r", "\x00")):
        raise ValueError("unsupported control character in image path")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def debugfs(image, command, *, write=False, installed_at=None):
    result = subprocess.run(
        ["debugfs", *(["-w"] if write else []), "-R", command, str(image)],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            **(
                {"E2FSPROGS_FAKE_TIME": str(installed_at)}
                if installed_at is not None
                else {}
            ),
        },
    )
    errors = [
        line
        for line in result.stderr.splitlines()
        if line and not line.startswith("debugfs ")
    ]
    if errors:
        raise ValueError("offline image operation failed: " + "\n".join(errors))
    return result.stdout


def metadata(image, path):
    value = debugfs(image, "stat " + quote(path))
    kind = re.search(r"Type:\s+(\S+)\s+Mode:\s+([0-7]+)", value)
    owner = re.search(r"User:\s+(\d+)\s+Group:\s+(\d+)", value)
    links = re.search(r"Links:\s+(\d+)", value)
    flags = re.search(r"Flags:\s+(0x[0-9a-f]+)", value)
    acl = re.search(r"File ACL:\s+(\d+)", value)
    if not kind or not owner or not links or not flags or not acl:
        raise ValueError("missing inode metadata: " + path)
    if (
        int(flags[1], 16) not in (0, 0x80000)
        or int(acl[1]) != 0
        or debugfs(image, "ea_list " + quote(path)).strip()
    ):
        raise ValueError("unsupported inode flags or extended attributes: " + path)
    return {
        "type": kind[1],
        "mode": int(kind[2], 8),
        "uid": int(owner[1]),
        "gid": int(owner[2]),
        "links": int(links[1]),
    }


def read_file(image, path, destination, *, mode):
    info = metadata(image, path)
    if info != {"type": "regular", "mode": mode, "uid": 0, "gid": 0, "links": 1}:
        raise ValueError("unexpected protected harness inode: " + path)
    debugfs(image, "dump " + quote(path) + " " + quote(destination))
    if not destination.is_file():
        raise ValueError("image file was not extracted: " + path)
    return destination.read_bytes()


def lock_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def validate_locks(base, target):
    """Allow locked updates and host-source removal, never package/ABI migration."""
    if {k: v for k, v in base.items() if k != "harnesses"} != {
        k: v for k, v in target.items() if k != "harnesses"
    }:
        raise ValueError("non-harness source changes require full image assembly")
    before, after = base["harnesses"], target["harnesses"]
    removed = set(before["clients"]) - set(after["clients"])
    if set(before) != set(after) or removed - OBSOLETE_GUEST_CLIENTS:
        raise ValueError("harness/client removal requires full image assembly")
    if HOST_ONLY_CLIENTS.intersection(after["clients"]):
        raise ValueError("host controller sources cannot be installed as guest clients")
    if SESSION_HOOK_CLIENTS.intersection(after["clients"]):
        raise ValueError("user hooks must be delivered through native settings")
    for name in before:
        if name == "openclaw":
            old = {
                k: v
                for k, v in before[name].items()
                if k not in {"broadcast_observer", "correction", "attempt_error"}
            }
            new = {
                k: v
                for k, v in after[name].items()
                if k not in {"broadcast_observer", "correction", "attempt_error"}
            }
            if (
                old != new
                or (
                    "broadcast_observer" in before[name]
                    and before[name].get("broadcast_observer")
                    != after[name].get("broadcast_observer")
                )
                or (
                    "attempt_error" in before[name]
                    and before[name].get("attempt_error")
                    != after[name].get("attempt_error")
                )
            ):
                raise ValueError("OpenClaw source changes require full image assembly")
        elif (
            name not in ("claude", "opencode", "clients")
            and before[name] != after[name]
        ):
            raise ValueError("other harness changes require full image assembly")
    # The shared Claude patch implementation validates its exact input and output.
    if any(
        before["claude"].get(k) != after["claude"].get(k)
        for k in ("archive", "version")
    ):
        raise ValueError("Claude upstream changes require full image assembly")
    if "opencode" in before and {
        k: v for k, v in before["opencode"].items() if k != "correction"
    } != {k: v for k, v in after["opencode"].items() if k != "correction"}:
        raise ValueError("OpenCode upstream changes require full image assembly")


def require_absent(image, path):
    """Reject an added client if any inode already occupies its declared name."""
    parent, name = str(Path(path).parent), Path(path).name
    entries = debugfs(image, "ls -p " + quote(parent)).splitlines()
    names = set()
    for entry in entries:
        if not entry:
            continue
        fields = entry.split("/")
        if len(fields) != 8 or fields[0] or fields[-1] or not fields[1].isdigit():
            raise ValueError("unexpected image directory listing: " + parent)
        names.add(fields[5])
    if not {".", ".."} <= names or name in names:
        raise ValueError("added client path is not absent in base image: " + path)


def replace_file(image, path, source, *, mode, installed_at, create=False):
    if create:
        require_absent(image, path)
    else:
        debugfs(image, "rm " + quote(path), write=True, installed_at=installed_at)
    debugfs(
        image,
        "write " + quote(source) + " " + quote(path),
        write=True,
        installed_at=installed_at,
    )
    fields = {
        "mode": "0" + format(0o100000 | mode, "o"),
        "uid": "0",
        "gid": "0",
        **{
            name: "@" + str(installed_at)
            for name in ("atime", "mtime", "ctime", "crtime")
        },
        **{name + "_extra": "0" for name in ("atime", "mtime", "ctime", "crtime")},
    }
    for field, value in fields.items():
        debugfs(
            image,
            "set_inode_field " + quote(path) + " " + field + " " + value,
            write=True,
            installed_at=installed_at,
        )
    timestamps = re.findall(
        r"(?:atime|mtime|ctime|crtime): 0x([0-9a-f]+):([0-9a-f]+)",
        debugfs(image, "stat " + quote(path)),
    )
    if len(timestamps) != 4 or any(
        int(sec, 16) != installed_at or int(extra, 16) for sec, extra in timestamps
    ):
        raise ValueError("image inode timestamps were not normalized: " + path)


def remove_obsolete_client(image, name, expected, destination, *, installed_at):
    """Remove only a hash-verified obsolete private client from an offline image."""
    if name not in OBSOLETE_GUEST_CLIENTS:
        raise ValueError("client removal requires full image assembly")
    path = CLIENTS + name
    original = read_file(image, path, destination, mode=0o444)
    if hashlib.sha256(original).hexdigest() != expected:
        raise ValueError("removed client differs from baseline lock: " + name)
    debugfs(image, "rm " + quote(path), write=True, installed_at=installed_at)
    require_absent(image, path)
    return original


def build(args):
    base = args.base_image.resolve(strict=True)
    if sha256(base) != args.base_sha256:
        raise ValueError("base image SHA-256 mismatch")
    base_source_bytes = args.base_sources.read_bytes()
    base_sources = json.loads(base_source_bytes)
    source_path = Path(__file__).with_name("sources.json")
    source_bytes = source_path.read_bytes()
    target_sources = json.loads(source_bytes)
    builder_bytes = Path(__file__).read_bytes()
    validate_locks(base_sources, target_sources)
    old_lock, new_lock = base_sources["harnesses"], target_sources["harnesses"]
    installed_at = target_sources["installed_at"]
    clients = (
        args.harbor_root.resolve(strict=True) / "packages/harbor-cua/src/harbor_cua"
    )
    args.output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="harness-image-update-") as work:
        work = Path(work)
        receipt_bytes = read_file(base, RECEIPT, work / "receipt.json", mode=0o444)
        receipt = json.loads(receipt_bytes)
        if (
            receipt["source_lock_sha256"] != lock_digest(old_lock)
            or receipt["clients"] != old_lock["clients"]
        ):
            raise ValueError("base image harness receipt does not match base sources")
        original = read_file(base, CLAUDE, work / "claude", mode=0o755)
        patched, patch_receipt = rebuild_claude(
            original,
            old_lock["claude"],
            receipt["native_patches"]["claude"],
            new_lock["claude"],
            args.download_cache.resolve(),
        )
        changes = [(CLAUDE, original, patched, 0o755)] if patched != original else []
        original_code = read_file(base, OPENCODE, work / "opencode", mode=0o755)
        patched_code, code_receipt = rebuild_opencode(
            original_code,
            old_lock["opencode"],
            receipt["native_patches"].get("opencode"),
            new_lock["opencode"],
        )
        if patched_code != original_code:
            changes.append((OPENCODE, original_code, patched_code, 0o755))
        for name in sorted(set(old_lock["clients"]) - set(new_lock["clients"])):
            old = read_file(base, CLIENTS + name, work / name, mode=0o444)
            if hashlib.sha256(old).hexdigest() != old_lock["clients"][name]:
                raise ValueError("removed client differs from baseline lock: " + name)
            changes.append((CLIENTS + name, old, None, 0o444))
        for name, expected in new_lock["clients"].items():
            if not name or name in (".", "..") or Path(name).name != name:
                raise ValueError("invalid locked client filename")
            source_bytes_for_client = (clients / name).read_bytes()
            if hashlib.sha256(source_bytes_for_client).hexdigest() != expected:
                raise ValueError("client source differs from lock: " + name)
            if name not in old_lock["clients"]:
                require_absent(base, CLIENTS + name)
                changes.append((CLIENTS + name, None, source_bytes_for_client, 0o444))
                continue
            old = read_file(base, CLIENTS + name, work / name, mode=0o444)
            if hashlib.sha256(old).hexdigest() != old_lock["clients"][name]:
                raise ValueError(
                    "base image client differs from baseline lock: " + name
                )
            if old_lock["clients"][name] != expected:
                changes.append((CLIENTS + name, old, source_bytes_for_client, 0o444))
        native_patches = {
            **receipt.get("native_patches", {}),
            "claude": patch_receipt,
            "opencode": code_receipt,
        }
        if old_lock["openclaw"]["correction"] != new_lock["openclaw"]["correction"]:
            manifest = load_cron_manifest(new_lock["openclaw"])
            package_path = (
                AGENTS_ROOT + "/openclaw/node_modules/openclaw/" + manifest["path"]
            )
            original = read_file(
                base, package_path, work / "openclaw-cron.js", mode=0o644
            )
            patched = rebuild_openclaw_cron(
                original,
                old_lock["openclaw"],
                native_patches["openclaw"],
                new_lock["openclaw"],
                args.download_cache.resolve(),
            )
            changes.append((package_path, original, patched, 0o644))
            native_patches["openclaw"] = {
                **native_patches["openclaw"],
                "id": manifest["id"],
                "patched_sha256": manifest["patched_sha256"],
                "manifest_sha256": new_lock["openclaw"]["correction"][
                    "manifest_sha256"
                ],
            }
        if new_lock.get("openclaw", {}).get("broadcast_observer"):
            manifest = load_broadcast_manifest(new_lock["openclaw"])
            package_path = (
                AGENTS_ROOT + "/openclaw/node_modules/openclaw/" + manifest["path"]
            )
            original = read_file(
                base, package_path, work / "openclaw-broadcaster.js", mode=0o644
            )
            if old_lock["openclaw"].get("broadcast_observer"):
                if hashlib.sha256(original).hexdigest() != manifest["patched_sha256"]:
                    raise ValueError("base image broadcast observer differs from lock")
            else:
                patched = patch_broadcast_bytes(original, manifest)
                changes.append((package_path, original, patched, 0o644))
            native_patches["openclaw"] = {
                **native_patches["openclaw"],
                "broadcast_observer": {
                    key: manifest[key]
                    for key in ["id", "source_sha256", "patched_sha256"]
                },
            }
        manifest = load_error_manifest(new_lock["openclaw"])
        package_path = (
            AGENTS_ROOT + "/openclaw/node_modules/openclaw/" + manifest["path"]
        )
        original = read_file(
            base, package_path, work / "openclaw-attempt.js", mode=0o644
        )
        error_receipt = {
            key: manifest[key] for key in ("id", "source_sha256", "patched_sha256")
        }
        if old_lock["openclaw"].get("attempt_error"):
            if (
                hashlib.sha256(original).hexdigest() != manifest["patched_sha256"]
                or native_patches["openclaw"].get("attempt_error") != error_receipt
            ):
                raise ValueError(
                    "base image attempt-error correction differs from lock"
                )
        else:
            patched = patch_error_bytes(original, manifest)
            changes.append((package_path, original, patched, 0o644))
        native_patches["openclaw"]["attempt_error"] = error_receipt
        receipt.update(
            source_lock_sha256=lock_digest(new_lock),
            clients=new_lock["clients"],
            native_patches=native_patches,
        )
        changes.append(
            (
                RECEIPT,
                receipt_bytes,
                (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode(),
                0o444,
            )
        )
        candidate = work / "rootfs.ext4"
        subprocess.run(
            ["cp", "--reflink=auto", "--sparse=always", str(base), str(candidate)],
            check=True,
        )
        candidate.chmod(0o600)
        modified = []
        for index, (path, old, new, mode) in enumerate(changes):
            if new is None:
                if old is None:
                    raise ValueError("client removal requires verified base bytes")
                remove_obsolete_client(
                    candidate,
                    Path(path).name,
                    hashlib.sha256(old).hexdigest(),
                    work / ("removed-" + str(index)),
                    installed_at=installed_at,
                )
                modified.append(
                    {
                        "path": path,
                        "before_sha256": hashlib.sha256(old).hexdigest(),
                        "after_sha256": None,
                        "operation": "remove",
                    }
                )
                continue
            source = work / ("replacement-" + str(index))
            source.write_bytes(new)
            replace_file(
                candidate,
                path,
                source,
                mode=mode,
                installed_at=installed_at,
                create=old is None,
            )
            readback = read_file(
                candidate, path, work / ("readback-" + str(index)), mode=mode
            )
            if readback != new:
                raise ValueError(
                    "image update did not preserve requested bytes: " + path
                )
            modified.append(
                {
                    "path": path,
                    "before_sha256": hashlib.sha256(old).hexdigest()
                    if old is not None
                    else None,
                    "after_sha256": hashlib.sha256(new).hexdigest(),
                    "mode": oct(mode),
                    "uid": 0,
                    "gid": 0,
                }
            )
        check = subprocess.run(
            ["e2fsck", "-fn", str(candidate)],
            check=True,
            capture_output=True,
            text=True,
        )
        (args.output / "e2fsck.log").write_text(check.stdout + check.stderr)
        digest = sha256(candidate)
        destination = args.output / ("rootfs-" + digest[:16] + ".ext4")
        subprocess.run(
            [
                "cp",
                "--reflink=auto",
                "--sparse=always",
                str(candidate),
                str(destination),
            ],
            check=True,
        )
        destination.chmod(0o444)
        if sha256(destination) != digest or sha256(base) != args.base_sha256:
            raise ValueError("sealed output or unchanged base digest mismatch")
        result = {
            "schema_id": "lifeworld.native-guest-harness-update",
            "engine_version": "lifeworld-"
            + (Path(__file__).resolve().parents[2] / "VERSION").read_text().strip(),
            "scope": "Offline update of verified base; not a full distro/SDK rebuild",
            "base_image_sha256": args.base_sha256,
            "base_sources_sha256": hashlib.sha256(base_source_bytes).hexdigest(),
            "source_lock_sha256": hashlib.sha256(source_bytes).hexdigest(),
            "claude_archive_sha256": new_lock["claude"]["archive"]["sha256"],
            "builder_sha256": hashlib.sha256(builder_bytes).hexdigest(),
            "installed_at": installed_at,
            "changed_files": modified,
            "harnesses": receipt,
            "image": str(destination),
            "sha256": digest,
            "e2fsck_passed": True,
            "base_unchanged": True,
            "requires_native_boot_probe": receipt["requires_native_boot_probe"],
        }
        (args.output / "image-update.json").write_text(
            json.dumps(result, indent=2) + "\n"
        )
        print(
            json.dumps(
                {key: result[key] for key in ("image", "sha256", "changed_files")}
            )
        )
        return result


def rebuild_openclaw_cron(original, base_source, base_receipt, source, cache):
    for key in ("id", "patched_sha256", "manifest_sha256"):
        if base_receipt[key] != base_source["correction"][key]:
            raise ValueError("base OpenClaw correction receipt differs from lock")
    if (
        hashlib.sha256(original).hexdigest()
        != base_source["correction"]["patched_sha256"]
    ):
        raise ValueError("base OpenClaw correction differs from installed bytes")
    manifest = load_cron_manifest(source)
    lock_path = (
        Path(__file__).with_name("node_harnesses") / "openclaw/package-lock.json"
    )
    raw = lock_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != source["lock_sha256"]:
        raise ValueError("OpenClaw npm lock differs from source identity")
    package = json.loads(raw)["packages"]["node_modules/openclaw"]
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / ("openclaw-" + source["version"] + ".tgz")
    if not archive.exists():
        with urllib.request.urlopen(package["resolved"], timeout=60) as response:
            archive.write_bytes(response.read())
    with archive.open("rb") as stream:
        integrity = (
            "sha512-"
            + base64.b64encode(hashlib.file_digest(stream, "sha512").digest()).decode()
        )
    if integrity != package["integrity"]:
        raise ValueError("OpenClaw vendor archive differs from npm integrity")
    with tarfile.open(archive) as contents:
        member = contents.getmember("package/" + manifest["path"])
        if not member.isfile():
            raise ValueError("OpenClaw vendor source is not a regular file")
        with contents.extractfile(member) as stream:
            return patch_cron_bytes(stream.read(), manifest)


def rebuild_opencode(binary, base_source, base_receipt, source):
    """Verify a frozen base's receipt before applying the current correction."""
    manifest = load_opencode_manifest(source)
    if any(base_source[key] != source[key] for key in ("archive", "version")):
        raise ValueError("OpenCode upstream changes require full image assembly")
    correction = base_source.get("correction")
    digest = hashlib.sha256(binary).hexdigest()
    if correction is None:
        if base_receipt is not None or digest != manifest["upstream_binary_sha256"]:
            raise ValueError("base image OpenCode differs from its locked upstream")
    else:
        expected = {
            "id": correction["id"],
            "upstream_version": base_source["version"],
            "upstream_binary_sha256": manifest["upstream_binary_sha256"],
            "patched_binary_sha256": correction["patched_binary_sha256"],
            "binary_size": len(binary),
        }
        if base_receipt != expected or digest != expected["patched_binary_sha256"]:
            raise ValueError("base image OpenCode differs from its correction receipt")
    return patch_opencode(binary, manifest)


def rebuild_claude(binary, base_source, base_receipt, source, cache):
    """Verify the installed base, then build only from the locked vendor input.

    A previous correction is evidence about the immutable base, never an input
    accepted by the current correction. Both image builders apply the complete
    current correction to the same upstream executable.
    """
    if any(base_source[key] != source[key] for key in ("archive", "version")):
        raise ValueError("Claude upstream changes require full image assembly")
    manifest = load_pinned_manifest(source)
    expected_base = {
        "id": base_source["correction"]["id"],
        "upstream_version": base_source["version"],
        "upstream_binary_sha256": manifest["upstream_binary_sha256"],
        "patched_binary_sha256": base_source["correction"]["patched_binary_sha256"],
        "binary_size": len(binary),
    }
    if (
        base_receipt != expected_base
        or hashlib.sha256(binary).hexdigest() != expected_base["patched_binary_sha256"]
    ):
        raise ValueError("base image Claude differs from its locked correction receipt")
    cache.mkdir(parents=True, exist_ok=True)
    archive = download(source["archive"], cache)
    with tarfile.open(archive) as package:
        members = [m for m in package.getmembers() if m.name == "package/claude"]
        if len(members) != 1 or not members[0].isfile():
            raise ValueError("Claude archive requires one regular package/claude")
        with package.extractfile(members[0]) as stream:
            upstream = stream.read()
    if hashlib.sha256(upstream).hexdigest() != manifest["upstream_binary_sha256"]:
        raise ValueError("Claude archive executable differs from the locked upstream")
    return apply_patch_bytes(upstream, manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-image", type=Path, required=True)
    parser.add_argument("--base-sha256", required=True)
    parser.add_argument("--base-sources", type=Path, required=True)
    parser.add_argument("--harbor-root", type=Path, required=True)
    parser.add_argument("--download-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args())
