"""Readers must never discover a request before its first record is complete."""

import json
import hashlib
import errno
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lifeworld.model_service import dump


IDENTITY = {"trial": "publication", "principal": "agent", "model": "model"}


@pytest.fixture
def state(tmp_path):
    dump.register_identity(tmp_path, **IDENTITY)
    return tmp_path


def start_request(state):
    dump.append_event(
        state,
        IDENTITY,
        "abc",
        "request",
        raw={"message": "original"},
        route="/v1/messages",
    )


def test_reader_during_first_file_creation_sees_only_published_requests(
    state, monkeypatch
):
    created = threading.Event()
    release = threading.Event()
    original = os.open
    directory = dump.trial_directory(state, IDENTITY["trial"]) / "abc"

    def pause_after_create(path, flags, *args, **kwargs):
        descriptor = original(path, flags, *args, **kwargs)
        if flags & os.O_CREAT and Path(path).parent == directory / "events":
            created.set()
            assert release.wait(5)
        return descriptor

    monkeypatch.setattr(dump.os, "open", pause_after_create)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(start_request, state)
        try:
            assert created.wait(2)
            assert list(dump.iter_calls(state, IDENTITY["trial"])) == []
            assert dump.usage_summary(state, IDENTITY["trial"])["requests"] == 0
        finally:
            release.set()
        pending.result(timeout=5)
    (call,) = dump.iter_calls(state, IDENTITY["trial"])
    assert call["raw"] == {"message": "original"}
    assert call["state"] == "pending"
    assert dump.usage_summary(state, IDENTITY["trial"])["requests"] == 1


def test_failed_first_write_is_never_published(state, monkeypatch):
    def fail_sync(descriptor):
        raise OSError("injected storage failure")

    monkeypatch.setattr(dump.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="injected storage failure"):
        start_request(state)
    assert list(dump.iter_calls(state, IDENTITY["trial"])) == []
    assert not list(
        (dump.trial_directory(state, IDENTITY["trial"]) / "abc/events").iterdir()
    )


def test_later_event_cannot_create_a_journal_and_request_cannot_overwrite(state):
    with pytest.raises(FileNotFoundError):
        dump.append_event(state, IDENTITY, "abc", "provider_request", request={})
    start_request(state)
    with pytest.raises(FileExistsError):
        start_request(state)
    dump.append_event(state, IDENTITY, "abc", "provider_request", request={})
    (call,) = dump.iter_calls(state, IDENTITY["trial"])
    assert [event["kind"] for event in call["events"]] == [
        "request",
        "provider_request",
    ]


