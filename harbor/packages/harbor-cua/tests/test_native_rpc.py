"""Device frames remain owned through actual native protocol processing."""

import asyncio
import json

import pytest

from harbor_cua.native_rpc import NativeJsonRpc
from harbor_cua.native_rpc import NativeRequestRejected
from harbor_cua.opencode import OpenCodeServerSession
from harbor_cua.persistent_session import PersistentRuntimeSession


class FrameTransport:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.active = set()
        self.in_yield = None
        self.writes = []
        self.on_write = None
        self.retained = asyncio.Event()

    async def connect(self):
        pass

    async def read_messages(self):
        while (message := await self.messages.get()) is not None:
            self.in_yield = message
            try:
                yield message
            finally:
                self.in_yield = None

    async def retain_message(self, message, identity):
        assert message is self.in_yield
        self.active.add(identity)
        self.retained.set()
        return identity

    async def finish_message(self, handle):
        assert handle in self.active
        self.active.remove(handle)

    async def write(self, raw):
        value = json.loads(raw)
        self.writes.append(value)
        if self.on_write:
            await self.on_write(value)

    async def close(self):
        await self.messages.put(None)
        self.active.clear()


async def unsupported(*_args):
    raise AssertionError("no server request expected")


async def test_terminal_cancel_reconciles_only_its_original_late_rpc_response():
    transport = FrameTransport()
    sent = asyncio.Event()

    async def submitted(_):
        sent.set()

    transport.on_write = submitted
    rpc = NativeJsonRpc(transport, server_request=unsupported)
    await rpc.connect()
    request = asyncio.create_task(rpc.request("prompt", {"text": "original"}))
    await sent.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    original = transport.writes[0]["id"]
    await transport.messages.put(
        {"id": original, "result": {"native_message_id": "accepted"}}
    )
    await transport.messages.put({"method": "drained", "params": {}})
    assert (await asyncio.wait_for(rpc.event(), 1))["method"] == "drained"
    await rpc.finish_current()
    assert not rpc.observed_failure and not rpc.cancelled_requests
    assert len(transport.writes) == 1
    assert not transport.active
    await transport.messages.put({"id": original + 100, "result": {}})
    with pytest.raises(Exception, match="unexpected native response identity"):
        await asyncio.wait_for(rpc.event(), 1)
    assert rpc.observed_failure
    await rpc.close()


async def test_rejection_preserves_owned_protocol_details_for_startup_classification():
    transport = FrameTransport()
    details = {"code": -32000, "message": "gateway closed (1000): "}

    async def reject(request):
        await transport.messages.put({"id": request["id"], "error": details})

    transport.on_write = reject
    rpc = NativeJsonRpc(transport, server_request=unsupported)
    await rpc.connect()
    try:
        with pytest.raises(NativeRequestRejected) as caught:
            await rpc.request("connect", {})
        assert caught.value.details == details
        await rpc.finish_current()
    finally:
        await rpc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "harness,settled", [("opencode", False), ("opencode", True), ("dsh", False)]
)
async def test_opencode_token_burst_returns_consumed_leases_without_losing_business_event(
    harness,
    settled,
):
    class BoundedTransport(FrameTransport):
        peak = 0

        async def retain_message(self, message, identity):
            result = await super().retain_message(message, identity)
            self.peak = max(self.peak, len(self.active))
            if len(self.active) > 64:
                raise RuntimeError("native retained batch budget exceeded")
            return result

    transport = BoundedTransport()
    session = (
        OpenCodeServerSession(
            None, environment=None, argv=[], cwd="/tmp", model="fixture", user="user"
        )
        if harness == "opencode"
        else PersistentRuntimeSession(
            None, harness="dsh", environment=None, launch_file="/fixture"
        )
    )
    session.session_id = "main"
    session._turn_active = True
    session._delta_settled = {"message"} if settled else set()
    activity, drained = asyncio.Event(), asyncio.Event()
    session._delta_activity = activity.set
    observed = []

    async def notification(message, retain):
        result = await session._notification(message, retain)
        event = (
            message["params"]
            if harness == "opencode"
            else message["params"]["params"]["event"]
        )
        if event["type"] in {"message.part.delta", "assistant/chunk"}:
            observed.append(
                event["properties"]["delta"]
                if harness == "opencode"
                else event["data"]["text"]
            )
            if len(observed) == 2000:
                drained.set()
        return result

    rpc = NativeJsonRpc(
        transport, server_request=unsupported, notification=notification
    )
    await rpc.connect()
    try:
        business = {
            "method": "event",
            "params": {"type": "session.status", "properties": {}},
        }
        if harness == "dsh":
            business = {
                "method": "dsh/event",
                "params": {
                    "method": "session.event",
                    "params": {
                        "sessionId": "main",
                        "event": {"type": "turn/start", "data": {"turn": 1}},
                    },
                },
            }
        await transport.messages.put(business)
        for index in range(2000):
            message = {
                "method": "event",
                "params": {
                    "type": "message.part.delta",
                    "properties": {
                        "sessionID": "main",
                        "messageID": "message",
                        "delta": str(index),
                    },
                },
            }
            if harness == "dsh":
                message = {
                    "method": "dsh/event",
                    "params": {
                        "method": "session.event",
                        "params": {
                            "sessionId": "main",
                            "event": {
                                "type": "assistant/chunk",
                                "data": {"text": str(index)},
                            },
                        },
                    },
                }
            await transport.messages.put(message)
        await asyncio.wait_for(drained.wait(), 2)
        assert observed == [str(index) for index in range(2000)]
        assert activity.is_set() is (not settled and harness == "opencode")
        assert transport.peak <= 2
        assert rpc.events.qsize() == 1
        assert await rpc.event() == business
        assert transport.active, "unprocessed business output must remain owned"
        await rpc.finish_current()
        assert not transport.active
    finally:
        await rpc.close()


