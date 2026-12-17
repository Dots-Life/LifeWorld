import hashlib
import io
import json
import logging
import random
import subprocess
import sys
import tarfile
import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from harbor.environments.lifeworld.engine_artifact_store import (
    EngineArtifactStore,
    artifact_root,
)
from harbor.environments.lifeworld.engine_runtime import (
    EngineRuntimeConfig,
    LifeWorldEngineRuntime,
    _TASK_ARTIFACT_INIT,
)
from harbor.environments.lifeworld.engine_task_artifact import prepare_task_artifact

MIB = 1024 * 1024


def _runtime(tmp_path, session="test", **overrides):
    root = tmp_path / "source"
    root.mkdir(exist_ok=True)
    # build_pod requires exactly one current environment projection.
    projection = root / "lifeworld-engine"
    projection.mkdir(exist_ok=True)
    (projection / "task.json").write_text(
        json.dumps({"schema_id": "lifeworld.task-package", "projection": "engine"})
    )
    app = projection / "apps/files"
    app.mkdir(parents=True, exist_ok=True)
    (app / "app.json").write_text(
        json.dumps({"schema_id": "lifeworld.app-package", "app_id": "files"})
    )
    return LifeWorldEngineRuntime(
        session_id=session,
        environment_dir=root,
        logger=logging.getLogger("test"),
        config=EngineRuntimeConfig.from_kwargs(
            {
                "engine_image": "engine:test",
                "engine_namespace": "tests",
                "engine_task_artifact_root": str(tmp_path / "store"),
                "engine_task_files": ["attachment.pdf", "lifeworld-engine"],
                "engine_env": {"LIFEWORLD_TASK_PACKAGE": "/task/lifeworld-engine"},
                "engine_app_interfaces": {"files": ["gui"]},
                "engine_gui_apps": ["files"],
                "engine_gui_hosts": {"files": "files.example.cn"},
                **overrides,
            }
        ),
    )






def _payload(root, size_mib):
    block = random.Random(42).randbytes(MIB)
    digest = hashlib.sha256()
    with (root / "attachment.pdf").open("wb") as output:
        for _ in range(size_mib):
            output.write(block)
            digest.update(block)
    return digest.hexdigest()


def _init(artifact, target, code=_TASK_ARTIFACT_INIT):
    return subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            str(artifact.path),
            str(target),
            artifact.sha256,
            str(artifact.compressed_bytes),
            str(artifact.uncompressed_bytes),
        ],
        capture_output=True,
        text=True,
        timeout=45,
    )




def test_four_concurrent_runs_publish_and_release_independent_files(tmp_path):
    runtime = _runtime(tmp_path)
    _payload(runtime.environment_dir, 4)
    runs = [_runtime(tmp_path, str(index)) for index in range(4)]
    barrier = threading.Barrier(4)

    def publish(index):
        run = runs[index]
        with run.task_artifact() as artifact:
            barrier.wait(timeout=30)
        return run, artifact

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(publish, range(4)))
    paths = [artifact.path for _, artifact in results]
    assert len(set(paths)) == 4
    assert len({p.stat().st_ino for p in paths}) == 4
    assert len({artifact.sha256 for _, artifact in results}) == 1
    for run, artifact in results[:-1]:
        run.artifact_store.release()
        assert not artifact.path.exists()
        assert paths[-1].exists()
    results[-1][0].artifact_store.release()
    assert not runtime.artifact_store.has_run()


def test_oversize_rejected_before_reading_payload(tmp_path, monkeypatch):
    (tmp_path / "file").write_bytes(b"larger than capacity")
    original = Path.open

    def guard(path, *args, **kwargs):
        if path == tmp_path / "file":
            pytest.fail("oversized contents were opened")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    with pytest.raises(ValueError, match="configured capacity"):
        with prepare_task_artifact(
            tmp_path, ["file"], maximum_bytes=4, staging_dir=tmp_path
        ):
            pytest.fail("oversized input accepted")


@pytest.mark.parametrize("kind", ["escape", "symlink", "duplicate"])
def test_invalid_selection_fails_before_archiving(tmp_path, kind):
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("private")
    selected, match = ["../outside.txt"], "escapes environment"
    if kind == "symlink":
        (tmp_path / "link").symlink_to(outside)
        selected = ["link"]
    elif kind == "duplicate":
        (tmp_path / "file").write_text("ok")
        selected, match = ["file", "file"], "more than once"
    with pytest.raises(ValueError, match=match):
        with prepare_task_artifact(
            tmp_path, selected, maximum_bytes=MIB, staging_dir=tmp_path
        ):
            pytest.fail("invalid selection accepted")


