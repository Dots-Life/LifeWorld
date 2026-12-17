import json
from pathlib import Path

from lifeworld.model_service.checkpoint import publish_running_trial
from lifeworld.model_service.dump import (
    append_event,
    register_identity,
    trial_directory,
)
from harbor.content_development.running_checkpoint import recover_checkpoint


def test_active_model_and_participant_files_survive_without_replaying_world(tmp_path):
    local, cold, gateway = tmp_path / "trials", tmp_path / "cold", tmp_path / "gateway"
    source = local / "preview-one"
    source.mkdir(parents=True)
    row = {"id": "preview-one", "state": "running", "trial_dir": str(source)}
    identity = {"trial": row["id"], "principal": "agent", "model": "fixture"}
    register_identity(gateway, **identity)
    append_event(gateway, identity, "aaa", "request", raw={"input": "x" * 17000})
    participant = gateway / "participants/one"
    (participant / "sessions/session").mkdir(parents=True)
    (participant / "scope.json").write_text(json.dumps({"trial": row["id"]}))
    (participant / "sessions/session/native.jsonl").write_bytes(
        b'{"event":"running"}\n'
    )
    first = publish_running_trial(row, local, cold, [gateway])
    assert first["new_bytes"] and not first["errors"]
    second = publish_running_trial(row, local, cold, [gateway])
    assert second["new_bytes"] == 0
    append_event(gateway, identity, "aaa", "success", response={"text": "ok"})
    third = publish_running_trial(row, local, cold, [gateway])
    assert 0 < third["new_bytes"] < first["new_bytes"]
    restored = recover_checkpoint(row, str(source), cold)
    path = Path(restored["trial_dir"]) / "model-evidence/gateway"
    scope = path / "dump" / trial_directory(gateway, row["id"]).name
    assert json.loads((scope / "aaa/head.json").read_text())["event_count"] == 2
    assert len(list((scope / "blobs").glob("*.gz"))) == 1
    assert (
        path / "participants/one/sessions/session/native.jsonl"
    ).read_bytes() == b'{"event":"running"}\n'
    assert restored["artifact_checkpoint_incomplete"]
    assert not (source / "result.json").exists()


def test_foreign_model_identity_is_recorded_and_not_copied(tmp_path):
    local, cold, gateway = tmp_path / "trials", tmp_path / "cold", tmp_path / "gateway"
    source = local / "preview-one"
    source.mkdir(parents=True)
    row = {"id": "preview-one", "state": "running", "trial_dir": str(source)}
    register_identity(gateway, trial=row["id"], principal="agent", model="fixture")
    (trial_directory(gateway, row["id"]) / "scope.json").write_text(
        '{"trial":"foreign"}'
    )
    report = publish_running_trial(row, local, cold, [gateway])
    assert report["errors"] and report["file_count"] == 0


def test_model_snapshot_cursor_progresses_beyond_first_window_with_participant(
    tmp_path, monkeypatch
):
    from lifeworld.model_service import checkpoint

    monkeypatch.setattr(checkpoint, "SNAPSHOT_FILES", 2)
    local, cold, gateway = tmp_path / "trials", tmp_path / "cold", tmp_path / "gateway"
    source = local / "preview-one"
    source.mkdir(parents=True)
    row = {"id": "preview-one", "state": "running", "trial_dir": str(source)}
    identity = {"trial": row["id"], "principal": "agent", "model": "fixture"}
    register_identity(gateway, **identity)
    for request in ("aaa", "bbb", "ccc"):
        append_event(gateway, identity, request, "request", raw={"input": "task"})
    participant = gateway / "participants/one"
    participant.mkdir(parents=True)
    (participant / "scope.json").write_text(json.dumps({"trial": row["id"]}))
    index, errors = checkpoint.participant_index([gateway])
    assert not errors
    for _ in range(8):
        report = checkpoint.publish_running_trial(
            row, local, cold, [gateway], participants=index[row["id"]]
        )
        assert not report["errors"]
    restored = recover_checkpoint(row, str(source), cold)
    path = Path(restored["trial_dir"]) / "model-evidence/gateway"
    scope = path / "dump" / trial_directory(gateway, row["id"]).name
    assert len(list(scope.glob("*/head.json"))) == 3
    assert (path / "participants/one/scope.json").exists()


