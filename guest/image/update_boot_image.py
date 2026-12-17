"""Replace the protected boot/setup programs in an offline, verified guest image.

Only root-owned mode-0700 boot files are eligible: `/usr/sbin/init` (from
init.py) and the private runtime under /usr/local/lib/desktop-helpers/private.
The base image stays unchanged; every replaced file must still hold the bytes
recorded in the base `rootfs.json`, so an update cannot silently stack on an
unknown image. Packages, harnesses and other files require full assembly.
"""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from update_harness_image import read_file, replace_file

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "lifeworld/time_runtime"
PRIVATE = "/usr/local/lib/desktop-helpers/private/"
# rootfs.json source_sha256 key -> (guest path, current source)
BOOT_FILES = {
    "init": ("/usr/sbin/init", Path(__file__).with_name("init.py")),
    "guest_process": (PRIVATE + "guest_process.py", RUNTIME / "guest_process.py"),
    "guest_session": (PRIVATE + "guest_session.py", RUNTIME / "guest_session.py"),
    "guest_setup": (PRIVATE + "guest_setup.py", RUNTIME / "guest_setup.py"),
    "guest_software": (PRIVATE + "guest_software.py", RUNTIME / "guest_software.py"),
}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def update(args):
    base = args.base_image.resolve(strict=True)
    if digest(base) != args.base_sha256:
        raise ValueError("offline boot base image digest differs")
    manifest = json.loads(args.base_manifest.read_text())
    if manifest.get("sha256") != args.base_sha256:
        raise ValueError("base rootfs.json does not describe the base image")
    recorded = manifest["source_sha256"]
    installed_at = json.loads(Path(__file__).with_name("sources.json").read_text())[
        "installed_at"
    ]
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    image = output / "rootfs.pending.ext4"
    subprocess.run(
        ["cp", "--reflink=auto", "--sparse=always", str(base), str(image)], check=True
    )
    image.chmod(0o644)
    changed = {}
    with tempfile.TemporaryDirectory(prefix="lw-boot-update-") as temporary:
        stage = Path(temporary)
        for key, (path, source) in BOOT_FILES.items():
            current = read_file(image, path, stage / (key + ".base"), mode=0o700)
            if hashlib.sha256(current).hexdigest() != recorded[key]:
                raise ValueError("base image boot file differs from its manifest: " + path)
            wanted = source.read_bytes()
            compile(wanted, str(source), "exec")
            if wanted == current:
                continue
            replace_file(image, path, source, mode=0o700, installed_at=installed_at)
            if read_file(image, path, stage / (key + ".new"), mode=0o700) != wanted:
                raise ValueError("boot file was not replaced: " + path)
            changed[key] = {
                "path": path,
                "base_sha256": recorded[key],
                "sha256": hashlib.sha256(wanted).hexdigest(),
            }
    if not changed:
        raise ValueError("no boot file differs from the base image")
    check = subprocess.run(["e2fsck", "-f", "-y", str(image)], capture_output=True, text=True)
    (output / "e2fsck.log").write_text(check.stdout + check.stderr)
    if check.returncode not in (0, 1):
        raise ValueError("updated boot image filesystem verification failed")
    sha = digest(image)
    final = output / ("rootfs-" + sha[:16] + ".ext4")
    image.rename(final)
    final.chmod(0o444)
    manifest = {
        **manifest,
        "image": final.name,
        "sha256": sha,
        "source_sha256": {
            **recorded,
            **{key: item["sha256"] for key, item in changed.items()},
        },
    }
    (output / "rootfs.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )
    proof = {
        "schema_id": "lifeworld.native_boot_image_update",
        "base_sha256": args.base_sha256,
        "sha256": sha,
        "image": str(final),
        "changed": changed,
    }
    (output / "image-update.json").write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps(proof))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-image", required=True, type=Path)
    parser.add_argument("--base-sha256", required=True)
    parser.add_argument("--base-manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    update(parser.parse_args())
