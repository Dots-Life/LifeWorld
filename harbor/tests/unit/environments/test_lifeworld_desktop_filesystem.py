from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from harbor.environments.lifeworld.desktop_filesystem import (
    DesktopFilesystemMaterializer,
)


class RecordingTransport:
    def __init__(self):
        self.calls = []

    async def apply_overlay(self, entries):
        self.calls.extend(entries)


@pytest.mark.parametrize('name', ['History', 'Bookmarks'])
def test_browser_overlay_resolves_only_data_files(tmp_path, name):
    from harbor_cua.guest_paths import BROWSER_PROFILE
    from harbor.environments.lifeworld.runtime_capabilities import _validate_agent_filesystem_manifest
    root, manifest = _bundle(tmp_path)
    row = manifest['entries'][1]
    row['target'] = {'root': 'browser', 'path': name}
    manifest['entries'] = [row]
    _validate_agent_filesystem_manifest(manifest)
    materializer = DesktopFilesystemMaterializer(bundle_root=root, manifest=manifest,
        persona_user='user', transport=RecordingTransport())
    assert materializer.entries[0]['target'] == BROWSER_PROFILE + '/Default/' + name


@pytest.mark.parametrize('name', ['Preferences', 'Login Data', 'Extensions/entry.js', '../History'])
def test_browser_overlay_rejects_non_data_paths(tmp_path, name):
    from harbor.environments.lifeworld.runtime_capabilities import (
        _validate_agent_filesystem_manifest, RuntimeCapabilityError,
    )
    root, manifest = _bundle(tmp_path)
    row = manifest['entries'][1]
    row['target'] = {'root': 'browser', 'path': name}
    manifest['entries'] = [row]
    with pytest.raises(RuntimeCapabilityError):
        _validate_agent_filesystem_manifest(manifest)
    with pytest.raises(ValueError):
        DesktopFilesystemMaterializer(bundle_root=root, manifest=manifest,
            persona_user='user', transport=RecordingTransport())


def _bundle(tmp_path: Path, content: bytes = b"care plan") -> tuple[Path, dict]:
    root = tmp_path / "bundle"
    blob = root / "blobs" / hashlib.sha256(content).hexdigest()
    blob.parent.mkdir(parents=True)
    blob.write_bytes(content)
    manifest = {
        "schema_id": "lifeworld.agent-filesystem",
        "base_pack": "cn-personal-desktop@2026-08",
        "entries": [
            {
                "op": "remove",
                "target": {"root": "documents", "path": "QGroundControl"},
                "origin": "base",
            },
            {
                "op": "add",
                "target": {"root": "documents", "path": "家庭事务/联系人.txt"},
                "origin": "persona",
                "source": f"blobs/{blob.name}",
                "digest": f"sha256:{blob.name}",
                "size": len(content),
                "mime": "text/plain",
                "mode": 0o640,
                "mtime": 1788192000,
            },
            {
                "op": "replace",
                "target": {"root": "downloads", "path": "出院清单.txt"},
                "origin": "task",
                "source": f"blobs/{blob.name}",
                "digest": f"sha256:{blob.name}",
                "size": len(content),
                "mime": "text/plain",
                "mode": 0o644,
                "mtime": 1788192000,
            },
        ],
    }
    (root / "manifest.json").write_text(json.dumps(manifest))
    return root, manifest


@pytest.mark.asyncio
async def test_materializer_applies_base_persona_and_task_layers_in_order(tmp_path):
    root, manifest = _bundle(tmp_path)
    transport = RecordingTransport()
    materializer = DesktopFilesystemMaterializer(
        bundle_root=root,
        manifest=manifest,
        persona_user="user",
        transport=transport,
    )

    await materializer.materialize()

    assert [entry["op"] for entry in transport.calls] == ["remove", "add", "replace"]
    assert [entry["target"] for entry in transport.calls] == [
        "/home/user/Documents/QGroundControl",
        "/home/user/Documents/家庭事务/联系人.txt",
        "/home/user/Downloads/出院清单.txt",
    ]
    assert transport.calls[1]["source"].read_bytes() == b"care plan"


@pytest.mark.parametrize(
    "mutation, message",
    [
        (
            lambda manifest: manifest["entries"][1]["target"].update(
                {"path": "../escape"}
            ),
            "path must be relative",
        ),
        (
            lambda manifest: manifest["entries"][1].update(
                {"digest": "sha256:" + "0" * 64}
            ),
            "digest mismatch",
        ),
        (
            lambda manifest: manifest["entries"][1].update({"source": "../secret"}),
            "path must be relative",
        ),
    ],
)
def test_materializer_rejects_untrusted_manifest_paths_and_blobs(
    tmp_path, mutation, message
):
    root, manifest = _bundle(tmp_path)
    mutation(manifest)

    with pytest.raises(ValueError, match=message):
        DesktopFilesystemMaterializer(
            bundle_root=root,
            manifest=manifest,
            persona_user="user",
            transport=RecordingTransport(),
        )
