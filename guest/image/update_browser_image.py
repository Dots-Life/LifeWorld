"""Rewrite the image-managed Chrome launchers in an offline image copy (v3.6 I-20).

Images assembled before dots-harbor 68fb25c7f kept a managed launcher without
``--user-data-dir``: Chrome used ~/.config/google-chrome instead of the
protected profile the controller seeds. This replaces exactly the two launcher
inodes with the current policy's script (same owner, mode and vendor target)
and changes nothing else in the image.
"""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shlex
import subprocess
import tempfile

from update_harness_image import debugfs, quote, read_file

LAUNCHERS = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
)
PROFILE = "/var/lib/chromium/profile"
# v3.6 I-18: the launchers exec this setuid entrypoint (browser_launch.c), which
# enters the desktop session and pins the profile itself.
SESSION_LAUNCHER = "/usr/local/libexec/browser-launch"


def load_policy(path):
    spec = importlib.util.spec_from_file_location("browser_policy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_launcher(text, vendor):
    """The fixed launcher contract, checked on the bytes written to the image."""
    exec_lines = [line for line in text.splitlines() if line.startswith("exec ")]
    if len(exec_lines) != 1:
        raise ValueError("launcher must have exactly one exec line")
    words = shlex.split(exec_lines[0][5:])
    if words[:2] != [SESSION_LAUNCHER, vendor] or words[2:] != ["$@"]:
        raise ValueError("launcher does not start through the session launcher")
    if "--user-data-dir*" not in text or "--remote-debugging*" not in text:
        raise ValueError("launcher does not reject profile or debugging overrides")


def update(args):
    base = args.base_image.resolve(strict=True)
    if hashlib.file_digest(base.open("rb"), "sha256").hexdigest() != args.base_sha256:
        raise ValueError("offline browser base image digest differs")
    policy_path = args.policy.resolve(strict=True)
    policy = load_policy(policy_path)
    output = args.output.resolve()
    output.mkdir(exist_ok=False, parents=True)
    image = output / "rootfs.pending.ext4"
    subprocess.run(
        ["cp", "--reflink=auto", "--sparse=always", str(base), str(image)], check=True
    )
    receipt = {"launchers": {}}
    with tempfile.TemporaryDirectory(prefix="lw-browser-launcher-") as temporary:
        stage = Path(temporary)
        source = policy_path.with_name("browser_launch.c")
        binary = stage / "browser-launch"
        subprocess.run(
            ["cc", "-O2", "-Wall", "-Wextra", "-Werror", str(source), "-o", str(binary)],
            check=True,
        )
        present = subprocess.run(
            ["debugfs", "-R", "stat " + quote(SESSION_LAUNCHER), str(image)],
            capture_output=True, text=True,
        )
        if "Inode:" in present.stdout:
            debugfs(image, "rm " + quote(SESSION_LAUNCHER), write=True)
        for command in [
            "write " + quote(binary) + " " + quote(SESSION_LAUNCHER),
            f"sif {quote(SESSION_LAUNCHER)} mode 0104755",
            f"sif {quote(SESSION_LAUNCHER)} uid 0",
            f"sif {quote(SESSION_LAUNCHER)} gid 0",
        ]:
            debugfs(image, command, write=True, installed_at=1788220800)
        written = read_file(image, SESSION_LAUNCHER, stage / "verified-launch", mode=0o4755)
        if written != binary.read_bytes():
            raise ValueError("session launcher bytes differ after writing")
        receipt["session_launcher"] = {
            "path": SESSION_LAUNCHER,
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "sha256": hashlib.sha256(written).hexdigest(),
        }
        present_launchers = [
            path
            for path in LAUNCHERS
            if "Inode:"
            in subprocess.run(
                ["debugfs", "-R", "stat " + quote(path), str(image)],
                capture_output=True,
                text=True,
            ).stdout
        ]
        if not present_launchers:
            raise ValueError("no supported desktop browser launcher found in base image")
        for index, path in enumerate(present_launchers):
            original = read_file(image, path, stage / f"old-{index}", mode=0o755)
            old = stage / f"launcher-{index}"
            old.write_bytes(original)
            if not policy._managed(old):
                raise ValueError("base launcher is not image-managed: " + path)
            vendor = str(policy._managed_target(old))
            script = policy._script(Path(vendor))
            verify_launcher(script, vendor)
            new = stage / f"new-{index}"
            new.write_text(script, encoding="utf-8")
            if script.encode() != original:
                for command in [
                    "rm " + quote(path),
                    "write " + quote(new) + " " + quote(path),
                    f"sif {quote(path)} mode 0100755",
                    f"sif {quote(path)} uid 0",
                    f"sif {quote(path)} gid 0",
                ]:
                    debugfs(image, command, write=True, installed_at=1788220800)
            written = read_file(image, path, stage / f"verified-{index}", mode=0o755)
            if written != script.encode():
                raise ValueError("launcher bytes differ after writing: " + path)
            receipt["launchers"][path] = {
                "vendor": vendor,
                "old_sha256": hashlib.sha256(original).hexdigest(),
                "sha256": hashlib.sha256(written).hexdigest(),
                "changed": written != original,
            }
    check = subprocess.run(
        ["e2fsck", "-f", "-y", str(image)], capture_output=True, text=True
    )
    (output / "e2fsck.log").write_text(check.stdout + check.stderr)
    if check.returncode not in (0, 1):
        raise ValueError("browser launcher image filesystem verification failed")
    digest = hashlib.file_digest(image.open("rb"), "sha256").hexdigest()
    final = output / ("rootfs-" + digest[:16] + ".ext4")
    image.rename(final)
    proof = {
        "schema_id": "lifeworld.native_browser_image_update",
        "base_sha256": args.base_sha256,
        "sha256": digest,
        "image": str(final),
        "profile": PROFILE,
        "policy_sha256": hashlib.sha256(policy_path.read_bytes()).hexdigest(),
        **receipt,
    }
    (output / "image-update.json").write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps(proof))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-image", required=True, type=Path)
    parser.add_argument("--base-sha256", required=True)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    update(parser.parse_args())
