"""The offline builder preserves its immutable base and rejects scope drift."""

import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest


@pytest.fixture
def builder(monkeypatch):
    directory = Path(__file__).parents[1] / "harbor/native_guest"
    monkeypatch.syspath_prepend(str(directory))
    spec = importlib.util.spec_from_file_location(
        "update_harness_image", directory / "update_harness_image.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("change", ["package", "sdk", "client_removal", "upstream"])
def test_update_rejects_changes_requiring_full_assembly(builder, change):
    base = {
        "packages": {"python": "1"},
        "harnesses": {
            "claude": {"version": "1", "archive": {"sha256": "a"}},
            "openhands": {"version": "1"},
            "clients": {"client.py": "a"},
        },
    }
    target = copy.deepcopy(base)
    if change == "package":
        target["packages"]["python"] = "2"
    elif change == "sdk":
        target["harnesses"]["openhands"]["version"] = "2"
    elif change == "client_removal":
        del target["harnesses"]["clients"]["client.py"]
    else:
        target["harnesses"]["claude"]["archive"]["sha256"] = "b"
    with pytest.raises(ValueError, match="full image assembly"):
        builder.validate_locks(base, target)


def test_update_allows_a_new_hash_locked_client(builder):
    base = {
        "harnesses": {
            "claude": {"version": "1", "archive": {"sha256": "a"}},
            "clients": {"client.py": "a"},
        }
    }
    target = copy.deepcopy(base)
    target["harnesses"]["clients"]["gateway.py"] = "b"
    builder.validate_locks(base, target)


def test_update_removes_only_the_host_controller_client(builder):
    base = {
        "harnesses": {
            "claude": {"version": "1", "archive": {"sha256": "a"}},
            "clients": {"persistent_session.py": "host", "client.py": "guest"},
        }
    }
    target = copy.deepcopy(base)
    del target["harnesses"]["clients"]["persistent_session.py"]
    builder.validate_locks(base, target)
    builder.validate_locks(target, target)
    with pytest.raises(ValueError, match="host controller"):
        builder.validate_locks(target, base)
    changed = copy.deepcopy(target)
    del changed["harnesses"]["clients"]["client.py"]
    with pytest.raises(ValueError, match="full image assembly"):
        builder.validate_locks(base, changed)


def test_current_guest_lock_excludes_host_orchestration_source():
    sources = json.loads(
        (Path(__file__).parents[1] / "harbor/native_guest/sources.json").read_text()
    )
    assert "persistent_session.py" not in sources["harnesses"]["clients"]
    assert "pdf_read_guard.py" not in sources["harnesses"]["clients"]


def test_update_removes_session_hook_from_private_image_clients(builder, tmp_path):
    import importlib

    installer = importlib.import_module("install_harnesses")
    base = {
        "harnesses": {
            "claude": {"version": "1", "archive": {"sha256": "a"}},
            "clients": {"pdf_read_guard.py": "guard", "client.py": "guest"},
        }
    }
    target = copy.deepcopy(base)
    del target["harnesses"]["clients"]["pdf_read_guard.py"]
    builder.validate_locks(base, target)
    with pytest.raises(ValueError, match="native settings"):
        builder.validate_locks(target, base)
    with pytest.raises(ValueError, match="native settings"):
        installer.validate_client_destination(tmp_path, base["harnesses"]["clients"])


@pytest.mark.parametrize(
    "undeclared", ["persistent_session.py", "unknown.py", "__pycache__"]
)
def test_full_install_rejects_undeclared_clients_in_reused_root(
    builder, tmp_path, undeclared
):
    import importlib

    installer = importlib.import_module("install_harnesses")
    clients = tmp_path / builder.CLIENTS.lstrip("/")
    clients.mkdir(parents=True)
    (clients / "required.py").write_text("required client")
    (clients / "openhands-requirements.txt").write_text("locked requirements")
    installer.validate_client_destination(tmp_path, {"required.py": "digest"})
    unexpected = clients / undeclared
    if undeclared == "__pycache__":
        unexpected.mkdir()
    else:
        unexpected.write_text("stale implementation")
    with pytest.raises(ValueError, match="undeclared native clients"):
        installer.validate_client_destination(tmp_path, {"required.py": "digest"})
    assert unexpected.exists()  # Validation never silently edits a prepared root.
    assert (clients / "required.py").read_text() == "required client"


def test_full_install_refuses_host_controller_in_target_lock(builder, tmp_path):
    import importlib

    installer = importlib.import_module("install_harnesses")
    with pytest.raises(ValueError, match="host controller"):
        installer.validate_client_destination(
            tmp_path, {"persistent_session.py": "digest"}
        )


def test_update_allows_locked_openclaw_error_correction_once(builder):
    base = {
        "harnesses": {
            "clients": {},
            "claude": {"version": "fixture", "archive": {"sha256": "fixed"}},
            "openclaw": {"version": "fixture", "correction": {"id": "cron"}},
        }
    }
    target = copy.deepcopy(base)
    target["harnesses"]["openclaw"]["attempt_error"] = {"id": "current"}
    builder.validate_locks(base, target)
    builder.validate_locks(target, target)
    with pytest.raises(ValueError, match="full image assembly"):
        builder.validate_locks(target, base)
    changed = copy.deepcopy(target)
    changed["harnesses"]["openclaw"]["attempt_error"]["id"] = "unverified"
    with pytest.raises(ValueError, match="full image assembly"):
        builder.validate_locks(target, changed)


@pytest.fixture
def claude_rebuild(builder, tmp_path, monkeypatch):
    """Two distinct corrections share one pinned, cached upstream archive."""
    upstream, previous, target = (
        b"prefix OLD suffix",
        b"prefix PRE suffix",
        b"prefix NEW suffix",
    )
    manifest = json.loads(
        (
            Path(__file__).parents[1]
            / "harbor/native_guest/claude-background-patch.json"
        ).read_text()
    )
    manifest.update(
        id="target-fixture",
        upstream_version="fixture",
        upstream_binary_sha256=hashlib.sha256(upstream).hexdigest(),
        patched_binary_sha256=hashlib.sha256(target).hexdigest(),
        replacements=[{"before": "OLD", "after": "NEW", "count": 1}],
    )
    cache = tmp_path / "cache"
    cache.mkdir()
    archive = cache / "claude.tgz"

    def write_archive(binary=upstream, *, kind="regular"):
        with tarfile.open(archive, "w:gz") as package:
            member = tarfile.TarInfo(
                "package/other" if kind == "missing" else "package/claude"
            )
            if kind == "symlink":
                member.type = tarfile.SYMTYPE
                member.linkname = "/unexpected/executable"
                package.addfile(member)
            else:
                member.size = len(binary)
                package.addfile(member, io.BytesIO(binary))
                if kind == "duplicate":
                    package.addfile(member, io.BytesIO(binary))

    write_archive()
    source = {
        "version": "fixture",
        "archive": {
            "url": "https://invalid.example/claude.tgz",
            "sha256": builder.sha256(archive),
        },
        "correction": {
            "id": "target-fixture",
            "patched_binary_sha256": hashlib.sha256(target).hexdigest(),
        },
    }
    base_source = copy.deepcopy(source)
    base_source["correction"] = {
        "id": "previous-fixture",
        "patched_binary_sha256": hashlib.sha256(previous).hexdigest(),
    }
    base_receipt = {
        "id": "previous-fixture",
        "upstream_version": "fixture",
        "upstream_binary_sha256": manifest["upstream_binary_sha256"],
        "patched_binary_sha256": hashlib.sha256(previous).hexdigest(),
        "binary_size": len(previous),
    }
    monkeypatch.setattr(builder, "load_pinned_manifest", lambda _: manifest)
    return {
        "previous": previous,
        "upstream": upstream,
        "target": target,
        "manifest": manifest,
        "source": source,
        "base_source": base_source,
        "base_receipt": base_receipt,
        "cache": cache,
        "archive": archive,
        "write_archive": write_archive,
    }


def test_rebuild_uses_canonical_upstream_and_records_current_correction(
    builder, claude_rebuild
):
    f = claude_rebuild
    result, receipt = builder.rebuild_claude(
        f["previous"], f["base_source"], f["base_receipt"], f["source"], f["cache"]
    )
    assert result == f["target"]
    assert (result, receipt) == builder.apply_patch_bytes(f["upstream"], f["manifest"])
    assert receipt["id"] == "target-fixture"
    assert (
        receipt["upstream_binary_sha256"] == hashlib.sha256(f["upstream"]).hexdigest()
    )
    assert receipt["patched_binary_sha256"] == hashlib.sha256(f["target"]).hexdigest()
    assert builder.sha256(f["archive"]) == f["source"]["archive"]["sha256"]
    # Supporting an offline base update does not add old binaries to the
    # correction's accepted inputs, or cause the old correction to be replayed.
    with pytest.raises(ValueError, match="pinned correction input"):
        builder.apply_patch_bytes(f["previous"], f["manifest"])


@pytest.mark.parametrize(
    "drift",
    [
        "binary",
        "id",
        "upstream_version",
        "upstream_binary_sha256",
        "patched_binary_sha256",
        "binary_size",
        "base_lock",
    ],
)
def test_rebuild_rejects_base_binary_or_receipt_drift_before_archive_access(
    builder, claude_rebuild, monkeypatch, drift
):
    f = claude_rebuild
    previous = f["previous"]
    if drift == "binary":
        previous = b"prefix BAD suffix"
    elif drift == "base_lock":
        f["base_source"]["correction"]["patched_binary_sha256"] = "0" * 64
    else:
        f["base_receipt"][drift] = "unexpected"

    def unexpected_download(*_):
        raise AssertionError("unverified base reached archive access")

    monkeypatch.setattr(builder, "download", unexpected_download)
    with pytest.raises(ValueError, match="base image Claude"):
        builder.rebuild_claude(
            previous, f["base_source"], f["base_receipt"], f["source"], f["cache"]
        )


@pytest.mark.parametrize(
    "drift",
    [
        "cached_bytes",
        "missing",
        "duplicate",
        "symlink",
        "executable",
        "already_corrected",
    ],
)
def test_rebuild_rejects_archive_or_upstream_drift(builder, claude_rebuild, drift):
    f = claude_rebuild
    if drift == "cached_bytes":
        f["archive"].write_bytes(b"corrupt archive")
        expected = "cached harness source hash mismatch"
    else:
        binary = (
            f["target"]
            if drift == "already_corrected"
            else b"prefix BAD suffix"
            if drift == "executable"
            else f["upstream"]
        )
        f["write_archive"](binary, kind=drift)
        archive_hash = builder.sha256(f["archive"])
        f["source"]["archive"]["sha256"] = archive_hash
        f["base_source"]["archive"]["sha256"] = archive_hash
        expected = (
            "locked upstream"
            if drift in {"executable", "already_corrected"}
            else "one regular package/claude"
        )
    with pytest.raises(ValueError, match=expected):
        builder.rebuild_claude(
            f["previous"], f["base_source"], f["base_receipt"], f["source"], f["cache"]
        )


def test_offline_replacement_preserves_base_and_inode_contract(builder, tmp_path):
    if os.getuid() or not all(
        shutil.which(t) for t in ("mkfs.ext4", "debugfs", "e2fsck")
    ):
        pytest.skip("requires root and ext4 image tools")
    root = tmp_path / "root"
    root.mkdir()
    (root / "claude").write_bytes(b"old pinned executable")
    (root / "claude").chmod(0o755)
    (root / "untouched").write_bytes(b"ordinary unrelated data")
    base = tmp_path / "base.ext4"
    with base.open("wb") as stream:
        stream.truncate(16 * 1024**2)
    subprocess.run(["mkfs.ext4", "-q", "-F", "-d", str(root), str(base)], check=True)
    original_digest = builder.sha256(base)
    candidate = tmp_path / "candidate.ext4"
    shutil.copyfile(base, candidate)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new validated pinned executable")
    installed_at = 1788220800
    builder.replace_file(
        candidate, "/claude", replacement, mode=0o755, installed_at=installed_at
    )
    assert (
        builder.read_file(candidate, "/claude", tmp_path / "readback", mode=0o755)
        == replacement.read_bytes()
    )
    info = builder.debugfs(candidate, "stat /claude")
    times = re.findall(r"(?:ctime|atime|mtime|crtime): 0x([0-9a-f]+)", info)
    assert len(times) == 4 and all(int(t, 16) == installed_at for t in times)
    builder.debugfs(candidate, 'dump /untouched "' + str(tmp_path / "untouched") + '"')
    assert (tmp_path / "untouched").read_bytes() == b"ordinary unrelated data"
    assert builder.sha256(base) == original_digest
    subprocess.run(["e2fsck", "-fn", str(candidate)], check=True, capture_output=True)

    repeated = tmp_path / "repeated.ext4"
    shutil.copyfile(base, repeated)
    builder.replace_file(
        repeated, "/claude", replacement, mode=0o755, installed_at=installed_at
    )
    assert builder.sha256(repeated) == builder.sha256(candidate)
    with pytest.raises(ValueError, match="unexpected protected harness inode"):
        builder.read_file(candidate, "/claude", tmp_path / "bad-mode", mode=0o444)
    builder.debugfs(
        repeated,
        "ea_set /claude user.build_probe retained",
        write=True,
        installed_at=installed_at,
    )
    with pytest.raises(ValueError, match="extended attributes"):
        builder.read_file(repeated, "/claude", tmp_path / "bad-xattr", mode=0o755)

    # Additions cannot overwrite even an unregistered pre-existing inode.
    with pytest.raises(ValueError, match="not absent"):
        builder.replace_file(
            candidate,
            "/untouched",
            replacement,
            mode=0o444,
            installed_at=installed_at,
            create=True,
        )
    builder.replace_file(
        candidate,
        "/gateway.py",
        replacement,
        mode=0o444,
        installed_at=installed_at,
        create=True,
    )
    assert (
        builder.read_file(
            candidate, "/gateway.py", tmp_path / "new-readback", mode=0o444
        )
        == replacement.read_bytes()
    )
    with pytest.raises(ValueError, match="not absent"):
        builder.replace_file(
            candidate,
            "/gateway.py",
            replacement,
            mode=0o444,
            installed_at=installed_at,
            create=True,
        )
    assert builder.sha256(base) == original_digest
    subprocess.run(["e2fsck", "-fn", str(candidate)], check=True, capture_output=True)


@pytest.mark.parametrize("obsolete_name", ["persistent_session.py", "pdf_read_guard.py"])
def test_offline_obsolete_source_removal_checks_hash_and_keeps_other_clients(
    builder, tmp_path, obsolete_name
):
    if os.getuid() or not all(
        shutil.which(t) for t in ("mkfs.ext4", "debugfs", "e2fsck")
    ):
        pytest.skip("requires root and ext4 image tools")
    root = tmp_path / "root"
    clients = root / builder.CLIENTS.lstrip("/")
    clients.mkdir(parents=True)
    old = clients / obsolete_name
    old.write_bytes(b"host controller source")
    old.chmod(0o444)
    retained = clients / "client.py"
    retained.write_bytes(b"required native client")
    retained.chmod(0o444)
    base = tmp_path / "base.ext4"
    with base.open("wb") as stream:
        stream.truncate(16 * 1024**2)
    subprocess.run(["mkfs.ext4", "-q", "-F", "-d", str(root), str(base)], check=True)
    baseline_hash = builder.sha256(base)
    candidate = tmp_path / "candidate.ext4"
    shutil.copyfile(base, candidate)
    for name, digest, message in (
        ("client.py", builder.sha256(retained), "full image assembly"),
        (obsolete_name, "0" * 64, "baseline lock"),
    ):
        with pytest.raises(ValueError, match=message):
            builder.remove_obsolete_client(
                candidate,
                name,
                digest,
                tmp_path / "bad-readback",
                installed_at=1788220800,
            )
        assert builder.sha256(candidate) == baseline_hash
    assert (
        builder.remove_obsolete_client(
            candidate,
            obsolete_name,
            builder.sha256(old),
            tmp_path / "removed",
            installed_at=1788220800,
        )
        == old.read_bytes()
    )
    builder.require_absent(candidate, builder.CLIENTS + obsolete_name)
    assert (
        builder.read_file(
            candidate, builder.CLIENTS + "client.py", tmp_path / "retained", mode=0o444
        )
        == retained.read_bytes()
    )
    assert builder.sha256(base) == baseline_hash
    subprocess.run(["e2fsck", "-fn", str(candidate)], check=True, capture_output=True)
