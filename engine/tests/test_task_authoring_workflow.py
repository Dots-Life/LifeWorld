import json
import zipfile
from pathlib import Path

import pytest

from lifeworld.plugins.compiler import compile_package, export_package
from lifeworld.plugins.manifest import load_manifest
from lifeworld.plugins.packaging import PackageBuildError, directory_digest
from lifeworld.plugins.task_submission import (
    check_task_artifact,
)
from lifeworld.task_package.run_spec import validate_run_spec

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "auto", "name": None},
        {"mode": "manual", "name": "\n"},
        {"mode": "agent"},
    ],
)
def test_execution_requires_explicit_mode_and_safe_name(change):
    with pytest.raises(ValueError):
        validate_run_spec({"execution": change, "software": []})


def test_software_export_does_not_invent_a_task_and_rejects_embedded_tasks(tmp_path):
    path = tmp_path / "living-notes.zip"
    export_package("living-notes", path, kind="app", version="1.0.0")
    source = tmp_path / "source"
    with zipfile.ZipFile(path) as archive:
        assert not any("development/" in name for name in archive.namelist())
        archive.extractall(source)
    report = compile_package(source, tmp_path / "build")
    assert report["stage"] == "package" and report["task_dir"] is None
    (source / "development").mkdir()
    with pytest.raises(PackageBuildError, match="standalone Task"):
        load_manifest(source)


def test_changed_saved_assembly_cannot_be_started(tmp_path):
    root = tmp_path / "build"
    (root / "task").mkdir(parents=True)
    engine = root / "task/environment/lifeworld-engine"
    engine.mkdir(parents=True)
    (engine / "task.json").write_text('{"data_plan":{"datasets":[]}}')
    (root / "report.json").write_text(
        json.dumps({"environment_kwargs": {"engine_dataset_bindings": {}}})
    )
    import hashlib

    lock = {"task_digest": directory_digest(root / "task")}
    (root / "artifact.lock.json").write_text(json.dumps(lock))
    digest = (
        "sha256:"
        + hashlib.sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest()
    )
    assert check_task_artifact(root, digest)["status"] == "verified"
    (engine / "task.json").write_text('{"altered":true}')
    with pytest.raises(PackageBuildError, match="reassemble"):
        check_task_artifact(root, digest)


@pytest.mark.parametrize(
    "member", ["nested/../task.json", "/absolute/task.json", "nested\\task.json"]
)
def test_archive_paths_cannot_have_different_extraction_meanings(tmp_path, member):
    from lifeworld.plugins.packaging import unpack_source
    from lifeworld.plugins.task_submission import unpack_task

    source = tmp_path / "ambiguous.zip"
    with zipfile.ZipFile(source, "w") as z:
        z.writestr(member, "{}")
    for unpack in [unpack_task, unpack_source]:
        with pytest.raises(PackageBuildError):
            unpack(source, tmp_path / unpack.__name__)
