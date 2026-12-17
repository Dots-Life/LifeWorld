"""Prepare a clean desktop tree from the one pinned native guest source lock."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from urllib.request import ProxyHandler, Request, build_opener


ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
}


def run(argv, *, environment=None):
    subprocess.run(argv, env=environment or ENV, check=True)


def download(url, expected, destination, *, size=None):
    if destination.exists():
        with destination.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected:
            raise ValueError("cached guest source digest mismatch: " + str(destination))
        return
    digest = hashlib.sha256()
    partial = destination.with_name(destination.name + ".part")
    opener = build_opener(ProxyHandler({}))
    try:
        if size is not None and size >= 8 * 1024**2:
            download_ranges(url, size, partial)
            with partial.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256")
        else:
            with (
                opener.open(url, timeout=120) as response,
                partial.open("wb") as stream,
            ):
                while block := response.read(1024 * 1024):
                    digest.update(block)
                    stream.write(block)
        if digest.hexdigest() != expected:
            raise ValueError("native guest source digest mismatch: " + url)
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)


def download_ranges(url, size, partial):
    """Bounded ranges of one signed APT artifact, verified as a whole afterward."""
    # Package workers and range workers are each bounded to eight. A finished
    # range is never a published archive: only the final digest permits rename.
    width = (size + 7) // 8
    ranges = [(start, min(start + width, size) - 1) for start in range(0, size, width)]
    parts = [partial.with_name(partial.name + f".{start}") for start, _ in ranges]

    def fetch(item):
        (start, end), target = item
        request = Request(url, headers={"Range": f"bytes={start}-{end}"})
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=120) as response, target.open("wb") as stream:
            if (
                response.status != 206
                or response.headers.get("Content-Range")
                != f"bytes {start}-{end}/{size}"
            ):
                raise ValueError("package server did not honor the exact byte range")
            shutil.copyfileobj(response, stream)
        if target.stat().st_size != end - start + 1:
            raise ValueError("package server returned an incomplete byte range")

    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(fetch, zip(ranges, parts)))
        with partial.open("wb") as stream:
            for part in parts:
                with part.open("rb") as source:
                    shutil.copyfileobj(source, stream)
    finally:
        for part in parts:
            part.unlink(missing_ok=True)


def install_desktop(root, lock, downloads):
    packages = [
        name + "=" + version for name, version in sorted(lock["packages"].items())
    ]
    command = [
        "chroot",
        str(root),
        "apt-get",
        "install",
        "-y",
        "--no-install-recommends",
        *packages,
    ]
    # APT resolves against verified signed indexes. Persist every exact archive
    # before installation so a lost build tree does not lose its build inputs.
    plan = subprocess.check_output(
        [
            *command[:3],
            "-qq",
            "--print-uris",
            "-o",
            "Acquire::ForceHash=sha256",
            *command[3:],
        ],
        env=ENV,
        text=True,
    )
    sources = []
    for line in plan.splitlines():
        if not line.startswith("'"):
            continue
        url, name, size, digest = shlex.split(line)
        algorithm, checksum = digest.split(":", 1)
        if (
            algorithm != "SHA256"
            or len(checksum) != 64
            or any(c not in "0123456789abcdef" for c in checksum)
            or Path(name).name != name
            or not name.endswith(".deb")
            or int(size) < 1
        ):
            raise ValueError("APT omitted an exact guest package artifact")
        sources.append(
            {"url": url, "name": name, "size": int(size), "sha256": checksum}
        )
    cache = downloads / "packages"
    cache.mkdir(parents=True, exist_ok=True)
    (downloads / "package-artifacts.json").write_text(
        json.dumps(sources, indent=2) + "\n"
    )

    def fetch(source):
        target = cache / source["name"]
        download(source["url"], source["sha256"], target, size=source["size"])
        if target.stat().st_size != source["size"]:
            raise ValueError("guest package size differs from signed index")
        shutil.copyfile(target, root / "var/cache/apt/archives" / source["name"])
        print("verified package: " + source["name"], flush=True)

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(fetch, sources))
    run([*command[:3], "--no-download", *command[3:]])
    archive = downloads / lock["node"]["url"].rsplit("/", 1)[1]
    download(lock["node"]["url"], lock["node"]["sha256"], archive)
    run(
        [
            "tar",
            "-xJf",
            str(archive),
            "--strip-components=1",
            "-C",
            str(root / "usr/local"),
        ]
    )
    browser_pkg = lock["browser"]["package"]
    browser_deb = next((root / "var/cache/apt/archives").glob(f"{browser_pkg}_*.deb"))
    expected_browser_sha = lock["browser"].get("sha256")
    if expected_browser_sha and hashlib.sha256(browser_deb.read_bytes()).hexdigest() != expected_browser_sha:
        raise ValueError(f"Browser package {browser_pkg} differs from the pinned artifact")


def prepare(args):
    if os.getuid() != 0:
        raise PermissionError(
            "image preparation requires its isolated root build process"
        )
    lock = json.loads(Path(__file__).with_name("sources.json").read_text())
    browser_pkg = lock["browser"]["package"]
    if browser_pkg == "google-chrome-stable" and not args.allow_proprietary_browser:
        raise PermissionError(
            "Refusing to bundle proprietary google-chrome-stable without "
            "--allow-proprietary-browser. Publicly redistributable guest runtime "
            "bundles must use open-source Chromium (BSD-3-Clause); local-only "
            "Google Chrome builds require explicit opt-in and must not be redistributed."
        )
    keyring = args.keyring.resolve(strict=True)
    if (
        hashlib.sha256(keyring.read_bytes()).hexdigest()
        != lock["ubuntu_keyring_sha256"]
    ):
        raise ValueError("Ubuntu archive keyring differs from the pinned build input")
    root = args.output.resolve()
    if root.exists():
        raise FileExistsError("prepare requires a new root tree: " + str(root))
    root.parent.mkdir(parents=True, exist_ok=True)
    downloads = (
        args.download_cache.resolve()
        if args.download_cache
        else root.parent / "downloads"
    )
    if downloads == root or root in downloads.parents:
        raise ValueError("the download cache must be outside the guest root")
    downloads.mkdir(parents=True, exist_ok=True)
    environment = dict(ENV)
    if args.debootstrap_data is not None:
        environment["DEBOOTSTRAP_DIR"] = str(args.debootstrap_data.resolve(strict=True))
    run(
        [
            str(args.debootstrap),
            "--arch=amd64",
            "--variant=minbase",
            "--include=ca-certificates",
            "--keyring=" + str(keyring),
            "jammy",
            str(root),
            lock["mirror"],
        ],
        environment=environment,
    )
    policy = root / "usr/sbin/policy-rc.d"
    policy.write_text("#!/bin/sh\nexit 101\n")
    policy.chmod(0o755)
    (root / "etc/apt/sources.list").write_text(
        "".join(
            f"deb {lock['mirror']} {suite} main universe multiverse restricted\n"
            for suite in lock["suites"]
        )
    )
    (root / "etc/apt/apt.conf.d/99-build-downloads").write_text(
        'Acquire::Languages "none";\nAPT::Keep-Downloaded-Packages "true";\n'
    )
    browser_source = lock["browser"].get("source")
    browser_key_sha = lock["browser"].get("signing_key_sha256")
    if browser_pkg == "google-chrome-stable":
        key = downloads / "google-signing-key.pub"
        download(
            "https://dl.google.com/linux/linux_signing_key.pub",
            browser_key_sha,
            key,
        )
        key_dir = root / "etc/apt/keyrings"
        key_dir.mkdir(exist_ok=True)
        run(
            [
                "gpg",
                "--batch",
                "--dearmor",
                "--output",
                str(key_dir / "google-chrome.gpg"),
                str(key),
            ]
        )
        (root / "etc/apt/sources.list.d/google-chrome.list").write_text(
            "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] "
            + browser_source
            + " stable main\n"
        )
    elif browser_source and browser_key_sha:
        key_url = lock["browser"]["signing_key_url"]
        key = downloads / f"{browser_pkg}-signing-key.asc"
        download(key_url, browser_key_sha, key)
        key_dir = root / "etc/apt/keyrings"
        key_dir.mkdir(exist_ok=True)
        keyring_file = key_dir / f"{browser_pkg}.gpg"
        run(
            [
                "gpg",
                "--batch",
                "--dearmor",
                "--output",
                str(keyring_file),
                str(key),
            ]
        )
        suite = lock["browser"].get("suite", "jammy")
        component = lock["browser"].get("component", "main")
        (root / f"etc/apt/sources.list.d/{browser_pkg}.list").write_text(
            f"deb [arch=amd64 signed-by=/etc/apt/keyrings/{browser_pkg}.gpg] "
            f"{browser_source} {suite} {component}\n"
        )
    run(["chroot", str(root), "apt-get", "update"])
    install_desktop(root, lock, downloads)
    print(str(root))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--keyring", type=Path, required=True)
    parser.add_argument("--debootstrap", type=Path, required=True)
    parser.add_argument("--debootstrap-data", type=Path)
    parser.add_argument("--download-cache", type=Path)
    parser.add_argument(
        "--allow-proprietary-browser",
        action="store_true",
        help=(
            "Explicitly opt in to installing proprietary google-chrome-stable for "
            "private, local-only builds (not redistributable)."
        ),
    )
    prepare(parser.parse_args())
