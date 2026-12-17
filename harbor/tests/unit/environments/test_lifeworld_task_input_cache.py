from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest

from harbor.environments.lifeworld import task_input_cache as cache
from harbor.environments.lifeworld.runtime_capabilities import (
    BUILD_MANIFEST_FILENAME,
    BUILD_MANIFEST_SCHEMA_ID,
    RuntimeCapabilityError,
    _case_inventory,
    _json_digest,
)
from harbor.models.trial.outcome import WorldEngineFaultError


def _source(tmp_path, monkeypatch):
    source = tmp_path / "published" / "task"
    source.mkdir(parents=True)
    (source / "payload").write_bytes(b"sealed payload")
    (source / BUILD_MANIFEST_FILENAME).write_text(
        json.dumps(
            {
                "schema_id": BUILD_MANIFEST_SCHEMA_ID,
                "bundle_digest": _json_digest(_case_inventory(source)),
            }
        )
    )
    monkeypatch.setenv("LIFEWORLD_TRIAL_SPOOL_ROOT", str(tmp_path / "local/trials"))
    return source


def test_concurrent_workers_copy_each_sealed_task_only_once(tmp_path, monkeypatch):
    source = _source(tmp_path, monkeypatch)
    original = cache.shutil.copytree
    copies = []

    def copy(*args, **kwargs):
        copies.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(cache.shutil, "copytree", copy)
    with ThreadPoolExecutor(12) as pool:
        snapshots = list(pool.map(lambda _: cache.local_task_root(source), range(36)))
    assert copies == [source]
    assert len(set(snapshots)) == 1
    local = snapshots[0]
    assert local.is_relative_to(tmp_path / "local/task-inputs")
    assert _case_inventory(local) == _case_inventory(source)
    assert not list(local.parent.parent.glob(".pending-*"))


def test_manifest_policy_change_cannot_reuse_previous_snapshot(tmp_path, monkeypatch):
    source = _source(tmp_path, monkeypatch)
    first = cache.local_task_root(source)
    path = source / BUILD_MANIFEST_FILENAME
    value = json.loads(path.read_text())
    value["policy_fixture"] = "changed"
    path.write_text(json.dumps(value))
    second = cache.local_task_root(source)
    assert second != first
    assert (second / BUILD_MANIFEST_FILENAME).read_bytes() == path.read_bytes()


def test_changed_source_during_copy_is_never_published(tmp_path, monkeypatch):
    source = _source(tmp_path, monkeypatch)
    original = cache.shutil.copytree

    def altered(source, destination, **kwargs):
        result = original(source, destination, **kwargs)
        (destination / "payload").write_bytes(b"changed")
        return result

    monkeypatch.setattr(cache.shutil, "copytree", altered)
    with pytest.raises(RuntimeCapabilityError, match="bundle_digest"):
        cache.local_task_root(source)
    root = tmp_path / "local/task-inputs"
    assert not [p for p in root.iterdir() if p.is_dir()]
    monkeypatch.setattr(cache.shutil, "copytree", original)
    assert (cache.local_task_root(source) / "payload").read_bytes() == b"sealed payload"


def test_interrupted_snapshot_is_rebuilt_under_its_owner_lock(tmp_path, monkeypatch):
    source = _source(tmp_path, monkeypatch)
    original = cache.shutil.copytree

    def fail(source, destination, **kwargs):
        destination.mkdir()
        (destination / "incomplete").write_bytes(b"partial")
        raise OSError("storage temporarily unavailable")

    monkeypatch.setattr(cache.shutil, "copytree", fail)
    with pytest.raises(WorldEngineFaultError) as captured:
        cache.local_task_root(source)
    assert captured.value.failure.code == "task_input_snapshot_failed"
    assert captured.value.failure.retryable
    root = tmp_path / "local/task-inputs"
    assert not [p for p in root.iterdir() if p.is_dir()]
    # Model a process dying before its finally block executed.
    key = next(root.glob(".lock-*")).name.removeprefix(".lock-")
    pending = root / (".pending-" + key)
    pending.mkdir(mode=0o700)
    (pending / "incomplete").write_bytes(b"partial")
    monkeypatch.setattr(cache.shutil, "copytree", original)
    local = cache.local_task_root(source)
    assert not pending.exists()
    assert (local / "payload").read_bytes() == b"sealed payload"


def test_symlink_source_entry_is_rejected(tmp_path, monkeypatch):
    source = _source(tmp_path, monkeypatch)
    outside = tmp_path / "private"
    outside.write_bytes(b"outside")
    (source / "link").symlink_to(outside)
    with pytest.raises(RuntimeCapabilityError, match="symlink"):
        cache.local_task_root(source)
    assert outside.read_bytes() == b"outside"


def test_corrupt_cached_manifest_is_not_silently_replaced(tmp_path, monkeypatch):
    source = _source(tmp_path, monkeypatch)
    local = cache.local_task_root(source)
    (local / BUILD_MANIFEST_FILENAME).write_text("{}")
    with pytest.raises(RuntimeCapabilityError, match="manifest changed"):
        cache.local_task_root(source)


def test_non_lifeworld_task_keeps_its_original_path(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_TRIAL_SPOOL_ROOT", str(tmp_path / "local/trials"))
    source = tmp_path / "ordinary"
    source.mkdir()
    assert cache.local_task_root(source) == source
    assert not (tmp_path / "local").exists()


def test_cache_reclamation_waits_for_all_trials_cleanup_and_retries(
    tmp_path, monkeypatch
):
    source = _source(tmp_path, monkeypatch)
    local = cache.local_task_root(source)
    database = tmp_path / "state.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE records(kind TEXT, id TEXT PRIMARY KEY, payload TEXT)")
        db.execute(
            "INSERT INTO records VALUES ('task_build', 'build', ?)",
            (json.dumps({"report": {"task_dir": str(source)}}),),
        )
        for identity, state, cleanup, retry in [
            ("done", "completed", False, False),
            ("running", "running", False, False),
            ("cleanup", "completed", True, False),
            ("retry", "failed", False, True),
        ]:
            db.execute(
                "INSERT INTO records VALUES ('preview', ?, ?)",
                (
                    identity,
                    json.dumps(
                        {
                            "task_build_id": "build",
                            "state": state,
                            "cleanup_pending": cleanup,
                            "infra_retry_pending": retry,
                        }
                    ),
                ),
            )
    root = tmp_path / "local/task-inputs"
    for identity in ["running", "cleanup", "retry"]:
        assert cache.reclaim_completed_task_inputs(str(database), root) == 0
        assert local.is_dir()
        with sqlite3.connect(database) as db:
            db.execute(
                "UPDATE records SET payload=? WHERE id=?",
                (
                    json.dumps(
                        {
                            "task_build_id": "build",
                            "state": "completed",
                            "cleanup_pending": False,
                            "infra_retry_pending": False,
                        }
                    ),
                    identity,
                ),
            )
    assert cache.reclaim_completed_task_inputs(str(database), root) == 1
    assert not local.exists()
    assert cache.reclaim_completed_task_inputs(str(database), root) == 0
    # A later attempt can take a fresh checked snapshot of the same source.
    assert cache.local_task_root(source) == local
    assert (local / "payload").read_bytes() == b"sealed payload"


