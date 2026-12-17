"""One source metadata parser shared by local development and platform intake."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile

from lifeworld.core.events import ENGINE_VERSION
from .manifest import load_manifest
from .packaging import PackageBuildError, directory_digest, unpack_source


def submission_notes(root: Path) -> dict:
    path = root / "SUBMISSION.md"
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise PackageBuildError(
            "SUBMISSION.md must be a UTF-8 file describing this submission",
            stage="submission",
        ) from exc
    if not text.strip() or len(raw) > 32 * 1024:
        raise PackageBuildError(
            "SUBMISSION.md must be non-empty and at most 32 KiB", stage="submission"
        )
    lines = [
        re.sub(r"^\s*(?:#+\s*|[-*+]\s+)", "", line).strip()
        for line in text.splitlines()
        if line.strip()
    ]
    return {
        "text": text,
        "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "summary": lines[0][:240],
    }


def client_metadata(root, body):
    from lifeworld.apps.client_delivery import validate_variants, variant_catalog

    client = body.get("client", {})
    interfaces = body.get("supported_interfaces", [])
    variants = validate_variants(client.get("delivery_variants", []), root)
    choices = (
        [
            {
                "variant": "website",
                "kind": "website",
                "adapter": client.get("mode", "renderer"),
            }
        ]
        if "gui" in interfaces and client.get("website_enabled", True)
        else []
    )
    choices.extend(
        {
            "variant": row["id"],
            "kind": row["kind"],
            "adapter": row["adapter"],
            "target": row["target"],
            "dependencies": row["dependencies"],
            "artifact_digest": row["artifact_digest"],
        }
        for row in variant_catalog(root, variants)
    )
    return {"supported_interfaces": interfaces, "gui_clients": choices}


def source_metadata(root: Path) -> dict:
    manifest = load_manifest(root)
    # SUBMISSION.md is optional for every package; it is validated when present.
    notes = submission_notes(root) if (root / "SUBMISSION.md").exists() else None
    return {
        "engine_version": ENGINE_VERSION,
        "package_id": manifest.package_id,
        "release_id": manifest.release_id,
        "display_name": manifest.value["display_name"],
        "package_version": manifest.version,
        "kind": manifest.kind,
        "source_digest": directory_digest(root),
        "submission": notes,
        "private_data": manifest.value.get("private_data", {"datasets": []}),
        "components": [
            {
                "kind": kind,
                "ref": f"{kind}://{body['app_id'] if kind == 'app' else body['package_id']}@{manifest.version}",
                **(client_metadata(root, body) if kind == "app" else {}),
            }
            for kind, field in [
                ("app", manifest.value.get("app_contract") or manifest.app),
                ("organization", manifest.organization),
                (
                    "component",
                    "worldengine.json" if manifest.kind == "component" else "",
                ),
            ]
            if field
            for body in [json.loads((root / field).read_text())]
        ],
    }


def inspect_source(source: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="worldengine-submission-") as temporary:
        return source_metadata(
            unpack_source(source.resolve(), Path(temporary) / "input")
        )
