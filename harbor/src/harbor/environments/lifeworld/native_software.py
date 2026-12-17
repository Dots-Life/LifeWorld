"""Private controller requirements for ordinary CPU programs in the guest."""

import json
from pathlib import Path
import re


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


def accept_verification(environment, requirements, report):
    expected = [
        {k: row[k] for k in ("package_id", "release_id", "version", "manifest_sha256")}
        for row in requirements
    ]
    if report != {"verified": expected}:
        raise RuntimeError("native software private acceptance differs from Task")
    if requirements:
        target = Path(environment.trial_paths.trial_dir) / "native-software.json"
        target.write_text(json.dumps(report, indent=2) + "\n")
        target.chmod(0o600)
