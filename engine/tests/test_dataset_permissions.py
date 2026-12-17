"""Published bytes are readable by the selected Engine group, never by other."""

from pathlib import Path
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile

import pytest

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.datasets import artifacts
from lifeworld.datasets.schema import DatasetError


def source(root):
    root.mkdir(parents=True)
    blob = b"synthetic permission fixture attachment\n"
    definition = {
        "schema_id": "lifeworld.dataset",
        "engine_version": ENGINE_VERSION,
        "dataset_id": "permission-fixture",
        "revision": "r1",
        "tables": {
            "records": {
                "source": "records.jsonl",
                "primary_key": "record_id",
                "schema": {
                    "type": "object",
                    "properties": {
                        "record_id": {"type": "string"},
                        "asset_id": {"type": "string"},
                    },
                    "required": ["record_id", "asset_id"],
                    "additionalProperties": False,
                },
                "asset_refs": [{"path": "/asset_id", "cardinality": "one"}],
            }
        },
        "assets": {
            "attachment": {
                "path": "attachment.txt",
                "sha256": hashlib.sha256(blob).hexdigest(),
                "media_type": "text/plain",
            }
        },
    }
    (root / "dataset.json").write_text(json.dumps(definition))
    (root / "records.jsonl").write_text(
        json.dumps({"record_id": "one", "asset_id": "attachment"}) + "\n"
    )
    (root / "attachment.txt").write_bytes(blob)
    (root / "attachment.txt").chmod(0o600)
    return root


def assert_modes(artifact, gid):
    for path in [artifact.root, *artifact.root.rglob("*")]:
        entry = path.stat()
        assert stat.S_IMODE(entry.st_mode) == (0o750 if path.is_dir() else 0o640)
        assert entry.st_gid == gid
        assert entry.st_uid == os.geteuid()


def test_local_release_uses_own_group_and_cache_hit_preserves_group(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("LIFEWORLD_DATASET_READER_GID", raising=False)
    src = source(tmp_path / "source")
    artifact = artifacts.publish_dataset(src, tmp_path / "published")
    original_lock = artifact.lock()
    original_groups = {
        str(path): path.stat().st_gid
        for path in [artifact.root, *artifact.root.rglob("*")]
    }
    assert_modes(artifact, os.getegid())
    artifact.root.chmod(0o700)
    for path in artifact.root.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)
    monkeypatch.setattr(
        artifacts, "_build", lambda *_: pytest.fail("cache rebuilt data")
    )
    monkeypatch.setattr(
        artifacts.os, "chown", lambda *_: pytest.fail("unset reader GID changed group")
    )
    repeated = artifacts.publish_dataset(src, tmp_path / "published")
    assert repeated.lock() == original_lock
    assert_modes(repeated, os.getegid())
    assert original_groups == {
        str(path): path.stat().st_gid
        for path in [repeated.root, *repeated.root.rglob("*")]
    }


@pytest.mark.skipif(
    os.geteuid() != 0,
    reason="dropping to the real Engine UID requires a root test process",
)
def test_nonroot_engine_reads_database_and_asset_for_new_and_reused_release(
    monkeypatch,
):
    monkeypatch.setenv("LIFEWORLD_DATASET_READER_GID", "65532")
    with tempfile.TemporaryDirectory(
        prefix="dataset-permissions-test-", dir="/tmp"
    ) as directory:
        work = Path(directory)
        work.chmod(0o755)
        src = source(work / "source")
        # Existing publication directories may belong to a local publisher's
        # group even when the new release itself uses the Engine reader group.
        namespace = work / "published" / "permission-fixture"
        namespace.mkdir(parents=True, mode=0o700)
        (work / "published").chmod(0o700)
        previous_umask = os.umask(0o077)
        try:
            artifact = artifacts.publish_dataset(src, work / "published")
        finally:
            os.umask(previous_umask)
        original_lock = artifact.lock()
        assert_modes(artifact, 65532)
        program = """
import json,sqlite3,sys
from pathlib import Path
root=Path(sys.argv[1]);manifest=json.loads((root/'artifact.json').read_text())
with sqlite3.connect((root/'data.sqlite').as_uri()+'?mode=ro&immutable=1',uri=True) as db:
    row=json.loads(db.execute('SELECT data FROM table_0').fetchone()[0])
asset=(root/manifest['assets']['attachment']['path']).read_text()
print(json.dumps({'record_id':row['record_id'],'asset':asset}))
"""

        def read_as_engine():
            completed = subprocess.run(
                [sys.executable, "-I", "-c", program, str(artifact.root)],
                cwd="/",
                user=65532,
                group=65532,
                extra_groups=[],
                capture_output=True,
                text=True,
                check=True,
            )
            assert json.loads(completed.stdout) == {
                "record_id": "one",
                "asset": "synthetic permission fixture attachment\n",
            }

        read_as_engine()
        # Simulate an existing release whose restrictive temporary permissions
        # and previous owning group must be corrected without rebuilding bytes.
        for path in [
            work / "published",
            namespace,
            artifact.root,
            *artifact.root.rglob("*"),
        ]:
            os.chown(path, -1, 0)
            path.chmod(0o700 if path.is_dir() else 0o600)
        monkeypatch.setattr(
            artifacts, "_build", lambda *_: pytest.fail("cache rebuilt data")
        )
        repeated = artifacts.publish_dataset(src, work / "published")
        assert repeated.lock() == original_lock
        assert_modes(repeated, 65532)
        read_as_engine()


def test_unauthorized_group_assignment_reports_owned_error(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_DATASET_READER_GID", str(os.getegid() + 1))
    src = source(tmp_path / "source")

    def denied(*_):
        raise PermissionError("test publisher cannot change group")

    monkeypatch.setattr(artifacts.os, "chown", denied)
    with pytest.raises(DatasetError, match="dataset_permission_denied") as error:
        artifacts.publish_dataset(src, tmp_path / "published")
    assert "LIFEWORLD_DATASET_READER_GID" in str(error.value)
    assert not (tmp_path / "published" / "permission-fixture" / "r1").exists()


@pytest.mark.parametrize("value", ["not-a-gid", "-1", "4294967295"])
def test_invalid_reader_group_is_rejected_before_publication(
    tmp_path, monkeypatch, value
):
    monkeypatch.setenv("LIFEWORLD_DATASET_READER_GID", value)
    with pytest.raises(DatasetError, match="invalid_reader_gid"):
        artifacts.publish_dataset(source(tmp_path / "source"), tmp_path / "published")
    assert not (tmp_path / "published").exists()
