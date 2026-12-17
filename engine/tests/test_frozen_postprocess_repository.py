"""A frozen Processor uses its sealed source identity, never a mutable worktree."""

import importlib
import json
from hashlib import sha1, sha256
from pathlib import Path

import pytest


@pytest.fixture
def common(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "harbor/scripts")
    )
    return importlib.import_module("lifeworld_postprocess.common")


def frozen(tmp_path):
    root = tmp_path / "release" / "processor"
    root.mkdir(parents=True)
    (root / "run.py").write_text("print('frozen')\n")
    entry = {
        "commit": "a" * 40,
        "snapshot": "working-tree",
        "uncommitted_paths": ["run.py"],
        "files": {
            "run.py": {
                "sha256": sha256((root / "run.py").read_bytes()).hexdigest(),
                "git_mode": "100644",
                "bytes": len((root / "run.py").read_bytes()),
                "git_oid": sha1(b"blob 16\0print('frozen')\n").hexdigest(),
            }
        },
    }
    manifest = root.parent / "source-manifest.json"
    manifest.write_text(json.dumps({"processor": entry}))
    return root, manifest


def test_frozen_processor_identity_records_actual_source_without_git(
    common, tmp_path, monkeypatch
):
    root, manifest = frozen(tmp_path)
    monkeypatch.setattr(
        common.subprocess, "check_output", lambda *a, **k: pytest.fail("Git invoked")
    )
    identity = common.repository_identity(root)
    assert identity["source"] == "deployment-manifest"
    assert identity["commit"] == "a" * 40
    assert identity["dirty"] is True
    assert (
        identity["source_manifest_sha256"] == sha256(manifest.read_bytes()).hexdigest()
    )
    assert identity["file_count"] == 1
    assert identity["uncommitted_paths"] == ["run.py"]


@pytest.mark.parametrize("change", ["bytes", "missing", "extra", "mode", "git"])
def test_changed_processor_never_falls_back_to_git(common, tmp_path, change):
    root, _ = frozen(tmp_path)
    if change == "bytes":
        (root / "run.py").write_text("print('changed')\n")
    elif change == "missing":
        (root / "run.py").unlink()
    elif change == "extra":
        (root / "injected.py").write_text("pass")
    elif change == "mode":
        (root / "run.py").chmod(0o755)
    else:
        (root / ".git").write_text("gitdir: /mutable/workspace/.git")
    with pytest.raises(ValueError, match="Frozen Processor"):
        common.repository_identity(root)


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "malformed",
        "unregistered",
        "commit",
        "traversal",
        "mode",
        "size",
        "oid",
    ],
)
def test_invalid_deployment_manifest_is_refused(common, tmp_path, change):
    root, manifest = frozen(tmp_path)
    value = json.loads(manifest.read_text())
    if change == "missing":
        manifest.unlink()
    elif change == "malformed":
        manifest.write_text("{")
    else:
        if change == "unregistered":
            value = {"another-processor": value["processor"]}
        elif change == "commit":
            value["processor"]["commit"] = "invented"
        elif change == "traversal":
            value["processor"]["files"]["../run.py"] = value["processor"]["files"][
                "run.py"
            ]
        elif change == "mode":
            value["processor"]["files"]["run.py"]["git_mode"] = "unsafe"
        elif change == "size":
            value["processor"]["files"]["run.py"]["bytes"] += 1
        else:
            value["processor"]["files"]["run.py"]["git_oid"] = "0" * 40
        manifest.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="Frozen Processor"):
        common.repository_identity(root)


def test_source_link_cannot_escape_registered_root(common, tmp_path):
    root, manifest = frozen(tmp_path)
    (root / "run.py").unlink()
    (root / "run.py").symlink_to("../../outside.py")
    (tmp_path / "outside.py").write_text("mutable")
    value = json.loads(manifest.read_text())
    value["processor"]["files"]["run.py"] = {
        "sha256": sha256(b"../../outside.py").hexdigest(),
        "git_mode": "120000",
        "bytes": len(b"../../outside.py"),
        "git_oid": sha1(b"blob 16\0../../outside.py").hexdigest(),
    }
    manifest.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="source link escapes"):
        common.repository_identity(root)


def test_another_root_cannot_borrow_processor_registration(common, tmp_path):
    root, manifest = frozen(tmp_path)
    other = root.with_name("processor-copy")
    root.rename(other)
    with pytest.raises(ValueError, match="exact processor directory"):
        common.repository_identity(other)


def test_root_symlink_is_not_a_registered_deployment(common, tmp_path):
    root, _ = frozen(tmp_path)
    alias = tmp_path / "processor"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError, match="exact processor directory"):
        common.repository_identity(alias)


def test_installed_deployment_without_manifest_never_uses_a_git_reference(common, tmp_path):
    root, manifest = frozen(tmp_path)
    manifest.unlink()
    (root.parent / ".deployment-archive.json").write_text("{}")
    (root / ".git").write_text("gitdir: /mutable/workspace/.git")
    with pytest.raises(ValueError, match="source-manifest.json is required"):
        common.repository_identity(root)
