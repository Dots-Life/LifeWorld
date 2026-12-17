"""Author-owned execution preferences and exact software source selections."""

import re
from lifeworld.core.package_identity import valid_package_id


def validate_run_spec(task):
    execution = task.get("execution")
    if (
        not isinstance(execution, dict)
        or not {"mode", "name"} <= set(execution)
        or set(execution) - {"mode", "name", "models"}
    ):
        raise ValueError(
            "Task execution requires mode and name (null for automatic naming)"
        )
    if not isinstance(execution["mode"], str) or execution["mode"] not in {
        "manual",
        "agent",
    }:
        raise ValueError("Task execution.mode must be manual or agent")
    name = execution["name"]
    if name is not None and (
        not isinstance(name, str)
        or not name.strip()
        or len(name) > 160
        or any(ord(c) < 32 for c in name)
    ):
        raise ValueError(
            "Task execution.name must be null or 1–160 printable characters"
        )
    if "models" in execution:
        from .model_selection import validate_model_selection

        validate_model_selection(execution["models"])
        if execution["mode"] == "manual" and "model" in execution["models"]:
            raise ValueError("Manual Task must not declare an Agent model")
    software = task.get("software", [])
    if not isinstance(software, list) or len(software) > 100:
        raise ValueError(
            "Task software must be an array of at most 100 exact revisions"
        )
    seen = set()
    for item in software:
        if not isinstance(item, dict) or set(item) != {
            "package_id",
            "release_id",
            "kind",
            "version",
            "source_digest",
        }:
            raise ValueError(
                "Task software requires package_id, release_id, kind, version and source_digest"
            )
        if (
            not isinstance(item["kind"], str)
            or item["kind"] not in {"app", "organization", "bundle", "component"}
            or not isinstance(item["package_id"], str)
            or not valid_package_id(item["package_id"])
            or not valid_package_id(item["release_id"])
        ):
            raise ValueError("Invalid Task software identity")
        if (
            not isinstance(item["version"], str)
            or not item["version"]
            or any(c in item["version"] for c in "/\\")
        ):
            raise ValueError("Invalid Task software version")
        if not isinstance(item["source_digest"], str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", item["source_digest"]
        ):
            raise ValueError("Task software must pin its source tree SHA256")
        key = item["kind"], item["package_id"]
        if key in seen:
            raise ValueError("Task selects multiple revisions of the same software")
        seen.add(key)
    return {"execution": execution, "software": software}
