"""Keep accounting bounded even when a long trial repeats large prompts."""

import json
import hashlib
import tracemalloc
from unittest.mock import patch

import pytest

from lifeworld.model_service import dump


IDENTITY = {"trial": "long-trial", "principal": "agent", "model": "model"}
USAGE = dict(
    input_tokens=2, cache_read_tokens=3, cache_creation_tokens=0, output_tokens=5
)


def request(root, number, *, payload="", terminal=True):
    request_id = f"{number:032x}"
    dump.append_event(
        root,
        IDENTITY,
        request_id,
        "request",
        raw={"text": payload},
        route="/v1/messages",
    )
    dump.append_event(
        root, IDENTITY, request_id, "provider_request", request={"text": payload}
    )
    if terminal:
        dump.append_event(
            root, IDENTITY, request_id, "success", usage=USAGE, cost_usd=0.5
        )
    return dump.trial_directory(root, IDENTITY["trial"]) / request_id / "events"


@pytest.fixture
def state(tmp_path):
    dump.register_identity(tmp_path, **IDENTITY)
    return tmp_path


def test_usage_cache_invalidates_append_replacement_and_scope(state):
    path = request(state, 1, terminal=False)
    with patch.object(dump, "_read_call", wraps=dump._read_call) as reader:
        assert dump.usage_summary(state, IDENTITY["trial"])["unknown_requests"] == 1
        dump.usage_summary(state, IDENTITY["trial"])
        assert reader.call_count == 1
        dump.append_event(state, IDENTITY, path.parent.name, "success", usage=USAGE)
        assert dump.usage_summary(state, IDENTITY["trial"])["output_tokens"] == 5
        assert reader.call_count == 2
        terminal = path / "00000002.json"
        replacement = terminal.with_suffix(".new")
        replacement.write_text(
            terminal.read_text().replace('"output_tokens": 5', '"output_tokens": 7')
        )
        replacement.replace(terminal)
        dump.write_json(
            path.parent / "head.json",
            {
                "event_count": 3,
                "tail_sha256": hashlib.sha256(terminal.read_bytes()).hexdigest(),
            },
        )
        assert dump.usage_summary(state, IDENTITY["trial"])["output_tokens"] == 7
        assert reader.call_count == 3
    dump.write_json(path.parent.parent / "scope.json", {"trial": "wrong"})
    with pytest.raises(ValueError, match="scope"):
        dump.usage_summary(state, IDENTITY["trial"])


def test_requests_are_read_lazily_and_keep_raw_evidence(state):
    request(state, 1, payload="original")
    second = request(state, 2)
    (second / "00000000.json").write_text("corrupt\n")
    calls = dump.iter_calls(state, IDENTITY["trial"])
    first = next(calls)
    assert first["raw"] == {"text": "original"}
    assert first["provider_attempts"][0]["request"] == {"text": "original"}
    with pytest.raises(json.JSONDecodeError):
        next(calls)


def test_repeated_blob_is_verified_once_per_request_and_rechecked_next_read(
    state, monkeypatch
):
    import gzip
    from lifeworld.model_service import blobs

    payload = "screenshot" * 10000
    path = request(state, 1, payload=payload)
    decompressed = []
    original = blobs.gzip.decompress

    def decompress(data):
        decompressed.append(len(data))
        return original(data)

    monkeypatch.setattr(blobs.gzip, "decompress", decompress)
    call = next(dump.iter_calls(state, IDENTITY["trial"]))
    assert call["raw"]["text"] == payload
    assert call["raw"]["text"] is call["provider_attempts"][0]["request"]["text"]
    assert len(decompressed) == 1
    next(dump.iter_calls(state, IDENTITY["trial"]))
    assert len(decompressed) == 2
    blob = (
        path.parents[1]
        / "blobs"
        / (hashlib.sha256(payload.encode()).hexdigest() + ".gz")
    )
    blob.write_bytes(gzip.compress(b"changed"))
    with pytest.raises(ValueError, match="digest mismatch"):
        next(dump.iter_calls(state, IDENTITY["trial"]))


