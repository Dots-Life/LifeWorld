"""Root-only image acceptance over the private bootstrap channel."""

import hashlib
import json
import pathlib
import re
import stat
import subprocess
from guest_session import launch_argv

INVENTORY = pathlib.Path("/usr/local/share/native-software/installed.json")


def validate_requirements(rows):
    if type(rows) is not list or len(rows) > 32:
        raise ValueError("native software requirements must be at most 32 packages")
    seen = set()
    commands = set()
    for row in rows:
        if type(row) is not dict or set(row) != {
            "package_id",
            "release_id",
            "version",
            "manifest_sha256",
            "commands",
        }:
            raise ValueError("invalid native software requirement fields")
        for key in ("package_id", "release_id"):
            if (
                type(row[key]) is not str
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", row[key])
                or ".." in row[key]
            ):
                raise ValueError("invalid native software identity")
        if (
            type(row["version"]) is not str
            or not row["version"]
            or len(row["version"]) > 120
        ):
            raise ValueError("invalid native software version")
        if type(row["manifest_sha256"]) is not str or not re.fullmatch(
            r"[a-f0-9]{64}", row["manifest_sha256"]
        ):
            raise ValueError("native software requires its exact manifest digest")
        if type(row["commands"]) is not dict or not row["commands"]:
            raise ValueError("native software requires ordinary commands")
        for name, path in row["commands"].items():
            if (
                not re.fullmatch(r"[a-z][a-z0-9_-]*", name)
                or path != "/usr/bin/" + name
            ):
                raise ValueError("invalid native software executable path")
        if row["package_id"] in seen or commands.intersection(row["commands"]):
            raise ValueError("native software revisions or commands conflict")
        seen.add(row["package_id"])
        commands.update(row["commands"])
    return rows


def verify(expected):
    validate_requirements(expected)
    if not expected:
        return {"verified": []}
    path = INVENTORY
    for item in [path, *path.parents]:
        info = item.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise ValueError("native software installation is not image protected")
    if path.parent.stat().st_mode & 0o077 or path.stat().st_mode & 0o077:
        raise ValueError("native software inventory must be private")
    receipt = json.loads(path.read_text())
    if receipt["schema_id"] != "lifeworld.native-software-installation":
        raise ValueError("native software inventory has an invalid format")
    installed = {row["package_id"]: row for row in receipt["packages"]}
    if len(installed) != len(receipt["packages"]):
        raise ValueError("duplicate installed software")
    verified = []
    for required in expected:
        actual = installed.get(required["package_id"])
        if actual is None or any(actual.get(k) != v for k, v in required.items()):
            raise ValueError("required native software is missing or differs from Task")
        if actual["capability_probe"]["cpu_file_probe"] != "passed":
            raise ValueError("native software has no CPU file capability acceptance")
        for name, executable in required["commands"].items():
            program = pathlib.Path(executable)
            info = program.stat()
            if (
                info.st_uid != 0
                or info.st_mode & 0o022
                or not stat.S_ISREG(info.st_mode)
            ):
                raise ValueError("native software executable is not image protected")
            with program.open("rb") as stream:
                digest = hashlib.sha256()
                while block := stream.read(1024 * 1024):
                    digest.update(block)
            if digest.hexdigest() != actual["executable_sha256"][name]:
                raise ValueError("native software executable digest mismatch")
        command = "blender" if "blender" in required["commands"] else "ffmpeg"
        argument = "--version" if command == "blender" else "-version"
        result = subprocess.run(
            launch_argv([required["commands"][command], argument], 1000, 1000),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": "/home/user",
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
            },
        )
        prefix = "Blender " if command == "blender" else "ffmpeg version "
        rows = [row for row in result.stdout.splitlines() if row.startswith(prefix)]
        if rows != [actual["capability_probe"]["version_output"]]:
            raise ValueError("native software runtime version mismatch")
        verified.append(
            {
                k: required[k]
                for k in ("package_id", "release_id", "version", "manifest_sha256")
            }
        )
    return {"verified": verified}