def test_shared_chunk_copy_does_not_hold_model_callback_lock(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from harbor.content_development import running_checkpoint

    local, cold, gateway = tmp_path / "trials", tmp_path / "cold", tmp_path / "gateway"
    source = local / "preview-one"
    source.mkdir(parents=True)
    row = {"id": "preview-one", "state": "running", "trial_dir": str(source)}
    identity = {"trial": row["id"], "principal": "agent", "model": "fixture"}
    register_identity(gateway, **identity)
    append_event(gateway, identity, "aaa", "request", raw={"input": "task"})
    blocked, release = threading.Event(), threading.Event()
    original = running_checkpoint._blob

    def delayed(root, data):
        blocked.set()
        assert release.wait(5)
        return original(root, data)

    monkeypatch.setattr(running_checkpoint, "_blob", delayed)
    with ThreadPoolExecutor(2) as pool:
        publish = pool.submit(publish_running_trial, row, local, cold, [gateway])
        try:
            assert blocked.wait(3)
            callback = pool.submit(
                append_event,
                gateway,
                identity,
                "aaa",
                "success",
                response={"text": "ok"},
            )
            callback.result(timeout=1)
        finally:
            release.set()
        assert not publish.result(timeout=5)["errors"]


def test_closed_participant_compressed_archive_is_included_in_running_cut(tmp_path):
    from lifeworld.model_service.spool import archive_participant

    local, cold, gateway = tmp_path / "trials", tmp_path / "cold", tmp_path / "gateway"
    source = local / "preview-one"
    source.mkdir(parents=True)
    row = {"id": "preview-one", "state": "running", "trial_dir": str(source)}
    participant = gateway / "participants/owner"
    participant.mkdir(parents=True)
    (participant / "scope.json").write_text(json.dumps({"trial": row["id"]}))
    (participant / "closed.json").write_text('{"closed":true}')
    archive_participant(gateway, "owner", gateway / "sealed")
    assert not participant.exists()
    report = publish_running_trial(row, local, cold, [gateway])
    assert not report["errors"]
    restored = recover_checkpoint(row, str(source), cold)
    root = Path(restored["trial_dir"]) / "model-evidence/gateway"
    index = json.loads((root / "participant-archives/owner.json").read_text())
    assert (root / "participant-archives" / index["archive"]).is_file()


def test_committed_files_do_not_consume_next_capture_window(tmp_path, monkeypatch):
    from lifeworld.model_service import checkpoint

    monkeypatch.setattr(checkpoint, "SNAPSHOT_FILES", 2)
    local, cold, gateway = tmp_path / "trials", tmp_path / "cold", tmp_path / "gateway"
    source = local / "preview-one"
    source.mkdir(parents=True)
    row = {"id": "preview-one", "state": "running", "trial_dir": str(source)}
    identity = {"trial": row["id"], "principal": "agent", "model": "fixture"}
    register_identity(gateway, **identity)
    for request in ("aaa", "bbb", "ccc", "ddd"):
        append_event(gateway, identity, request, "request", raw={"input": "task"})
    counts = []
    for _ in range(6):
        report = checkpoint.publish_running_trial(row, local, cold, [gateway])
        counts.append(report["capture_status"]["model_snapshot_files"])
    assert counts[:4] == [2, 2, 2, 2]
    assert counts[-1] == 0
    restored = recover_checkpoint(row, str(source), cold)
    root = Path(restored["trial_dir"]) / "model-evidence/gateway"
    assert len(list(root.glob("dump/*/*/head.json"))) == 4