@pytest.mark.asyncio
async def test_fast_response_is_not_released_when_its_input_write_returns():
    transport = FrameTransport()
    rpc = NativeJsonRpc(transport, server_request=unsupported)

    async def respond(request):
        await transport.messages.put({"id": request["id"], "result": {"ok": True}})
        await transport.retained.wait()
        await asyncio.sleep(0)
        assert transport.active

    transport.on_write = respond
    await rpc.connect()
    assert await rpc.request("native-request", {}) == {"ok": True}
    assert transport.active, "the response has only just reached its caller"
    await rpc.finish_current()
    assert not transport.active
    await rpc.close()


@pytest.mark.asyncio
async def test_initial_input_handoff_precedes_waiting_for_the_native_response():
    transport = FrameTransport()
    rpc = NativeJsonRpc(transport, server_request=unsupported)
    handed_off = asyncio.Event()

    async def initial_input_sent():
        assert transport.writes[-1]["method"] == "turn/start"
        handed_off.set()

    transport.initial_input_sent = initial_input_sent
    await rpc.connect()
    request = asyncio.create_task(rpc.request("turn/start", {}, initial_input=True))
    await asyncio.wait_for(handed_off.wait(), timeout=1)
    assert not request.done()
    await transport.messages.put(
        {"id": transport.writes[-1]["id"], "result": {"ok": True}}
    )
    assert await request == {"ok": True}
    await rpc.close()


@pytest.mark.asyncio
async def test_terminal_frame_stays_owned_until_next_input_is_queued():
    transport = FrameTransport()
    rpc = NativeJsonRpc(transport, server_request=unsupported)
    await rpc.connect()
    await transport.messages.put({"method": "turn/completed", "params": {}})
    assert (await rpc.event())["method"] == "turn/completed"
    assert transport.active

    async def queued(_):
        assert transport.active

    transport.on_write = queued
    await rpc.send({"method": "turn/start", "params": {}})
    assert not transport.active
    await rpc.close()


@pytest.mark.asyncio
async def test_close_revokes_terminal_ownership_once_after_stopping_the_parser():
    transport = FrameTransport()
    rpc = NativeJsonRpc(transport, server_request=unsupported)
    await rpc.connect()
    await transport.messages.put({"method": "turn/completed", "params": {}})
    await rpc.event()
    assert transport.active
    await rpc.close()
    assert not transport.active and not rpc.leases and rpc.reader.done()
    await rpc.close()


@pytest.mark.asyncio
async def test_echo_receipt_has_ownership_after_normal_event_processing():
    transport = FrameTransport()
    release = None

    async def notification(_message, retain_echo):
        nonlocal release
        release = await retain_echo()

    rpc = NativeJsonRpc(
        transport, server_request=unsupported, notification=notification
    )
    await rpc.connect()
    await transport.messages.put({"method": "native-user-echo", "params": {}})
    await rpc.event()
    assert len(transport.active) == 2
    await rpc.finish_current()
    assert len(transport.active) == 1
    await release()
    assert not transport.active
    await rpc.close()


