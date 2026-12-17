import json
from pathlib import Path

import pytest

from lifeworld.model_service import dump, spool

IDENTITY = {"trial": "spool", "principal": "agent", "model": "model"}


def prepare(root):
    dump.register_identity(root, **IDENTITY)
    dump.append_event(
        root,
        IDENTITY,
        "abc",
        "request",
        raw={"image": "X" * 100000},
        route="/v1/messages",
    )
    for n in range(9):
        dump.append_event(root, IDENTITY, "abc", "stream", data=str(n))
    return dump.trial_directory(root, "spool") / "abc" / "events"


def test_archive_preserves_bytes_late_callbacks_and_local_accounting(
    tmp_path, monkeypatch
):
    root = tmp_path / "local"
    events = prepare(root)
    before = list(dump.iter_calls(root, "spool"))
    assert (
        spool.archive_request(
            events, tmp_path / "archive", quiet_seconds=0, batch_events=6
        )
        > 0
    )
    assert list(dump.iter_calls(root, "spool")) == before
    dump.append_event(
        root,
        IDENTITY,
        "abc",
        "success",
        usage={
            "input_tokens": 3,
            "output_tokens": 2,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        },
    )
    before = list(dump.iter_calls(root, "spool"))
    spool.archive_request(events, tmp_path / "archive", quiet_seconds=0)
    assert list(dump.iter_calls(root, "spool")) == before
    original = Path.read_bytes

    def local_only(path):
        assert path.suffix != ".gz", "accounting must never read shared archive bytes"
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", local_only)
    assert dump.usage_summary(root, "spool")["requests"] == 1
    assert not list(events.glob("*.json"))


def test_failed_archive_does_not_reclaim_local_evidence(tmp_path, monkeypatch):
    root = tmp_path / "local"
    events = prepare(root)
    original = dump._publish_event

    def fail(path, data, **kwargs):
        if path.suffix == ".gz":
            raise OSError("archive unavailable")
        return original(path, data, **kwargs)

    monkeypatch.setattr(dump, "_publish_event", fail)
    with pytest.raises(OSError):
        spool.archive_request(events, tmp_path / "archive", quiet_seconds=0)
    assert len(list(events.glob("*.json"))) == 10
    assert len(list(dump.iter_calls(root, "spool"))[0]["events"]) == 10


def test_restart_after_index_publication_reclaims_only_committed_prefix(
    tmp_path, monkeypatch
):
    events = prepare(tmp_path / "local")
    original = Path.unlink

    def fail(path, *args, **kwargs):
        if path.name == "00000000.json":
            raise OSError("crash after index commit")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail)
        with pytest.raises(OSError):
            spool.archive_request(events, tmp_path / "archive", quiet_seconds=0)
    assert spool.archive_request(events, tmp_path / "archive", quiet_seconds=0) == 0
    assert len(list(dump.iter_calls(tmp_path / "local", "spool"))[0]["events"]) == 10
    assert not list(events.glob("*.json"))


def test_corrupt_archive_fails_forensics(tmp_path):
    events = prepare(tmp_path / "local")
    spool.archive_request(events, tmp_path / "archive", quiet_seconds=0)
    segment = spool.segments(events)[0]
    (events.parent / "segments" / segment["archive"]).write_bytes(b"bad")
    with pytest.raises(ValueError, match="digest mismatch"):
        list(dump.iter_calls(tmp_path / "local", "spool"))


def test_closed_participant_archive_exports_complete_scoped_evidence(tmp_path):
    from lifeworld.model_service.participants import export_participant_evidence

    root = tmp_path / "local"
    owner = "a" * 64
    source = root / "participants" / owner
    (source / "sessions" / "session").mkdir(parents=True)
    (source / "turns").mkdir()
    (source / "scope.json").write_text(json.dumps(IDENTITY))
    (source / "turns" / "turn.json").write_text('{"status":"completed"}')
    (source / "sessions" / "session" / "identity.json").write_text("{}")
    (source / "sessions" / "session" / "native.jsonl").write_bytes(
        b'{"message":"complete"}\n' * 1000
    )
    (source / "secret-config.json").write_text("not exportable")
    (source / "closed.json").write_text("{}")
    before = tmp_path / "before"
    export_participant_evidence(root, "spool", before)
    spool.archive_participant(root, owner, tmp_path / "archive")
    assert not source.exists()
    after = tmp_path / "after"
    export_participant_evidence(root, "spool", after)
    for path in before.rglob("*"):
        if path.is_file():
            assert path.read_bytes() == (after / path.relative_to(before)).read_bytes()
    assert not list(after.rglob("secret-config.json"))
    spool.archive_participant(root, owner, tmp_path / "archive")


def test_cold_publication_preserves_forensics_and_late_callback(tmp_path):
    from lifeworld.model_service.archive import archive_trial_models

    root = tmp_path / "lifeworld.gateway"
    events = prepare(root)
    before = list(dump.iter_calls(root, "spool"))
    spool.archive_request(events, root / "sealed", quiet_seconds=0)
    archive_trial_models(root, tmp_path / "cold", "spool")
    assert list(dump.iter_calls(root, "spool")) == before
    blobs = list(dump.trial_directory(root, "spool").glob("blobs/*.gz"))
    assert blobs and all(path.is_symlink() for path in blobs)
    dump.append_event(
        root, IDENTITY, "abc", "success", response={"text": "late" * 10000}
    )
    after = list(dump.iter_calls(root, "spool"))
    archive_trial_models(root, tmp_path / "cold", "spool")
    assert list(dump.iter_calls(root, "spool")) == after
    manifests = list((tmp_path / "cold").glob("*/manifests/*.json"))
    assert len(json.loads(manifests[0].read_bytes())["files"]) > len(blobs)


def test_blob_dedup_and_corruption_are_detected(tmp_path):
    from lifeworld.model_service.blobs import encode_event, decode_event

    event = {"raw": {"image": "image data" * 10000}}
    a = encode_event(tmp_path, event)
    b = encode_event(tmp_path, event)
    assert len(list((tmp_path / "blobs").iterdir())) == 1
    assert decode_event(tmp_path, a) == event
    next((tmp_path / "blobs").iterdir()).write_bytes(b"broken")
    with pytest.raises(OSError):
        decode_event(tmp_path, b)


def test_cold_network_copy_does_not_lock_model_writer(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from harbor.content_development import trial_archive
    from lifeworld.model_service.archive import archive_trial_models

    root = tmp_path / "lifeworld.gateway"
    events = prepare(root)
    spool.archive_request(events, root / "sealed", quiet_seconds=0)
    copying, release = Event(), Event()
    original = trial_archive.copy_verified

    def slow_copy(source, destination):
        copying.set()
        assert release.wait(5)
        return original(source, destination)

    monkeypatch.setattr(trial_archive, "copy_verified", slow_copy)
    with ThreadPoolExecutor(2) as pool:
        archival = pool.submit(archive_trial_models, root, tmp_path / "cold", "spool")
        assert copying.wait(5)
        try:
            write = pool.submit(dump.append_event, root, IDENTITY, "abc", "success")
            write.result(timeout=1)
        finally:
            release.set()
        archival.result(timeout=5)
    assert not (dump.trial_directory(root, "spool") / ".cold-archive.json").exists()
    assert list(dump.iter_calls(root, "spool"))[0]["events"][-1]["kind"] == "success"
