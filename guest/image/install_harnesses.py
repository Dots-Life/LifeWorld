"""Prebake the locked native harnesses into an unbound Ubuntu guest root.

Downloads are build inputs. Runtime adapters only verify these versions and
source hashes; this installer never launches a conversation, assembles a Task,
seals an image, or copies the host's Python environment or credentials.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
from urllib.request import ProxyHandler, build_opener
import zipfile

from claude_background_patch import apply_patch_bytes, load_pinned_manifest
from opencode_process_patch import (
    apply_patch_bytes as patch_opencode,
    load_pinned_manifest as load_opencode_manifest,
)
from node_harnesses import install_node_harnesses
from guest_paths import (
    AGENTS_RECEIPT,
    AGENTS_ROOT,
    BUILD_ROOT,
    CLIENT_ROOT,
    PROBE_ROOT,
    relative,
)
from guest_paths import PYTHON_ROOT as GUEST_PYTHON_ROOT


ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
}
PYTHON_ROOT = GUEST_PYTHON_ROOT + "/cpython-3.13.7-linux-x86_64-gnu"
VENV = "/opt/openhands-sdk-venv"
HOST_ONLY_CLIENTS = frozenset({"persistent_session.py"})
SESSION_HOOK_CLIENTS = frozenset({"pdf_read_guard.py"})
OBSOLETE_GUEST_CLIENTS = HOST_ONLY_CLIENTS | SESSION_HOOK_CLIENTS


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def download(source, cache):
    target = cache / source["url"].rsplit("/", 1)[-1]
    if target.exists():
        if sha256(target) != source["sha256"]:
            raise ValueError("cached harness source hash mismatch: " + target.name)
        return target
    part = target.with_name(target.name + ".part")
    # No ambient HTTP proxy/auth environment is inherited from the operator.
    opener = build_opener(ProxyHandler({}))
    try:
        with (
            opener.open(source["url"], timeout=120) as response,
            part.open("wb") as out,
        ):
            while block := response.read(1024 * 1024):
                out.write(block)
        if sha256(part) != source["sha256"]:
            raise ValueError("downloaded harness source hash mismatch: " + target.name)
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
    return target


def install_archive(archive, destination, prefix):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ValueError("harness installation target must not be a symlink")
    with tempfile.TemporaryDirectory(
        dir=destination.parent, prefix=".harness-"
    ) as work:
        stage = Path(work)
        with tarfile.open(archive) as source:
            source.extractall(stage, filter="data")
        if {p.name for p in stage.iterdir()} != {prefix}:
            raise ValueError("harness archive has unexpected top-level content")
        if destination.exists():
            shutil.rmtree(destination)
        (stage / prefix).rename(destination)
    root_owned(destination)


def root_owned(path):
    for base, directories, files in os.walk(path, followlinks=False):
        for entry in [Path(base), *[Path(base) / name for name in directories + files]]:
            os.chown(entry, 0, 0, follow_symlinks=False)
            if not entry.is_symlink():
                entry.chmod(
                    0o755 if entry.is_dir() or entry.stat().st_mode & 0o111 else 0o644
                )


def symlink(root, target, destination):
    path = root / destination.lstrip("/")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        path.unlink()
    path.symlink_to(target)
    os.chown(path, 0, 0, follow_symlinks=False)


def copy_readonly(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ValueError("native source target must not be a symlink")
    shutil.copyfile(source, destination)
    os.chown(destination, 0, 0)
    destination.chmod(0o444)


def guest(root, *argv):
    print("guest:", " ".join(argv[:3]), flush=True)
    # chroot sees guest paths, so venv shebangs and interpreter links cannot
    # capture the operator's /tmp build location. There are no host bind mounts.
    return subprocess.check_output(
        [
            "chroot",
            str(root),
            "/usr/bin/env",
            "-i",
            *[f"{key}={value}" for key, value in ENV.items()],
            *argv,
        ],
        env=ENV,
        text=True,
        cwd=root,
        timeout=1800,
    ).strip()


def validate_root(root):
    if os.getuid() != 0:
        raise PermissionError("harness prebake requires an isolated root build process")
    if (
        root == Path("/")
        or 'VERSION_ID="22.04"' not in (root / "etc/os-release").read_text()
    ):
        raise ValueError("an explicitly prepared Ubuntu 22.04 guest root is required")
    if (
        guest(
            root,
            "/usr/bin/python3",
            "-c",
            "import sys;print('.'.join(map(str,sys.version_info[:2])))",
        )
        != "3.10"
    ):
        raise ValueError("the desktop's system Python 3.10 ABI must remain intact")


def validate_client_destination(root, clients):
    """A reused prepared root must not retain undeclared implementation files."""
    if HOST_ONLY_CLIENTS.intersection(clients):
        raise ValueError("host controller sources cannot be installed as guest clients")
    if SESSION_HOOK_CLIENTS.intersection(clients):
        raise ValueError("user hooks must be delivered through native settings")
    target = root / CLIENT_ROOT.lstrip("/")
    if target.is_symlink():
        raise ValueError("native client directory must not be a symlink")
    if not target.exists():
        return
    declared = set(clients) | {"openhands-requirements.txt"}
    unexpected = sorted(
        path.name for path in target.iterdir() if path.name not in declared
    )
    if unexpected:
        raise ValueError(
            "prepared root contains undeclared native clients; use a clean root: "
            + ", ".join(unexpected)
        )


def install(args):
    root = args.prepared_root.resolve(strict=True)
    validate_root(root)
    harbor = args.harbor_root.resolve(strict=True)
    sources = json.loads(Path(__file__).with_name("sources.json").read_text())[
        "harnesses"
    ]
    validate_client_destination(root, sources["clients"])
    sdk = sources["openhands"]
    if sdk["python"]["version"] != "3.13.7" or sdk["version"] != "1.49.2":
        raise ValueError("OpenHands source lock does not match the current guest ABI")
    clients = harbor / "packages/harbor-cua/src/harbor_cua"
    requirements = clients / "openhands-requirements.txt"
    if sha256(requirements) != sdk["requirements_sha256"]:
        raise ValueError("OpenHands hash lock differs from the pinned source input")
    for name, expected in sources["clients"].items():
        if sha256(clients / name) != expected:
            raise ValueError(
                "native client source differs from the pinned input: " + name
            )
    cache = args.download_cache.resolve()
    if cache == root or root in cache.parents:
        raise ValueError("the download cache belongs outside the guest root")
    cache.mkdir(parents=True, exist_ok=True)
    correction_manifest = load_pinned_manifest(sources["claude"])
    opencode_manifest = load_opencode_manifest(sources["opencode"])
    native_patches = {}
    for name in ("claude", "opencode"):
        source = download(sources[name]["archive"], cache)
        target = root / relative(AGENTS_ROOT) / name
        install_archive(source, target, "package")
        binary = "claude" if name == "claude" else "bin/opencode"
        if name == "claude":
            corrected, native_patches[name] = apply_patch_bytes(
                (target / binary).read_bytes(), correction_manifest
            )
            (target / binary).write_bytes(corrected)
        else:
            corrected, native_patches[name] = patch_opencode(
                (target / binary).read_bytes(), opencode_manifest
            )
            (target / binary).write_bytes(corrected)
        symlink(
            root,
            AGENTS_ROOT + "/" + name + "/" + binary,
            "/usr/local/bin/" + name,
        )
    node_modules = root / "usr/local/lib/node_modules/@openai"
    for key, package in (("wrapper", "codex"), ("archive", "codex-linux-x64")):
        install_archive(
            download(sources["codex"][key], cache), node_modules / package, "package"
        )
    symlink(
        root,
        "/usr/local/lib/node_modules/@openai/codex/bin/codex.js",
        "/usr/local/bin/codex",
    )

    install_archive(
        download(sdk["python"], cache), root / PYTHON_ROOT.lstrip("/"), "python"
    )
    scratch = root / BUILD_ROOT.lstrip("/")
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        wheel = download(sdk["uv"], cache)
        with zipfile.ZipFile(wheel) as archive:
            member = next(
                name for name in archive.namelist() if name.endswith(".data/scripts/uv")
            )
            (scratch / "uv").write_bytes(archive.read(member))
        (scratch / "uv").chmod(0o755)
        copy_readonly(requirements, scratch / "requirements.txt")
        # An external wheel/source cache survives loss of the unpacked root.
        # uv still checks every selected archive against the requirements lock.
        sdk_cache = cache / "sdk-wheels"
        archive_options = []
        if sdk_cache.is_dir():
            shutil.copytree(sdk_cache, scratch / "sdk-wheels")
            archive_options = ["--find-links", BUILD_ROOT + "/sdk-wheels"]
        if not (root / VENV.lstrip("/")).exists():
            guest(
                root,
                BUILD_ROOT + "/uv",
                "venv",
                "--no-python-downloads",
                "--python",
                PYTHON_ROOT + "/bin/python3.13",
                VENV,
            )
        guest(
            root,
            BUILD_ROOT + "/uv",
            "pip",
            "sync",
            "--python",
            VENV + "/bin/python",
            "--require-hashes",
            "--no-python-downloads",
            "--no-cache",
            "--index-url",
            "https://pypi.org/simple",
            *archive_options,
            BUILD_ROOT + "/requirements.txt",
        )
        print(
            guest(
                root,
                BUILD_ROOT + "/uv",
                "pip",
                "check",
                "--python",
                VENV + "/bin/python",
            ),
            flush=True,
        )
    finally:
        shutil.rmtree(scratch)
    root_owned(root / VENV.lstrip("/"))
    for name in sources["clients"]:
        copy_readonly(clients / name, root / CLIENT_ROOT.lstrip("/") / name)
    copy_readonly(
        requirements, root / CLIENT_ROOT.lstrip("/") / "openhands-requirements.txt"
    )

    guest(root, VENV + "/bin/python", CLIENT_ROOT + "/openhands_terminal_patch.py")
    guest(
        root,
        VENV + "/bin/python",
        CLIENT_ROOT + "/openhands_terminal_patch.py",
        "--check",
    )
    guest(root, VENV + "/bin/python", CLIENT_ROOT + "/openhands_model_patch.py")
    guest(
        root, VENV + "/bin/python", CLIENT_ROOT + "/openhands_model_patch.py", "--check"
    )

    probe = sdk["serialization_probe"]
    probe_source = harbor / probe["path"]
    if sha256(probe_source) != probe["sha256"]:
        raise ValueError("OpenHands serialization probe differs from the pinned input")
    probe_dir = root / relative(PROBE_ROOT)
    probe_dir.mkdir(exist_ok=False)
    try:
        copy_readonly(probe_source, probe_dir / "serialization.py")
        print(guest(root, VENV + "/bin/python", PROBE_ROOT + "/serialization.py"))
    finally:
        shutil.rmtree(probe_dir)

    # Bun's standalone executables require /proc/self/exe. A prebake chroot
    # intentionally has no host procfs; real CLI execution is a native-boot
    # probe owned by the image builder, never emulated here.
    package_paths = {
        "claude": root / relative(AGENTS_ROOT) / "claude/package.json",
        "codex": node_modules / "codex/package.json",
        "opencode": root / relative(AGENTS_ROOT) / "opencode/package.json",
    }
    versions, node_patches = install_node_harnesses(
        root,
        sources,
        guest=guest,
        sha256=sha256,
        copy_readonly=copy_readonly,
        root_owned=root_owned,
        symlink=symlink,
    )
    native_patches.update(node_patches)
    for name, package in package_paths.items():
        version = json.loads(package.read_text())["version"]
        if version != sources[name]["version"]:
            raise ValueError("installed CLI package differs from source lock: " + name)
        versions[name] = version
    native_codex = json.loads(
        (node_modules / "codex-linux-x64/package.json").read_text()
    )
    if native_codex["version"] != sources["codex"]["version"] + "-linux-x64":
        raise ValueError("Codex native executable package differs from its wrapper")
    probe = (
        "import importlib.metadata as m,json,sys;from openhands.sdk import Agent,LLM;"
        "from openhands.tools.terminal import TerminalTool;"
        "from openhands.tools.file_editor import FileEditorTool;"
        "from openhands.tools.task_tracker import TaskTrackerTool;"
        "assert sys.version_info[:3]==(3,13,7);"
        "assert m.version('openhands-sdk')=='1.49.2';"
        "assert m.version('openhands-tools')=='1.49.2';"
        "assert sys.prefix=='/opt/openhands-sdk-venv';"
        "assert sys.base_prefix=='" + PYTHON_ROOT + "';"
        "print(json.dumps({'python':sys.version.split()[0],'sdk':m.version('openhands-sdk'),'tools':m.version('openhands-tools'),'prefix':sys.prefix,'base_prefix':sys.base_prefix}))"
    )
    versions["openhands"] = json.loads(guest(root, VENV + "/bin/python", "-c", probe))
    validate_root(root)
    receipt = {
        "harnesses": versions,
        "native_patches": native_patches,
        "cli_verification": "pinned_archive_and_package_metadata",
        "requires_native_boot_probe": [
            "claude --version",
            "codex --version",
            "opencode --version",
            "openclaw --version",
        ],
        "source_lock_sha256": hashlib.sha256(
            json.dumps(sources, sort_keys=True).encode()
        ).hexdigest(),
        "clients": sources["clients"],
        "requirements_sha256": sdk["requirements_sha256"],
    }
    destination = root / relative(AGENTS_RECEIPT)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    destination.chmod(0o444)
    print(json.dumps(receipt, indent=2, sort_keys=True), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepared-root", type=Path, required=True)
    parser.add_argument("--harbor-root", type=Path, required=True)
    parser.add_argument("--download-cache", type=Path, required=True)
    install(parser.parse_args())