@pytest.mark.asyncio
async def test_question_retains_its_frame_through_native_response_queueing():
    transport = FrameTransport()
    answer_ready = asyncio.Event()
    answered = asyncio.Event()

    async def question(_method, _params):
        await answer_ready.wait()
        return {"answer": "approved"}

    async def queued(response):
        assert response["result"] == {"answer": "approved"} and transport.active
        answered.set()

    transport.on_write = queued
    rpc = NativeJsonRpc(transport, server_request=question)
    await rpc.connect()
    await transport.messages.put(
        {"id": "native-question", "method": "question", "params": {}}
    )
    await transport.retained.wait()
    assert transport.active
    answer_ready.set()
    await answered.wait()
    await asyncio.sleep(0)
    assert not transport.active
    await rpc.close()


@pytest.mark.asyncio
async def test_question_receipt_is_published_only_after_native_input_write():
    transport = FrameTransport()
    entered, release, recorded = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def answer(*_):
        return {"answers": {"date": {"answers": ["Friday"]}}}

    async def delayed_write(_):
        entered.set()
        await release.wait()

    async def response(request, written):
        assert release.is_set()
        assert written == transport.writes[-1]
        assert request["id"] == written["id"]
        recorded.set()

    transport.on_write = delayed_write
    rpc = NativeJsonRpc(transport, server_request=answer, server_response=response)
    await rpc.connect()
    await transport.messages.put({"id": 5, "method": "question", "params": {}})
    await entered.wait()
    assert not recorded.is_set()
    release.set()
    await recorded.wait()
    await rpc.close()


@pytest.mark.asyncio
async def test_failed_question_write_does_not_publish_receipt_or_send_a_second_reply():
    transport = FrameTransport()
    records = []

    async def answer(*_):
        return {"answer": "Friday"}

    async def failed_write(_):
        raise OSError("input delivery failed")

    async def record(*args):
        records.append(args)

    transport.on_write = failed_write
    rpc = NativeJsonRpc(transport, server_request=answer, server_response=record)
    await rpc.connect()
    await transport.messages.put({"id": 5, "method": "question", "params": {}})
    with pytest.raises(OSError, match="input delivery failed"):
        await rpc.event()
    assert not records and len(transport.writes) == 1
    await rpc.close()


def test_question_receipt_persistence_failure_keeps_evidence_owner(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from harbor.models.trial.outcome import EvidenceFaultError
    from harbor_cua.native_input_provenance import record_native_question_response

    session = SimpleNamespace(
        input_logs_dir=tmp_path,
        rpc=SimpleNamespace(transport=SimpleNamespace(input_receipt=lambda: None)),
    )

    def fail(_fd):
        raise OSError("disk full")

    monkeypatch.setattr("harbor_cua.native_input_provenance.os.fsync", fail)
    with pytest.raises(EvidenceFaultError, match="could not be persisted"):
        record_native_question_response(session, {"id": 3}, {"id": 3, "result": {}})


async def test_quiescence_wait_releases_previous_turn_and_adopts_the_next():
    """v3.6 I-22: the evaluated turn's frame must not stay leased during the
    quiescence wait; the next turn's frame moves to the conversation task."""
    from harbor_cua.codex_server import CodexAppServerSession
    from harbor_cua.native_conversation import _await_quiescence_or_event

    transport = FrameTransport()
    rpc = NativeJsonRpc(transport, server_request=unsupported)
    await rpc.connect()
    await transport.messages.put({"method": "turn/completed", "params": {}})
    await rpc.event()
    assert len(transport.active) == 1  # previous turn's frame, owned here

    leased_during_wait = []

    class Session:
        release_turn = CodexAppServerSession.release_turn
        adopt_turn = CodexAppServerSession.adopt_turn

        def __init__(self):
            self.rpc = rpc

        async def execute_turn(self, text, *, on_activity=None):
            assert text is None
            leased_during_wait.append(len(transport.active))
            await transport.messages.put({"method": "next", "params": {}})
            event = await self.rpc.event()
            on_activity()
            return event

    class Environment:
        async def fast_forward_idle_world(self):
            await asyncio.Event().wait()

    class Controller:
        def agent_turn_started(self):
            pass

        async def wait_for_event(self, record):
            await asyncio.Event().wait()

    try:
        result = await asyncio.wait_for(
            _await_quiescence_or_event(Session(), Environment(), Controller(), {}),
            1,
        )
        assert result["method"] == "next"
        assert leased_during_wait == [0]
        assert len(transport.active) == 1 and rpc.held.get(asyncio.current_task())
        await rpc.finish_current()
        assert not transport.active
    finally:
        await rpc.close()