@pytest.mark.parametrize("content", ["", '{"kind":"provider_request"}\n', "broken\n"])
def test_invalid_published_evidence_still_fails(state, content):
    path = dump.trial_directory(state, IDENTITY["trial"]) / "abc/events/00000000.json"
    path.parent.mkdir(parents=True)
    path.write_text(content)
    dump.write_json(
        path.parent.parent / "head.json",
        {
            "event_count": 1,
            "tail_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        },
    )
    with pytest.raises((ValueError, json.JSONDecodeError)):
        dump.usage_summary(state, IDENTITY["trial"])


def test_short_writes_and_reads_are_completed_without_losing_evidence(
    state, monkeypatch
):
    start_request(state)
    write = dump.os.write
    read = dump.os.pread
    monkeypatch.setattr(dump.os, "write", lambda fd, data: write(fd, data[:17]))
    monkeypatch.setattr(
        dump.os, "pread", lambda fd, n, offset: read(fd, min(n, 13), offset)
    )
    dump.append_event(state, IDENTITY, "abc", "stream", event="中文" * 2000)
    (call,) = dump.iter_calls(state, IDENTITY["trial"])
    assert call["events"][-1]["event"] == "中文" * 2000


def test_corrupted_write_is_not_acknowledged_or_silently_skipped(state, monkeypatch):
    start_request(state)
    original = dump.os.write

    def corrupt(fd, data):
        return original(fd, b"\0" + data[1:])

    monkeypatch.setattr(dump.os, "write", corrupt)
    with pytest.raises(OSError, match="readback"):
        dump.append_event(state, IDENTITY, "abc", "stream", event="next")
    (call,) = dump.iter_calls(state, IDENTITY["trial"])
    assert [event["kind"] for event in call["events"]] == ["request"]


def test_large_later_write_never_opens_published_evidence_for_mutation(
    state, monkeypatch
):
    start_request(state)
    original = os.open

    def reject_mutation(path, flags, *args, **kwargs):
        if Path(path).suffix == ".json" and flags & (os.O_WRONLY | os.O_RDWR):
            raise AssertionError("published evidence must be immutable")
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(dump.os, "open", reject_mutation)
    payload = "字" * 1_000_000
    dump.append_event(
        state, IDENTITY, "abc", "provider_request", request={"content": payload}
    )
    (call,) = dump.iter_calls(state, IDENTITY["trial"])
    assert call["provider_attempts"][0]["request"]["content"] == payload


def test_reader_during_later_write_observes_only_complete_events(state, monkeypatch):
    start_request(state)
    entered, release = threading.Event(), threading.Event()
    original = os.fsync

    def pause(fd):
        entered.set()
        assert release.wait(5)
        original(fd)

    monkeypatch.setattr(dump.os, "fsync", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(dump.append_event, state, IDENTITY, "abc", "success")
        try:
            assert entered.wait(2)
            (call,) = dump.iter_calls(state, IDENTITY["trial"])
            assert call["state"] == "pending"
            assert len(call["events"]) == 1
        finally:
            release.set()
        pending.result(timeout=5)
    assert next(dump.iter_calls(state, IDENTITY["trial"]))["state"] == "success"


def test_missing_event_and_concurrent_writer_fail_closed(state):
    start_request(state)
    directory = dump.trial_directory(state, IDENTITY["trial"]) / "abc/events"
    (directory / ".writing").mkdir()
    with pytest.raises(FileExistsError):
        dump.append_event(state, IDENTITY, "abc", "success")
    (directory / ".writing").rmdir()
    dump.append_event(state, IDENTITY, "abc", "provider_request")
    dump.append_event(state, IDENTITY, "abc", "success")
    (directory / "00000001.json").unlink()
    with pytest.raises(ValueError, match="contiguous"):
        list(dump.iter_calls(state, IDENTITY["trial"]))


def test_reader_uses_committed_prefix_while_new_event_files_appear(state, monkeypatch):
    start_request(state)
    original = Path.read_bytes
    directory = dump.trial_directory(state, IDENTITY["trial"]) / "abc/events"
    published = False

    def publish_during_read(path):
        nonlocal published
        if path == directory / "00000000.json" and not published:
            published = True
            dump.append_event(state, IDENTITY, "abc", "success")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", publish_during_read)
    (first,) = dump.iter_calls(state, IDENTITY["trial"])
    assert first["state"] == "pending"
    assert len(first["events"]) == 1
    (second,) = dump.iter_calls(state, IDENTITY["trial"])
    assert second["state"] == "success"
    assert len(second["events"]) == 2


def test_uncommitted_tail_is_invisible_and_damaged_commit_is_rejected(state):
    start_request(state)
    directory = dump.trial_directory(state, IDENTITY["trial"]) / "abc/events"
    (directory / "00000001.json").write_text("unpublished partial bytes")
    assert len(next(dump.iter_calls(state, IDENTITY["trial"]))["events"]) == 1
    head = json.loads((directory.parent / "head.json").read_text())
    head["tail_sha256"] = "0" * 64
    dump.write_json(directory.parent / "head.json", head)
    with pytest.raises(ValueError, match="digest mismatch"):
        list(dump.iter_calls(state, IDENTITY["trial"]))


@pytest.mark.parametrize("code", [errno.ESTALE, errno.EIO])
def test_commit_reopens_retired_handles_with_a_finite_limit(state, monkeypatch, code):
    start_request(state)
    original = Path.read_bytes
    failures = 0

    def stale(path):
        nonlocal failures
        if path.name == "head.json" and failures < 3:
            failures += 1
            raise OSError(code, "retired open handle")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", stale)
    monkeypatch.setattr(dump.time, "sleep", lambda _: None)
    assert next(dump.iter_calls(state, IDENTITY["trial"]))["state"] == "pending"
    assert failures == 3

    def permanent(path):
        nonlocal failures
        failures += 1
        raise OSError(code, "persistent retired handle")

    failures = 0
    monkeypatch.setattr(Path, "read_bytes", permanent)
    with pytest.raises(OSError):
        dump._read_head(dump.trial_directory(state, IDENTITY["trial"]) / "abc/events")
    assert failures == 8
