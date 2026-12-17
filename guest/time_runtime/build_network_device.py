"""Build the isolated native device against exact upstream runtime sources."""

import argparse
import ctypes
import hashlib
import json
from pathlib import Path
import subprocess
import shutil
import tempfile


def build(source: Path, output: Path, *, program: str):
    directory = Path(__file__).resolve().parent
    manifest = json.loads((directory / "network-source.json").read_text())
    revision = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
    ).strip()
    dirty = subprocess.check_output(
        ["git", "-C", str(source), "status", "--porcelain", "--untracked-files=no"],
        text=True,
    ).strip()
    if revision != manifest["commit"] or dirty:
        raise ValueError("device source must be the clean, pinned USFSTL revision")
    slirp = ctypes.CDLL("libslirp.so.0")
    slirp.slirp_version_string.restype = ctypes.c_char_p
    version = slirp.slirp_version_string().decode()
    if version != manifest["slirp_version"]:
        raise ValueError("native network dependency differs from its pinned version")
    output.parent.mkdir(parents=True, exist_ok=True)
    native = directory.parents[1] / "engine/lifeworld/time_runtime/native"
    implementation = native / (
        "network_device.c" if program == "network" else "process_device.c"
    )
    inputs = [
        implementation,
        native / "device_io.c",
        native / "device_io.h",
        *(directory / patch for patch in manifest["patches"]),
    ]
    with tempfile.TemporaryDirectory(prefix="lw-native-device-source-") as temporary:
        compiled = Path(temporary) / "usfstl"
        shutil.copytree(
            source, compiled, ignore=shutil.ignore_patterns(".git", "build")
        )
        for patch in manifest["patches"]:
            subprocess.run(
                ["patch", "-p1", "--batch", "--forward", "-i", str(directory / patch)],
                cwd=compiled,
                check=True,
            )
        subprocess.run(
            [
                "cc",
                "-D_GNU_SOURCE",
                "-Wno-format-zero-length",
                "-O2",
                "-I" + str(compiled / "include"),
                "-I" + str(native),
                str(implementation),
                str(native / "device_io.c"),
                *(str(compiled / "src" / name) for name in manifest["sources"]),
                "-lslirp",
                "-o",
                str(output),
            ],
            check=True,
        )
    output.with_suffix(".build.json").write_text(
        json.dumps(
            {
                **manifest,
                "program": program,
                "inputs": {
                    str(path.relative_to(directory.parents[1])): hashlib.sha256(
                        path.read_bytes()
                    ).hexdigest()
                    for path in inputs
                },
                "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            },
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--program", choices=("network", "process"), required=True)
    args = parser.parse_args()
    build(args.source.resolve(), args.output.resolve(), program=args.program)
