"""Install the bounded Xvfb event-copy backport into an offline image copy."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from update_harness_image import debugfs, metadata, quote, read_file
from xvfb_event_copy_patch import apply_patch_bytes, load_pinned_manifest


def update(args):
    base = args.base_image.resolve(strict=True)
    if hashlib.file_digest(base.open("rb"), "sha256").hexdigest() != args.base_sha256:
        raise ValueError("offline Xvfb base image digest differs")
    output = args.output.resolve()
    output.mkdir(exist_ok=False, parents=True)
    source_path = Path(__file__).with_name("sources.json")
    source = json.loads(source_path.read_text())["desktop_corrections"]["xvfb"]
    manifest = load_pinned_manifest(source)
    image = output / "rootfs.pending.ext4"
    subprocess.run(
        ["cp", "--reflink=auto", "--sparse=always", str(base), str(image)], check=True
    )
    with tempfile.TemporaryDirectory(prefix="lw-xvfb-backport-") as temporary:
        stage = Path(temporary)
        original = read_file(image, "/usr/bin/Xvfb", stage / "Xvfb", mode=0o755)
        corrected, receipt = apply_patch_bytes(original, manifest)
        (stage / "Xvfb.corrected").write_bytes(corrected)
        (stage / "receipt.json").write_text(json.dumps(receipt, sort_keys=True) + "\n")
        directory = "/usr/local/share/desktop-helpers"
        # This image generation adds the directory; a future image with an
        # existing correction must be assembled from its declared source lock.
        try:
            metadata(image, directory)
        except ValueError as error:
            if "File not found" not in str(error):
                raise
        else:
            raise ValueError("base already contains a desktop correction directory")
        commands = [
            "rm /usr/bin/Xvfb",
            "write " + quote(stage / "Xvfb.corrected") + " /usr/bin/Xvfb",
            "mkdir " + directory,
        ]
        for path, mode in [("/usr/bin/Xvfb", 0o100755), (directory, 0o40755)]:
            commands.extend(
                [f"sif {path} mode 0{mode:o}", f"sif {path} uid 0", f"sif {path} gid 0"]
            )
        target = directory + "/xvfb-correction.json"
        commands.extend(
            [
                "write " + quote(stage / "receipt.json") + " " + target,
                f"sif {target} mode 0100444",
                f"sif {target} uid 0",
                f"sif {target} gid 0",
            ]
        )
        for command in commands:
            debugfs(image, command, write=True, installed_at=1788220800)
        assert (
            read_file(image, "/usr/bin/Xvfb", stage / "verified-Xvfb", mode=0o755)
            == corrected
        )
        assert (
            read_file(image, target, stage / "verified-receipt", mode=0o444)
            == (stage / "receipt.json").read_bytes()
        )
    check = subprocess.run(
        ["e2fsck", "-f", "-y", str(image)], capture_output=True, text=True
    )
    (output / "e2fsck.log").write_text(check.stdout + check.stderr)
    if check.returncode not in (0, 1):
        raise ValueError("corrected Xvfb image filesystem verification failed")
    digest = hashlib.file_digest(image.open("rb"), "sha256").hexdigest()
    final = output / ("rootfs-" + digest[:16] + ".ext4")
    image.rename(final)
    proof = {
        "schema_id": "lifeworld.native_xvfb_image_update",
        "base_sha256": args.base_sha256,
        "sha256": digest,
        "image": str(final),
        "correction": receipt,
        "source_lock_sha256": hashlib.sha256(source_path.read_bytes()).hexdigest(),
    }
    (output / "image-update.json").write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps(proof))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-image", required=True, type=Path)
    parser.add_argument("--base-sha256", required=True)
    parser.add_argument("--output", required=True, type=Path)
    update(parser.parse_args())
