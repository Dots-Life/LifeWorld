"""Install selected native software recipes in an isolated, unbound build root.

Only signed distro packages run maintainer scripts. Recipes contain no hooks.
All fetched archives are pinned by the signed APT plan and retained externally.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lifeworld.native_software.manifest import load_package, requirement
from lifeworld.native_software.probes import probe
from bootstrap import download, ENV


RECEIPT = "usr/local/share/native-software/installed.json"


def execute(root, *argv):
    return subprocess.check_output(
        ["chroot", str(root), *argv], text=True, env=ENV, timeout=600
    ).strip()


def versions(root):
    value = execute(root, "/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\n")
    return dict(row.split("\t") for row in value.splitlines())


def install_software(root, sources, downloads, *, refresh_apt_indexes=False):
    root = Path(root).resolve(strict=True)
    downloads = Path(downloads).resolve()
    if (
        os.getuid() != 0
        or root == Path("/")
        or root in downloads.parents
        or downloads == root
    ):
        raise ValueError(
            "native software requires an isolated root and external download cache"
        )
    if 'VERSION_ID="22.04"' not in (root / "etc/os-release").read_text():
        raise ValueError("native software requires the current Ubuntu guest ABI")
    packages = [load_package(source) for source in sources]
    if not packages or len({p["package_id"] for p in packages}) != len(packages):
        raise ValueError("select one revision of each native software package")
    if (root / RECEIPT).exists():
        raise ValueError("native software assembly requires a fresh base tree")
    selected = {}
    exposed = set()
    for package in packages:
        if exposed.intersection(package["commands"]):
            raise ValueError("native software command conflict")
        exposed.update(package["commands"])
        for name, version in package["apt_packages"].items():
            if name in selected and selected[name] != version:
                raise ValueError("native software distro dependency conflict")
            selected[name] = version
    before = versions(root)
    for name, version in selected.items():
        if name in before and before[name] != version:
            raise ValueError("native software may not replace a pinned base package")
    if refresh_apt_indexes:
        execute(root, "/usr/bin/apt-get", "update")
    command = [
        "/usr/bin/apt-get",
        "install",
        "--no-upgrade",
        "--no-install-recommends",
        "-y",
        *[n + "=" + v for n, v in sorted(selected.items())],
    ]
    plan = execute(
        root,
        *command[:1],
        "-qq",
        "--print-uris",
        "-o",
        "Acquire::ForceHash=sha256",
        *command[1:],
    )
    mirror = json.loads(Path(__file__).with_name("sources.json").read_text())["mirror"]
    artifacts = []
    downloads.mkdir(parents=True, exist_ok=True)
    for line in plan.splitlines():
        if not line.startswith("'"):
            continue
        url, filename, size, checksum = shlex.split(line)
        algorithm, sha = checksum.split(":", 1)
        if (
            algorithm != "SHA256"
            or len(sha) != 64
            or any(c not in "0123456789abcdef" for c in sha)
            or Path(filename).name != filename
            or not filename.endswith(".deb")
            or int(size) <= 0
            or urlsplit(url).netloc != urlsplit(mirror).netloc
            or not url.startswith(mirror.rstrip("/") + "/")
        ):
            raise ValueError(
                "native software artifact is not from the signed distro plan"
            )
        artifacts.append(
            {"url": url, "filename": filename, "bytes": int(size), "sha256": sha}
        )
    if len({a["filename"] for a in artifacts}) != len(artifacts):
        raise ValueError("native software APT plan contains duplicate archives")
    (downloads / "package-artifacts.json").write_text(
        json.dumps(artifacts, indent=2) + "\n"
    )

    def fetch(artifact):
        target = downloads / artifact["filename"]
        try:
            download(
                artifact["url"], artifact["sha256"], target, size=artifact["bytes"]
            )
        except Exception as exc:
            raise ValueError(
                "native software archive unavailable or invalid: "
                + artifact["filename"]
            ) from exc
        if target.stat().st_size != artifact["bytes"]:
            raise ValueError("native software archive size mismatch")
        shutil.copyfile(target, root / "var/cache/apt/archives" / artifact["filename"])

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(fetch, artifacts))
    subprocess.run(
        ["chroot", str(root), *command[:1], "--no-download", *command[1:]],
        check=True,
        env=ENV,
        timeout=600,
    )
    after = versions(root)
    if any(after.get(name) != version for name, version in before.items()) or any(
        after.get(name) != version for name, version in selected.items()
    ):
        raise ValueError(
            "native software changed pinned base packages or omitted a selection"
        )
    installed = []
    for package in packages:

        def ordinary(*argv):
            return subprocess.check_output(
                [
                    "chroot",
                    "--userspec=1000:1000",
                    "--groups=",
                    str(root),
                    "/usr/bin/env",
                    "HOME=/home/user",
                    "OMP_NUM_THREADS=1",
                    "OPENBLAS_NUM_THREADS=1",
                    *argv,
                ],
                text=True,
                env=ENV,
                timeout=600,
            ).strip()

        result = probe(root, package, ordinary)
        files = {}
        for name, path in package["commands"].items():
            # Resolve inside the chroot; absolute guest symlinks must not read
            # the builder's own /usr/bin or other host paths.
            value = execute(root, "/usr/bin/sha256sum", path).split()[0]
            files[name] = value
        installed.append(
            {
                **requirement(package),
                "executable_sha256": files,
                "capability_probe": result,
            }
        )
    receipt = {
        "schema_id": "lifeworld.native-software-installation",
        "engine_version": packages[0]["engine_version"],
        "packages": installed,
        "base_packages_sha256": hashlib.sha256(
            json.dumps(before, sort_keys=True).encode()
        ).hexdigest(),
        "added_distro_packages": {n: v for n, v in after.items() if n not in before},
        "artifacts": artifacts,
    }
    target = root / RECEIPT
    target.parent.mkdir(parents=True, exist_ok=True)
    target.parent.chmod(0o700)
    target.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    target.chmod(0o400)
    (downloads / "installation.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
    )
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-root", type=Path, required=True)
    parser.add_argument("--package", type=Path, action="append", required=True)
    parser.add_argument("--download-cache", type=Path, required=True)
    parser.add_argument("--refresh-apt-indexes", action="store_true")
    args = parser.parse_args()
    receipt = install_software(
        args.prepared_root,
        args.package,
        args.download_cache,
        refresh_apt_indexes=args.refresh_apt_indexes,
    )
    print(json.dumps({"installed": [p["package_id"] for p in receipt["packages"]]}))