def test_live_accounting_does_not_reparse_large_committed_prefix(state, monkeypatch):
    path = request(state, 1, payload="x" * 512_000, terminal=False)
    reads = []
    original = type(path).read_bytes

    def read_bytes(file):
        if file.parent == path:
            reads.append(file.name)
        return original(file)

    monkeypatch.setattr(type(path), "read_bytes", read_bytes)
    assert dump.usage_summary(state, IDENTITY["trial"])["unknown_requests"] == 1
    assert reads == ["00000000.json", "00000001.json"]
    for index in range(3):
        dump.append_event(
            state, IDENTITY, path.parent.name, "stream", event=f"chunk-{index}"
        )
        dump.usage_summary(state, IDENTITY["trial"])
    assert reads.count("00000000.json") == 1
    assert reads.count("00000001.json") == 1
    dump.append_event(state, IDENTITY, path.parent.name, "success", usage=USAGE)
    assert dump.usage_summary(state, IDENTITY["trial"])["output_tokens"] == 5
    (call,) = dump.iter_calls(state, IDENTITY["trial"])
    assert call["raw"] == {"text": "x" * 512_000}
    assert call["provider_attempts"][0]["request"] == {"text": "x" * 512_000}
    assert reads.count("00000000.json") == 2


def test_accounting_cache_never_retains_large_prompts(state):
    for number in range(20):
        request(state, number, payload="x" * 512_000)
    dump._compact_usage.cache_clear()
    tracemalloc.start()
    try:
        summary = dump.usage_summary(state, IDENTITY["trial"])
        retained, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert summary["requests"] == 20
    assert summary["output_tokens"] == 100
    assert summary["cost_usd"] == 10
    assert summary["usage_complete"]
    assert retained < 1_000_000
    assert peak < 5_000_000


def test_missing_provider_evidence_is_not_complete_accounting(state):
    dump.append_event(state, IDENTITY, "a", "request", raw={}, route="/v1/messages")
    dump.append_event(state, IDENTITY, "a", "success", usage=USAGE)
    summary = dump.usage_summary(state, IDENTITY["trial"])
    assert summary["output_tokens"] == 5
    assert summary["usage_complete"] is False


def test_specific_delivery_error_survives_late_framework_aggregation(state):
    path = request(state, 1, terminal=False)
    diagnosis = {"category": "upstream_premature_eof", "stage": "protocol"}
    dump.append_event(
        state,
        IDENTITY,
        path.parent.name,
        "stream_closed",
        delivery="failed",
        terminal=False,
        error=diagnosis,
    )
    dump.append_event(state, IDENTITY, path.parent.name, "success", usage=USAGE)
    dump.append_event(
        state,
        IDENTITY,
        path.parent.name,
        "failure",
        error={"type": "ValueError", "category": None},
    )
    (call,) = dump.iter_calls(state, IDENTITY["trial"])
    assert call["state"] == "failure" and call["error"] == diagnosis
    assert call["usage"] is None


def test_rejected_provider_attempts_remain_unknown_usage_after_recovery(state):
    path = request(state, 1, terminal=False)
    dump.append_event(
        state,
        IDENTITY,
        path.parent.name,
        "provider_response_closed",
        delivery="rejected",
        terminal=False,
        error={"category": "upstream_premature_eof"},
    )
    dump.append_event(
        state,
        IDENTITY,
        path.parent.name,
        "provider_response_closed",
        delivery="admitted",
        terminal=True,
        error=None,
    )
    dump.append_event(
        state,
        IDENTITY,
        path.parent.name,
        "stream_closed",
        delivery="complete",
        terminal=True,
        usage=USAGE,
    )
    (call,) = dump.iter_calls(state, IDENTITY["trial"])
    assert call["state"] == "success"
    summary = dump.usage_summary(state, IDENTITY["trial"])
    assert summary["provider_attempts"] == 2
    assert summary["unmeasured_provider_attempts"] == 1
    assert summary["usage_complete"] is False
