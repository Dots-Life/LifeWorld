"""Slow storage must not block the gateway loop or lose admitted evidence."""

import asyncio
import json
import threading

import pytest

from lifeworld.model_service import dump
from lifeworld.model_service.io import DumpWriter


IDENTITY = {"trial": "slow-disk", "principal": "agent", "model": "local"}


@pytest.fixture
def writer():
    value = DumpWriter(capacity=4)
    yield value
    value.close()


def test_slow_fsync_leaves_event_loop_responsive_and_preserves_order(
    writer, tmp_path, monkeypatch
):
    dump.append_event(
        tmp_path, IDENTITY, "abc", "request", raw={}, route="/v1/messages"
    )
    entered = threading.Event()
    release = threading.Event()
    original = dump.os.fsync

    def slow_fsync(fd):
        entered.set()
        assert release.wait(3)
        original(fd)

    monkeypatch.setattr(dump.os, "fsync", slow_fsync)

    async def scenario():
        first = writer.submit(
            dump.append_event, tmp_path, IDENTITY, "abc", "provider_request"
        )
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            next_write = asyncio.create_task(
                writer.run(dump.append_event, tmp_path, IDENTITY, "abc", "stream")
            )
            await asyncio.sleep(0.01)
            assert not next_write.done()
            assert not first.done()
        finally:
            release.set()
        await next_write

    asyncio.run(scenario())
    path = dump.trial_directory(tmp_path, IDENTITY["trial"]) / "abc/events"
    assert [
        json.loads(row.read_text())["kind"] for row in sorted(path.glob("*.json"))
    ] == [
        "request",
        "provider_request",
        "stream",
    ]


def test_repeated_cancellation_waits_for_durability_before_terminal(writer):
    entered = threading.Event()
    release = threading.Event()
    records = []

    def slow_write():
        entered.set()
        assert release.wait(3)
        records.append("stream")

    async def request():
        try:
            await writer.run(slow_write)
        finally:
            await writer.run(records.append, "cancelled")

    async def scenario():
        task = asyncio.create_task(request())
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0.01)
                assert not task.done()
            assert records == []
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert records == ["stream", "cancelled"]

    asyncio.run(scenario())


def test_sync_callback_failure_is_observed_by_next_async_hook(writer):
    def fail():
        raise OSError("injected disk failure")

    async def scenario():
        failed = writer.submit(fail)
        with pytest.raises(RuntimeError, match="writer is faulted"):
            await writer.run(lambda: None)
        assert isinstance(failed.exception(), OSError)

    asyncio.run(scenario())


def test_admission_is_bounded_and_accepted_writes_finish():
    writer = DumpWriter(capacity=2)
    release = threading.Event()
    events = []

    def blocked():
        assert release.wait(3)
        events.append(1)

    try:
        first = writer.submit(blocked)
        second = writer.submit(events.append, 2)
        with pytest.raises(RuntimeError, match="writer is faulted") as error:
            writer.submit(events.append, 3)
        assert "capacity exhausted" in str(error.value.__cause__)
    finally:
        release.set()
        writer.close()
    first.result()
    second.result()
    assert events == [1, 2]


def test_native_sync_hook_snapshots_request_before_ordered_async_stream(
    writer, tmp_path, monkeypatch
):
    from lifeworld.model_service import callback

    monkeypatch.setattr(callback, "dump_writer", writer)
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    identity = {**IDENTITY, "request_id": "abc"}
    request = {"messages": [{"role": "user", "content": "original"}]}
    dump.append_event(
        tmp_path, IDENTITY, "abc", "request", raw=request, route="/v1/messages"
    )
    kwargs = {
        "litellm_params": {
            "metadata": {"user_api_key_metadata": {"lifeworld_dump": identity}}
        },
        "additional_args": {"complete_input_dict": request},
    }

    async def scenario():
        callback.model_dump.log_pre_api_call("local", [], kwargs)
        request["messages"][0]["content"] = "mutated"
        await callback._record_async(identity, "stream", event={"text": "reply"})

    asyncio.run(scenario())
    path = dump.trial_directory(tmp_path, IDENTITY["trial"]) / "abc/events"
    events = [json.loads(row.read_text()) for row in sorted(path.glob("*.json"))]
    assert [event["kind"] for event in events] == [
        "request",
        "provider_request",
        "stream",
    ]
    assert events[1]["request"]["messages"][0]["content"] == "original"


def test_log_pre_api_call_skips_no_upstream_llm_call_marker(
    writer, tmp_path, monkeypatch
):
    from litellm.constants import LITELLM_LOGGING_NO_UPSTREAM_LLM_CALL
    from lifeworld.model_service import callback

    monkeypatch.setattr(callback, "dump_writer", writer)
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    identity = {**IDENTITY, "request_id": "0000cafe"}
    dump.append_event(
        tmp_path,
        IDENTITY,
        "0000cafe",
        "request",
        raw={"messages": [{"role": "user", "content": "hi"}]},
        route="/v1/messages",
    )
    base_kwargs = {
        "litellm_params": {
            "metadata": {"user_api_key_metadata": {"lifeworld_dump": identity}}
        },
        "additional_args": {},
    }
    # Proxy-gate failures (499 disconnect / auth / rate-limit) carry the marker
    # and must not raise or fabricate a provider_request event.
    callback.model_dump.log_pre_api_call(
        "local", [], {**base_kwargs, LITELLM_LOGGING_NO_UPSTREAM_LLM_CALL: True}
    )
    path = dump.trial_directory(tmp_path, IDENTITY["trial"]) / "0000cafe/events"
    events = [json.loads(row.read_text()) for row in sorted(path.glob("*.json"))]
    assert [event["kind"] for event in events] == ["request"]

    # Real upstream provider calls without complete_input_dict must still fail closed.
    with pytest.raises(ValueError, match="provider adapter did not expose its effective request"):
        callback.model_dump.log_pre_api_call("local", [], base_kwargs)



def test_async_burst_applies_backpressure_without_faulting():
    writer = DumpWriter(capacity=6, workers=4)
    release = threading.Event()
    entered = threading.Event()
    records = []

    def write(number):
        entered.set()
        assert release.wait(3)
        records.append(number)

    async def scenario():
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(writer.run(write, n, ordering_key=str(n)))
                for n in range(100)
            ]
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                for _ in range(5):
                    await asyncio.sleep(0.002)
                    writer.check_health()
                assert not any(task.done() for task in tasks)
            finally:
                release.set()

    try:
        asyncio.run(scenario())
        assert sorted(records) == list(range(100))
    finally:
        release.set()
        writer.close()


def test_independent_requests_do_not_share_one_blocked_fifo():
    writer = DumpWriter(capacity=60, workers=4)
    entered = threading.Event()
    release = threading.Event()
    advanced = threading.Event()
    records = []

    def first():
        entered.set()
        assert release.wait(3)
        records.append(("a", 1))

    def other(n):
        records.append((str(n), 1))
        advanced.set()

    try:
        writer.submit(first, ordering_key="a")
        assert entered.wait(1)
        writer.submit(records.append, ("a", 2), ordering_key="a")
        writer.submit(records.append, ("a", 3), ordering_key="a")
        for n in range(8):
            writer.submit(other, n, ordering_key=str(n))
        assert advanced.wait(1), (
            "Independent requests must progress before a blocked request releases"
        )
    finally:
        release.set()
        writer.close()
    assert [number for key, number in records if key == "a"] == [1, 2, 3]
