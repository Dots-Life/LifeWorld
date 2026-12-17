"""Compilation retains all selected publications, including World dependencies."""
from pathlib import Path
import json
import shutil

import pytest

from lifeworld.datasets.artifacts import publish_dataset, load_artifact
from lifeworld.datasets.schema import DatasetError
from lifeworld.plugins.preview_data import PreviewData
from tests.test_dataset_artifacts import source, table, row


def test_world_and_software_data_both_get_exact_runtime_bindings(tmp_path, monkeypatch):
    root = tmp_path / "public"
    shared = publish_dataset(source(tmp_path / "shared", {"people": table()}, {"people": [row()]}, dataset_id="shared"), root)
    private = publish_dataset(source(tmp_path / "private", {"people": table()}, {"people": [row("two")]}, dataset_id="private"), tmp_path / "samples")
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(root))
    monkeypatch.delenv("LIFEWORLD_DATASET_BINDINGS", raising=False)
    data = PreviewData(artifacts={private.dataset_id: private})
    locks = [shared.lock(), private.lock()]
    data.freeze_selected(locks, tmp_path / "output")
    assert set(data.bindings) == {shared.ref, private.ref}
    assert len(data.summary()["datasets"]) == 1  # sample summary still means author-supplied data
    shutil.rmtree(root)
    shutil.rmtree(private.root)
    for lock in locks:
        path = Path(data.bindings[lock["ref"]])
        assert path.is_relative_to(tmp_path / "output")
        assert load_artifact(path, lock["artifact_digest"]).lock() == lock


def test_changed_global_release_is_not_silently_accepted(tmp_path, monkeypatch):
    root = tmp_path / "public"
    artifact = publish_dataset(source(tmp_path / "input", {"people": table()}, {"people": [row()]}), root)
    lock = artifact.lock()
    manifest = artifact.root / "artifact.json"
    manifest.write_text(json.dumps(json.loads(manifest.read_text()), indent=2))
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(root))
    monkeypatch.delenv("LIFEWORLD_DATASET_BINDINGS", raising=False)
    with pytest.raises(DatasetError, match="artifact_digest_mismatch"):
        PreviewData().freeze_selected([lock], tmp_path / "output")


def test_cached_task_checks_snapshot_bytes_outside_task_bundle(tmp_path):
    import hashlib
    from lifeworld.plugins.packaging import directory_digest
    from lifeworld.plugins.task_submission import check_task_artifact

    artifact = publish_dataset(source(tmp_path / "input", {"people": table()}, {"people": [row()]}), tmp_path / "published")
    output = tmp_path / "build"
    data = PreviewData(artifacts={artifact.dataset_id: artifact})
    data.freeze_selected([artifact.lock()], output / "datasets")
    engine = output / "task/environment/lifeworld-engine"
    engine.mkdir(parents=True)
    (engine / "task.json").write_text(json.dumps({"data_plan": {"datasets": [artifact.lock()]}}))
    lock = {"task_digest": directory_digest(output / "task")}
    (output / "artifact.lock.json").write_text(json.dumps(lock))
    expected = "sha256:" + hashlib.sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest()
    bindings = {ref: {"controller_path": path} for ref, path in data.bindings.items()}
    (output / "report.json").write_text(json.dumps({"environment_kwargs": {"engine_dataset_bindings": bindings}}))
    assert check_task_artifact(output, expected)["status"] == "verified"
    database = Path(data.bindings[artifact.ref]) / "data.sqlite"
    raw = database.read_bytes()
    database.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(DatasetError, match="database_digest_mismatch"):
        check_task_artifact(output, expected)
