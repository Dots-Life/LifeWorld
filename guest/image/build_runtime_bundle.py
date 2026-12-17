"""Seal a trusted-host runtime with a verified guest and portable Python.

This artifact stays on the carrier host. Only the rootfs becomes guest storage.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import h11


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def runtime_sources(root):
    required = {
        "__init__.py",
        "host_daemon.py",
        "daemon.py",
        "guest.py",
        "workspace.py",
        "snapshot.py",
        "file_discovery.py",
    }
    if not root.is_dir():
        raise ValueError("native runtime source directory does not exist")
    sources = {path.name: path.read_bytes() for path in sorted(root.glob("*.py"))}
    if missing := required - sources.keys():
        raise ValueError("native runtime is incomplete: " + ", ".join(sorted(missing)))
    for name, data in sources.items():
        compile(data, str(root / name), "exec")
    return sources


def validate_runtime(stage):
    """Import the real entrypoint with only the sealed interpreter and modules."""
    code = """
import json,sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import h11
import lifeworld.time_runtime.host_daemon
if h11.__version__ != '0.16.0':
    raise RuntimeError('native HTTP gateway requires h11 0.16.0')
if not Path(h11.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve()):
    raise RuntimeError('native dependency escaped the sealed runtime')
print(json.dumps({'status':'ready','python':sys.version.split()[0],
                  'h11':h11.__version__,'entrypoint':'lifeworld.time_runtime.host_daemon'}))
"""
    result = subprocess.run(
        [
            str(stage / "python/bin/python3"),
            "-I",
            "-S",
            "-B",
            "-c",
            code,
            str((stage / "runtime").resolve()),
        ],
        cwd=stage,
        env={
            "PATH": os.defpath,
            "LD_LIBRARY_PATH": str(stage / "lib") + ":" + str(stage / "python/lib"),
        },
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise ValueError("sealed native runtime cannot start:\n" + result.stderr)
    return json.loads(result.stdout)


def build(args):
    # Reject an incorrect --runtime path before copying GB-sized artifacts.
    # A glob over a missing directory otherwise seals a valid-looking empty bundle.
    runtime_inputs = runtime_sources(args.runtime)
    inputs = json.loads(args.artifacts.read_text())
    if set(inputs) != {"kernel", "rootfs", "process_device", "network_device"}:
        raise ValueError("runtime requires the current four pinned artifacts")
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="native-bundle-") as temporary:
        stage = Path(temporary)
        manifest = {}
        for name, item in inputs.items():
            source = Path(item["path"])
            if set(item) != {"path", "sha256"} or digest(source) != item["sha256"]:
                raise ValueError("runtime artifact identity mismatch: " + name)
            target = stage / name
            # Sparse files stay sparse, including across different filesystems.
            subprocess.run(
                ["cp", "--reflink=auto", "--sparse=always", str(source), str(target)],
                check=True,
            )
            manifest[name] = {"path": name, "sha256": item["sha256"]}
        libraries = json.loads(args.libraries.read_text())
        (stage / "lib").mkdir()
        for name, item in libraries.items():
            if Path(name).name != name or ".so" not in name:
                raise ValueError("invalid runtime library name")
            source = Path(item["path"])
            if digest(source) != item["sha256"]:
                raise ValueError("runtime library identity mismatch: " + name)
            shutil.copyfile(source, stage / "lib" / name)
        (stage / "libraries.json").write_text(json.dumps(libraries, indent=2) + "\n")
        (stage / "artifacts.json").write_text(json.dumps(manifest, indent=2) + "\n")
        runtime = stage / "runtime/lifeworld/time_runtime"
        runtime.mkdir(parents=True)
        (runtime.parent / "__init__.py").write_text(
            '"""Native trusted-host runtime."""\n'
        )
        sources = {}
        for name, data in runtime_inputs.items():
            (runtime / name).write_bytes(data)
            sources[name] = hashlib.sha256(data).hexdigest()
        (stage / "sources.json").write_text(json.dumps(sources, indent=2) + "\n")
        if h11.__version__ != "0.16.0":
            raise ValueError("native HTTP gateway requires h11 0.16.0")
        dependency = Path(h11.__file__).parent
        shutil.copytree(
            dependency,
            stage / "runtime/h11",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
        )
        (stage / "dependencies.json").write_text(
            json.dumps(
                {
                    "h11": {
                        "version": h11.__version__,
                        "sources": {
                            str(path.relative_to(stage / "runtime/h11")): digest(path)
                            for path in sorted((stage / "runtime/h11").rglob("*"))
                            if path.is_file()
                        },
                    },
                },
                indent=2,
            )
            + "\n"
        )
        shutil.copytree(
            args.python,
            stage / "python",
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "site-packages"),
        )
        validation = validate_runtime(stage)
        (stage / "runtime-validation.json").write_text(
            json.dumps(validation, indent=2) + "\n"
        )
        archive = stage / "runtime.tar.zst"
        subprocess.run(
            [
                "tar",
                "--sparse",
                "--zstd",
                "-cf",
                str(archive),
                "-C",
                str(stage),
                "artifacts.json",
                "libraries.json",
                "lib",
                "sources.json",
                "dependencies.json",
                "runtime-validation.json",
                "runtime",
                "python",
                *manifest,
            ],
            check=True,
        )
        sha = digest(archive)
        destination = args.output / (sha + ".tar.zst")
        pending = args.output / (sha + ".partial")
        shutil.copyfile(archive, pending)
        pending.replace(destination)
        receipt = {
            "file": str(destination),
            "sha256": sha,
            "bytes": destination.stat().st_size,
            "artifacts": manifest,
            "sources": sources,
            "dependencies": json.loads((stage / "dependencies.json").read_text()),
            "runtime_validation": validation,
        }
        (args.output / "bundle.json").write_text(json.dumps(receipt, indent=2) + "\n")
        print(json.dumps({key: receipt[key] for key in ("file", "sha256", "bytes")}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--libraries", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args())
