"""Native child ownership races, including the redacted R183 protocol sequence."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harbor_cua.codex_server import CodexAppServerSession
from harbor_cua.native_rpc import NativeProtocolError


class Transport:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.leases = set()
        self.writes = []
        self.on_write = None
        self.closed = False

    async def connect(self):
        pass

    async def read_messages(self):
        while (event := await self.messages.get()) is not None:
            yield event

    async def retain_message(self, event, identity):
        self.leases.add(identity)
        return identity

    async def finish_message(self, identity):
        self.leases.remove(identity)

    async def write(self, value):
        request = json.loads(value)
        self.writes.append(request)
        if self.on_write is not None:
            await self.on_write(request)

    async def close(self, **kwargs):
        self.closed = True
        self.leases.clear()
        await self.messages.put(None)


def session():
    transport = Transport()
    value = CodexAppServerSession(
        transport,
        environment=SimpleNamespace(),
        model="fixture",
        provider="fixture",
        cwd="/tmp",
    )
    value.session_id = "root"
    value.owned_threads.add(value.session_id)
    return value, transport


def spawn(
    item="spawn",
    *,
    parent="root",
    turn="root-turn",
    done=False,
    receivers=(),
    status=None,
):
    return {
        "method": "item/completed" if done else "item/started",
        "params": {
            "threadId": parent,
            "turnId": turn,
            "item": {
                "id": item,
                "type": "collabAgentToolCall",
                "tool": "spawnAgent",
                "status": status or ("completed" if done else "inProgress"),
                "senderThreadId": parent,
                "receiverThreadIds": list(receivers),
            },
        },
    }


def event(method="thread/status/changed", thread="child", **params):
    return {"method": method, "params": {"threadId": thread, **params}}


async def notify(value, message):
    return await value._notification(message, AsyncMock(return_value=AsyncMock()))


@pytest.mark.asyncio
async def test_real_redacted_r183_spawn_receipt_admits_earlier_child_notifications():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/codex_child_spawn_r183.json").read_text()
    )
    value, _ = session()
    value.session_id = fixture["root_thread"]
    value.owned_threads = {value.session_id}
    value.turn_id = "root-turn"
    value.initial_echo = ("root-input", "Root task")
    try:
        for row in fixture["events"]:
            consumed = await notify(value, row["event"])
            if row["line"] in {243, 244}:
                assert consumed is True
                assert fixture["child_thread"] not in value.owned_threads
            if row["line"] == 245:
                assert fixture["child_thread"] in value.owned_threads
                assert not value.thread_ownership.pending
        assert value.owned_threads == {fixture["root_thread"], fixture["child_thread"]}
        assert value.turn_id == "root-turn"
        assert value.initial_echo == ("root-input", "Root task")
        assert not value.completed_turns and not value._turn_has_final_text
        assert all(
            row["event"]["method"] != "thread/started" for row in fixture["events"]
        )
        by_line = {row["line"]: row["event"] for row in fixture["events"]}
        assert by_line[245]["emittedAtMs"] - by_line[243]["emittedAtMs"] == 30
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_child_echo_done_and_completion_cannot_modify_root_boundaries():
    value, _ = session()
    value.initial_echo = ("root-input", "Root task")
    value.turn_id = "root-turn"
    value.owned_turns.add("root-turn")
    value.inbox = SimpleNamespace(
        pending={"root-input": object()},
        observe_echo=Mock(),
        close=Mock(),
        final_result_ends_episode=True,
    )
    try:
        await notify(value, spawn())
        await notify(
            value,
            event(
                "item/completed",
                item={
                    "type": "userMessage",
                    "id": "child-user",
                    "clientId": "root-input",
                    "content": [{"type": "text", "text": "Changed child input"}],
                },
            ),
        )
        await notify(value, spawn(done=True, receivers=["child"]))
        await notify(value, event("turn/started", turn={"id": "child-turn"}))
        await notify(
            value,
            event(
                "item/completed",
                turnId="child-turn",
                item={
                    "type": "agentMessage",
                    "id": "child-final",
                    "phase": "final_answer",
                    "text": "[DONE]",
                },
            ),
        )
        await notify(
            value,
            event("turn/completed", turn={"id": "child-turn", "status": "completed"}),
        )
        assert value.initial_echo == ("root-input", "Root task")
        assert value.turn_id == "root-turn"
        assert value.owned_turns == {"root-turn"}
        assert not value.completed_turns and not value._turn_has_final_text
        value.inbox.observe_echo.assert_not_called()
        value.inbox.close.assert_not_called()
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_parallel_spawns_resolve_only_their_explicit_receivers():
    value, _ = session()
    try:
        await notify(value, spawn("a"))
        await notify(value, spawn("b"))
        await notify(value, event(thread="child-a"))
        await notify(value, event(thread="child-b"))
        await notify(value, spawn("b", done=True, receivers=["child-b"]))
        assert value.owned_threads == {"root", "child-b"}
        assert len(value.thread_ownership.pending) == 1
        await notify(value, spawn("a", done=True, receivers=["child-a"]))
        await notify(value, spawn("a", done=True, receivers=["child-a"]))
        assert value.owned_threads == {"root", "child-a", "child-b"}
        assert not value.thread_ownership.pending
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_nested_early_child_spawns_keep_turn_and_error_order():
    value, _ = session()
    try:
        await notify(value, spawn("parent-spawn"))
        await notify(value, event("turn/started", turn={"id": "child-turn"}))
        await notify(value, spawn("nested", parent="child", turn="child-turn"))
        await notify(
            value, event("turn/started", thread="grandchild", turn={"id": "grand-turn"})
        )
        await notify(
            value,
            spawn(
                "nested",
                parent="child",
                turn="child-turn",
                done=True,
                receivers=["grandchild"],
            ),
        )
        await notify(
            value,
            event(
                "error",
                thread="grandchild",
                turnId="grand-turn",
                willRetry=True,
                error={"message": "retryable upstream error"},
            ),
        )
        await notify(value, spawn("parent-spawn", done=True, receivers=["child"]))
        assert value.owned_threads == {"root", "child", "grandchild"}
        assert value.thread_ownership.parents["grandchild"] == "child"
        assert not value.thread_ownership.pending
        observed = value.failure_observer.turns["grandchild", "grand-turn"]
        assert len(observed["errors"]) == 1
        assert value.failure_observer.last_unmatched_error_at is None
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_failed_spawn_without_receiver_does_not_admit_later_notifications():
    value, _ = session()
    await notify(value, spawn())
    await notify(value, spawn(done=True, status="failed", receivers=[]))
    assert value.owned_threads == {"root"}
    with pytest.raises(NativeProtocolError, match="another thread"):
        await notify(value, event())
    await value.close()


@pytest.mark.asyncio
async def test_failed_spawn_can_identify_a_created_child_without_hiding_its_error():
    value, _ = session()
    await notify(value, spawn())
    await notify(value, event("turn/started", turn={"id": "child-turn"}))
    failed = event(
        "error",
        turnId="child-turn",
        willRetry=False,
        error={"message": "child upstream request failed"},
    )
    await notify(value, failed)
    await notify(value, spawn(done=True, status="failed", receivers=["child"]))
    assert value.owned_threads == {"root", "child"}
    assert value.failure_observer.failure(failed)["errors"][0]["error"] == {
        "message": "child upstream request failed"
    }
    assert not value.thread_ownership.pending
    await value.close()


@pytest.mark.asyncio
async def test_conflicting_receipt_cannot_grant_a_partial_receiver_list():
    value, _ = session()
    await notify(value, spawn())
    with pytest.raises(NativeProtocolError, match="conflicts with its parent"):
        await notify(value, spawn(done=True, receivers=["unrelated", "root"]))
    assert value.owned_threads == {"root"}
    assert not value.thread_ownership.spawn_owners
    await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal", ["spawn_failure", "parent_completion", "unrelated_error"]
)
async def test_unproven_notifications_are_rejected_when_spawn_window_ends(terminal):
    value, transport = session()
    await notify(value, spawn())
    await notify(
        value,
        event(
            "error",
            turnId="unowned-turn",
            willRetry=False,
            error={"message": "unrelated error"},
        ),
    )
    end = (
        event(
            "turn/completed",
            thread="root",
            turn={"id": "root-turn", "status": "failed"},
        )
        if terminal == "parent_completion"
        else spawn(done=True, status="failed", receivers=[])
        if terminal == "spawn_failure"
        else spawn(done=True, receivers=["different-child"])
    )
    with pytest.raises(NativeProtocolError, match="remain unowned"):
        await notify(value, end)
    with pytest.raises(NativeProtocolError, match="closed with unowned"):
        await value.close()
    assert transport.closed and not value.thread_ownership.pending


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        "sender",
        "turn",
        "no_start",
        "root_receiver",
        "duplicate_receiver",
        "changed_receipt",
        "late_after_turn",
    ],
)
async def test_spawn_receipt_requires_consistent_owned_parent_and_call(bad):
    value, _ = session()
    if bad != "no_start":
        await notify(value, spawn())
    receipt = spawn(done=True, receivers=["child"])
    if bad == "sender":
        receipt["params"]["item"]["senderThreadId"] = "foreign"
    if bad == "turn":
        receipt["params"]["turnId"] = "another-turn"
    if bad == "root_receiver":
        receipt["params"]["item"]["receiverThreadIds"] = ["root"]
    if bad == "duplicate_receiver":
        receipt["params"]["item"]["receiverThreadIds"] = ["child", "child"]
    if bad == "changed_receipt":
        await notify(value, receipt)
        receipt = spawn(done=True, receivers=["different-child"])
    if bad == "late_after_turn":
        await notify(
            value,
            event(
                "turn/completed",
                thread="root",
                turn={"id": "root-turn", "status": "failed"},
            ),
        )
    with pytest.raises(NativeProtocolError):
        await notify(value, receipt)
    await value.close()


@pytest.mark.asyncio
async def test_explicit_parent_and_spawn_parent_cannot_conflict():
    value, _ = session()
    await notify(
        value,
        {
            "method": "thread/started",
            "params": {"thread": {"id": "child", "parentThreadId": "root"}},
        },
    )
    await notify(
        value,
        {
            "method": "thread/started",
            "params": {"thread": {"id": "parent-b", "parentThreadId": "root"}},
        },
    )
    await notify(value, spawn(parent="parent-b", turn="b-turn"))
    with pytest.raises(NativeProtocolError, match="conflicting parents"):
        await notify(
            value,
            spawn(parent="parent-b", turn="b-turn", done=True, receivers=["child"]),
        )
    await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["events", "bytes", "threads", "spawns"])
async def test_unowned_buffers_and_inflight_spawns_are_bounded(limit):
    value, _ = session()
    await notify(value, spawn())
    if limit == "events":
        value.thread_ownership.MAX_PENDING_EVENTS = 1
    if limit == "bytes":
        value.thread_ownership.MAX_PENDING_BYTES = 1
    if limit == "threads":
        value.thread_ownership.MAX_PENDING_THREADS = 1
    if limit == "spawns":
        value.thread_ownership.MAX_PENDING_SPAWNS = 1
    if limit in {"events", "threads"}:
        await notify(value, event())
    with pytest.raises(NativeProtocolError, match="limit exceeded"):
        await notify(
            value, spawn("another") if limit == "spawns" else event(thread="other")
        )
    if value.thread_ownership.pending:
        with pytest.raises(NativeProtocolError, match="closed with unowned"):
            await value.close()
    else:
        await value.close()


@pytest.mark.asyncio
async def test_expiry_surfaces_without_another_frame_and_cleanup_releases_transport():
    value, transport = session()
    value.thread_ownership.PENDING_SECONDS = 0.01
    await value.rpc.connect()
    await transport.messages.put(spawn())
    await transport.messages.put(event())
    assert (await asyncio.wait_for(value.rpc.event(), 1))["method"] == "item/started"
    with pytest.raises(NativeProtocolError, match="timed out"):
        await asyncio.wait_for(value.rpc.event(), 1)
    assert value.rpc.observed_failure
    with pytest.raises(NativeProtocolError, match="timed out"):
        await value.close()
    assert transport.closed and not transport.leases and value.rpc.shutdown_complete


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_close_reports_unowned_buffer_after_closing_native_transport(force):
    value, transport = session()
    await notify(value, spawn())
    await notify(value, event())
    timer = value._thread_notification_timer
    with pytest.raises(NativeProtocolError, match="closed with unowned"):
        await value.close(force=force)
    assert timer.cancelled() and transport.closed
    assert not value.thread_ownership.pending


@pytest.mark.asyncio
async def test_rpc_reader_does_not_wait_for_its_own_response_to_claim_child():
    value, transport = session()

    async def respond(request):
        for message in [
            spawn(),
            event(),
            spawn(done=True, receivers=["child"]),
            {"id": request["id"], "result": {"ok": True}},
        ]:
            await transport.messages.put(message)

    transport.on_write = respond
    await value.rpc.connect()
    try:
        assert await asyncio.wait_for(value.rpc.request("fixture/probe", {}), 1) == {
            "ok": True
        }
        assert [row["method"] for row in transport.writes] == ["fixture/probe"]
        assert value.owned_threads == {"root", "child"}
        assert not value.thread_ownership.pending
    finally:
        await value.close()
    assert not transport.leases
