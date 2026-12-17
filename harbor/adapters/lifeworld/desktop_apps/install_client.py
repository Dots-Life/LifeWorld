#!/usr/bin/python3
"""Trusted data installer. Stdin is JSON, never a command or build script."""

import base64
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import sys
import zipfile


ADAPTERS = {
    "gtk-webkit": ("web_desktop", ["python-3.10", "gtk-3.0", "webkit2-4.1"]),
    "python-tk": ("native", ["python-3.10", "tk-8.6"]),
}
CONFIG_ROOT = Path("/etc/app-connector/clients")


def decode_artifact(payload, selected):
    raw = base64.b64decode(payload, validate=True)
    if (
        len(raw) > 17 * 1024 * 1024
        or "sha256:" + hashlib.sha256(raw).hexdigest() != selected["artifact_digest"]
    ):
        raise ValueError("Client artifact digest mismatch or size exceeded")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or len(names) > 257:
            raise ValueError("Client ZIP has duplicate or excessive entries")
        for row in archive.infolist():
            name = PurePosixPath(row.filename)
            if (
                name.is_absolute()
                or name.as_posix() != row.filename
                or ".." in name.parts
                or "\\" in row.filename
                or (row.external_attr >> 16) != 0o100444
                or row.compress_type != zipfile.ZIP_STORED
            ):
                raise ValueError("Client ZIP contains an unsafe entry")
        manifest = json.loads(archive.read("client.json"))
        if set(manifest) != {
            "id",
            "kind",
            "adapter",
            "target",
            "entrypoint",
            "files",
            "dependencies",
            "capabilities",
        }:
            raise ValueError("Invalid client manifest")
        adapter = manifest["adapter"]
        if adapter not in ADAPTERS:
            raise ValueError("Unsupported client adapter")
        kind, dependencies = ADAPTERS[adapter]
        if (
            manifest["kind"] != kind
            or manifest["dependencies"] != dependencies
            or manifest["target"] != "linux-x86_64"
            or manifest["capabilities"] != []
        ):
            raise ValueError("Unsupported client runtime or capability")
        expected = {
            "variant": manifest["id"],
            "kind": kind,
            "adapter": adapter,
            "target": manifest["target"],
            "dependencies": dependencies,
            "artifact_digest": selected["artifact_digest"],
        }
        if selected != expected:
            raise ValueError("Selected client differs from artifact manifest")
        files = manifest["files"]
        if (
            type(files) is not list
            or manifest["entrypoint"] not in files
            or "icon.svg" not in files
            or set(names) != {"client.json", *("payload/" + name for name in files)}
        ):
            raise ValueError("Client ZIP differs from declared files")
        return manifest, {name: archive.read("payload/" + name) for name in files}


def directory(path):
    # Reject links all the way from the filesystem root before privileged IO.
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if current.is_symlink():
            raise ValueError("Client installation path contains a symlink")
        current.mkdir(exist_ok=True)


def install(body):
    if set(body) != {
        "app_id",
        "name",
        "user",
        "profile_id",
        "delivery",
        "bridge_port",
    } or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", body["app_id"]):
        raise ValueError("Invalid client installation request")
    if type(body["profile_id"]) is not str or not re.fullmatch(
        r"[0-9a-f]{32}", body["profile_id"]
    ):
        raise ValueError("Invalid client profile identity")
    user = pwd.getpwnam(body["user"])
    if user.pw_uid == 0 or user.pw_dir != "/home/" + body["user"]:
        raise ValueError("Client requires an ordinary desktop user")
    delivery = body["delivery"]
    selected = delivery["gui_client"]
    manifest, files = decode_artifact(delivery["artifact"], selected)
    port = body["bridge_port"]
    if manifest["adapter"] == "gtk-webkit":
        if type(port) is not int or not 19000 <= port < 20000:
            raise ValueError("WebKit requires a dedicated loopback port")
    elif port is not None:
        raise ValueError("Native clients must not request a loopback bridge")
    cache = Path("/opt/product-clients") / selected["artifact_digest"].removeprefix(
        "sha256:"
    )
    if cache.exists():
        for name, raw in files.items():
            target = cache / name
            if (
                target.is_symlink()
                or not target.is_file()
                or target.read_bytes() != raw
            ):
                raise ValueError("Cached client artifact is corrupt")
    else:
        directory(cache)
        for name, raw in files.items():
            target = cache / name
            directory(target.parent)
            target.write_bytes(raw)
            target.chmod(0o444)
        for path in sorted(cache.rglob("*"), reverse=True):
            if path.is_dir():
                path.chmod(0o555)
        cache.chmod(0o555)
    app_id = body["app_id"]
    home = Path(user.pw_dir)
    data = home / ".local/share/product-clients" / app_id / body["profile_id"]
    # Product runtime credentials stay in a root-owned directory. The desktop
    # application can read its own config through group permissions, while an
    # evaluated shell is denied by the guest kernel. Keeping the config outside
    # the user-owned home tree also prevents rename/hardlink aliases from
    # turning a guarded path into an unguarded one.
    directory(CONFIG_ROOT)
    CONFIG_ROOT.chmod(0o755)
    config_path = CONFIG_ROOT / (app_id + ".json")
    if config_path.is_symlink():
        raise ValueError("Client output path is a symlink")
    config = {
        "app_id": app_id,
        "name": body["name"],
        "adapter": manifest["adapter"],
        "payload": str(cache),
        "files": manifest["files"],
        "entrypoint": manifest["entrypoint"],
        "user_data": str(data),
        "session": delivery["session"],
        "bridge_port": port,
    }
    descriptor = os.open(
        config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640
    )
    try:
        os.fchmod(descriptor, 0o640)
        os.fchown(descriptor, 0, user.pw_gid)
        with os.fdopen(os.dup(descriptor), "w") as stream:
            json.dump(config, stream)
    finally:
        os.close(descriptor)

    # Only mutable user data remains in the persona-owned tree.
    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    directory(data)


if __name__ == "__main__":
    install(json.loads(sys.stdin.buffer.read(24 * 1024 * 1024)))
