"""Seal explicitly named review material on the Engine side, never for Agents."""

import hashlib
import json
import re
from pathlib import Path


def materialize_review_source(source_root: Path, engine_root: Path, task_id: str, version: str):
    source = source_root / "review" / "task-source.json"
    if not source.exists():
        return
    if source.is_symlink() or not source.resolve().is_relative_to(source_root.resolve()):
        raise ValueError("Review source must belong to this Task")
    raw = source.read_bytes()
    if len(raw) > 1024 * 1024:
        raise ValueError("Review source exceeds the preview limit")
    value = json.loads(raw)
    required = {"schema_id", "visibility", "task_id", "task_version", "source_name", "source_sha256", "markdown", "markdown_sha256"}
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError("Invalid reviewer-only source schema")
    if value["schema_id"] != "lifeworld.task-review-source" or value["visibility"] != "reviewer_only":
        raise ValueError("Review source must be reviewer-only")
    if value["task_id"] != task_id or value["task_version"] != version:
        raise ValueError("Review source Task identity mismatch")
    if not all(isinstance(value[key], str) and value[key] for key in required):
        raise ValueError("Review source fields must be nonempty strings")
    if not re.fullmatch(r"[0-9a-f]{64}", value["source_sha256"]):
        raise ValueError("Invalid original-source digest")
    if hashlib.sha256(value["markdown"].encode()).hexdigest() != value["markdown_sha256"]:
        raise ValueError("Review source text digest mismatch")
    target = engine_root / "review" / "task-source.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