@pytest.mark.parametrize(
    "malformation", ["escape", "symlink", "size", "digest", "duplicate"]
)
def test_init_rejects_bad_artifact_without_extracting(tmp_path, malformation):
    target = tmp_path / "target"
    target.mkdir()
    source = tmp_path / "task.tar.gz"
    with tarfile.open(source, mode="w:gz") as archive:
        member = tarfile.TarInfo("valid.txt")
        member.size = 2
        archive.addfile(member, io.BytesIO(b"ok"))
        if malformation in {"escape", "symlink", "duplicate"}:
            member = tarfile.TarInfo(
                {
                    "escape": "../escaped.txt",
                    "symlink": "link",
                    "duplicate": "valid.txt",
                }[malformation]
            )
            if malformation == "symlink":
                member.type, member.linkname = tarfile.SYMTYPE, "../escaped.txt"
            archive.addfile(member)
    artifact = SimpleNamespace(
        path=source,
        compressed_bytes=source.stat().st_size,
        uncompressed_bytes=3 if malformation == "size" else 2,
        sha256="0" * 64
        if malformation == "digest"
        else hashlib.sha256(source.read_bytes()).hexdigest(),
    )
    result = _init(artifact, target)
    assert result.returncode != 0
    assert "Engine task artifact" in result.stderr
    assert list(target.iterdir()) == []


def test_existing_corrupt_run_file_is_not_replaced_or_reused(tmp_path):
    runtime = _runtime(tmp_path)
    (runtime.environment_dir / "attachment.pdf").write_bytes(b"payload")
    with runtime.task_artifact() as artifact:
        artifact.path.chmod(0o644)
        artifact.path.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="digest mismatch"):
        with runtime.task_artifact():
            pass
    assert artifact.path.read_bytes() == b"corrupt"


def test_recovery_removes_interrupted_staging_and_is_idempotent(tmp_path):
    runtime = _runtime(tmp_path)
    run = runtime.artifact_store.staging_directory(runtime.environment_dir)
    staging = run / ".prepare-interrupted"
    staging.mkdir()
    (staging / "task.tar.gz").write_bytes(b"partial")
    runtime.artifact_store.release()
    runtime.artifact_store.release()
    assert not run.exists()


def test_store_cannot_be_inside_source_or_public(tmp_path):
    store = EngineArtifactStore(tmp_path / "source" / "store", "tests", "one")
    with pytest.raises(ValueError, match="separate"):
        store.staging_directory(tmp_path / "source")
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    store = EngineArtifactStore(public, "tests", "one")
    with pytest.raises(ValueError, match="private"):
        store.staging_directory(tmp_path / "source")


@pytest.mark.parametrize("value", [None, "", "/", "relative", "/tmp/../store"])
def test_store_location_is_explicit_and_absolute(value):
    with pytest.raises(ValueError, match="engine_task_artifact_root"):
        artifact_root(value)


def test_legacy_secret_configuration_is_rejected():
    with pytest.raises(ValueError, match="unsupported"):
        EngineRuntimeConfig.from_kwargs({"engine_task_secret_max_bytes": 700000})




def test_interrupted_publication_has_a_recoverable_owner(tmp_path, monkeypatch):
    import os

    runtime = _runtime(tmp_path)
    (runtime.environment_dir / "attachment.pdf").write_bytes(b"payload")

    def fail_publish(source, target):
        raise OSError("publication interrupted")

    monkeypatch.setattr(os, "replace", fail_publish)
    with pytest.raises(OSError, match="publication interrupted"):
        with runtime.task_artifact():
            pass
    assert runtime.artifact_store.has_run()
    runtime.artifact_store.release()
    assert not runtime.artifact_store.has_run()


def test_compression_is_local_and_publication_never_renames_across_devices(
    tmp_path, monkeypatch
):
    import os

    runtime = _runtime(tmp_path)
    runtime.artifact_staging_dir = tmp_path / "local-staging"
    (runtime.environment_dir / "attachment.pdf").write_bytes(b"payload")
    original = os.replace
    observed = []

    def replace(source, target):
        source, target = Path(source), Path(target)
        assert source.parent == target.parent == runtime.artifact_store.run
        observed.append((source, target))
        return original(source, target)

    monkeypatch.setattr(os, "replace", replace)
    with runtime.task_artifact() as artifact:
        assert list(runtime.artifact_staging_dir.glob(".prepare-*/task.tar.gz"))
        assert not list(runtime.artifact_store.run.glob(".prepare-*"))
        assert artifact.path.is_file()
        assert artifact.path.stat().st_mode & 0o777 == 0o444
    assert observed
    assert not list(runtime.artifact_staging_dir.iterdir())
    assert not list(runtime.artifact_store.run.glob(".publish-*"))
    runtime.artifact_store.release()


def test_partial_shared_copy_never_publishes_a_task(tmp_path, monkeypatch):
    from harbor.environments.lifeworld import engine_artifact_store

    runtime = _runtime(tmp_path)
    runtime.artifact_staging_dir = tmp_path / "local-staging"
    (runtime.environment_dir / "attachment.pdf").write_bytes(b"payload")

    def fail(source, target, **kwargs):
        target.write(b"partial")
        raise OSError("shared publication failed")

    monkeypatch.setattr(engine_artifact_store.shutil, "copyfileobj", fail)
    with pytest.raises(OSError, match="shared publication failed"):
        with runtime.task_artifact():
            pass
    assert not list(runtime.artifact_store.run.iterdir())
    assert not list(runtime.artifact_staging_dir.iterdir())
    orphan = runtime.artifact_store.run / ".publish-interrupted"
    orphan.write_bytes(b"incomplete copy")
    runtime.artifact_store.release()
    assert not runtime.artifact_store.has_run()


