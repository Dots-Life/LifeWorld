"""Task grouping is human-readable; release identity is portable at runtime."""

import re
import unicodedata

from lifeworld.core.package_identity import valid_package_id


def validate_task_identity(value):
    task_id = value.get("task_id")
    if (
        not isinstance(task_id, str)
        or not 1 <= len(task_id) <= 128
        or task_id != unicodedata.normalize("NFC", task_id)
        or not task_id[0].isalnum()
        or ".." in task_id
        or any(not (c.isalnum() or c in "-_.") for c in task_id)
    ):
        raise ValueError(
            "Task task_id requires 1–128 letters (including Chinese), numbers, hyphens, underscores or dots"
        )
    if not valid_package_id(
        value.get("release_id")
    ):
        raise ValueError("Task release_id requires a portable ASCII package ID")
    version = value.get("version")
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9]+(?:\.[0-9]+)*(?:[-+][a-zA-Z0-9.-]+)?", version
    ):
        raise ValueError(
            "Task version requires an explicit content version, for example 0.0"
        )
    result = {"task_id": task_id, "version": version}
    if "release_id" in value:
        result["release_id"] = value["release_id"]
    return result
