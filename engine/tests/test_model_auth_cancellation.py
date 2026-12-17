"""Authentication owns every published request until callbacks receive it."""

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from lifeworld.model_service import auth, dump, request_admission
from lifeworld.model_service.io import DumpWriter


IDENTITY = {"trial": "auth-cancellation", "principal": "agent", "model": "fixture"}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    writer = DumpWriter(capacity=3, workers=1)
    monkeypatch.setattr(auth, "identity_for_token", lambda *_: IDENTITY)
    monkeypatch.setattr(auth, "state_root", lambda: tmp_path)
    monkeypatch.setattr(auth, "dump_writer", writer)

    async def admit(*_):
        pass

    async def body():
        return {"model": "fixture", "messages": []}

    monkeypatch.setattr(request_admission, "admit_request", admit)
    request = SimpleNamespace(
        url=SimpleNamespace(path="/v1/messages"), method="POST", json=body, headers={}
    )
    yield writer, request, tmp_path
    writer.close()


def events(root):
    scope = dump.trial_directory(root, IDENTITY["trial"])
    paths = list(scope.glob("*/events"))
    assert len(paths) <= 1
    return (
        [json.loads(path.read_text()) for path in sorted(paths[0].glob("*.json"))]
        if paths
        else []
    )


@pytest.mark.parametrize(
    "path,method",
    [("/v1/models", "GET"), ("/models", "GET"), ("/v1/messages/count_tokens", "POST")],
)
def test_discovery_and_token_count_load_alias_without_inference_dump(
    runtime, monkeypatch, path, method
):
    from lifeworld.model_service import hotload

    _, request, root = runtime
    request.url.path, request.method = path, method
    loaded = []

    async def ensure(state, model):
        loaded.append((state, model))

    monkeypatch.setattr(hotload, "ensure_model", ensure)
    result = asyncio.run(auth.authenticate(request, "fixture-only"))
    assert loaded == [(root, IDENTITY["model"])]
    assert result.metadata == {}
    assert events(root) == []


def test_judge_controller_call_identity_is_bound_outside_provider_payload(
    runtime, monkeypatch
):
    _, request, root = runtime
    identity = {**IDENTITY, "principal": "judge"}
    monkeypatch.setattr(auth, "identity_for_token", lambda *_: identity)
    call_id = "40e547bc-b3df-4664-a3f3-ac8e61bda1b2"
    request.headers = {"x-lifeworld-judge-call-id": call_id}
    result = asyncio.run(auth.authenticate(request, "fixture-only"))
    rows = events(root)
    assert rows[0]["controller_call_id"] == call_id
    assert "controller_call_id" not in rows[0]["raw"]
    assert result.metadata["lifeworld_dump"]["request_id"] != call_id


@pytest.mark.parametrize(
    "principal, call_id, status",
    [
        ("agent", "40e547bc-b3df-4664-a3f3-ac8e61bda1b2", 403),
        ("judge", "not-an-owned-call", 400),
    ],
)
def test_judge_controller_call_identity_rejects_wrong_owner_or_malformed(
    runtime, monkeypatch, principal, call_id, status
):
    _, request, root = runtime
    monkeypatch.setattr(
        auth, "identity_for_token", lambda *_: {**IDENTITY, "principal": principal}
    )
    request.headers = {"x-lifeworld-judge-call-id": call_id}
    with pytest.raises(auth.HTTPException) as caught:
        asyncio.run(auth.authenticate(request, "fixture-only"))
    assert caught.value.status_code == status
    assert events(root) == []


@pytest.mark.parametrize("boundary", ["request", "admitted"])
def test_cancel_during_auth_publication_has_one_terminal(
    runtime, monkeypatch, boundary
):
    _, request, root = runtime
    entered = threading.Event()
    release = threading.Event()

    def append(*args, **kwargs):
        dump.append_event(*args, **kwargs)
        if args[3] == boundary:
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(auth, "append_event", append)

    async def scenario():
        task = asyncio.create_task(auth.authenticate(request, "fixture-only"))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0.01)
                assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    rows = events(root)
    assert [r["kind"] for r in rows] == (
        ["request", "cancelled"]
        if boundary == "request"
        else ["request", "admitted", "cancelled"]
    )
    assert rows[-1]["error"]["status_code"] == 499


def test_repeated_cancel_while_terminal_waits_for_writer_slot(runtime, monkeypatch):
    writer, request, root = runtime
    entered = threading.Event()
    release = threading.Event()

    def blocked():
        entered.set()
        assert release.wait(5)

    async def scenario():
        admission_entered = asyncio.Event()

        async def admit(*_):
            admission_entered.set()
            await asyncio.Future()

        monkeypatch.setattr(request_admission, "admit_request", admit)
        task = asyncio.create_task(auth.authenticate(request, "fixture-only"))
        await asyncio.wait_for(admission_entered.wait(), 3)
        busy = asyncio.create_task(writer.run(blocked))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            for _ in range(3):
                task.cancel()
                await asyncio.sleep(0.01)
                assert not task.done()
        finally:
            release.set()
            await busy
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()

    asyncio.run(scenario())
    assert [r["kind"] for r in events(root)] == ["request", "cancelled"]


def test_cancel_before_publication_does_not_invent_request(runtime):
    writer, request, root = runtime
    entered = threading.Event()
    release = threading.Event()

    def blocked():
        entered.set()
        assert release.wait(5)

    async def scenario():
        busy = asyncio.create_task(writer.run(blocked))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            task = asyncio.create_task(auth.authenticate(request, "fixture-only"))
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
            await busy

    asyncio.run(scenario())
    assert events(root) == []


@pytest.mark.parametrize("status", [499, 503])
def test_admission_http_failure_preserves_status_and_terminal(
    runtime, monkeypatch, status
):
    _, request, root = runtime

    async def admit(*_):
        raise auth.HTTPException(status, "fixture rejection")

    monkeypatch.setattr(request_admission, "admit_request", admit)

    async def scenario():
        with pytest.raises(auth.HTTPException) as caught:
            await auth.authenticate(request, "fixture-only")
        assert caught.value.status_code == status

    asyncio.run(scenario())
    rows = events(root)
    assert [r["kind"] for r in rows] == [
        "request",
        "cancelled" if status == 499 else "failure",
    ]
    assert rows[-1]["error"]["status_code"] == status


def test_success_hands_lifecycle_to_callbacks(runtime):
    _, request, root = runtime
    result = asyncio.run(auth.authenticate(request, "fixture-only"))
    assert result.metadata["lifeworld_dump"]["trial"] == IDENTITY["trial"]
    assert [r["kind"] for r in events(root)] == ["request", "admitted"]


def test_failed_original_write_is_not_replaced_by_terminal(runtime, monkeypatch):
    _, request, root = runtime

    def fail(*_, **__):
        raise OSError("fixture durable write failure")

    monkeypatch.setattr(auth, "append_event", fail)
    with pytest.raises(OSError, match="durable write failure"):
        asyncio.run(auth.authenticate(request, "fixture-only"))
    assert events(root) == []
