"""Concurrent user sources share a native worker and keep every accepted input."""

import importlib.util
import asyncio
from pathlib import Path
import sys
import threading
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor_cua.openhands import OpenHandsConversationSession
from harbor_cua.native_rpc import NativeProtocolError


@pytest.fixture
def client_module(monkeypatch):
    source = (
        Path(__file__).parents[4]
        / "packages/harbor-cua/src/harbor_cua/openhands_sdk_client.py"
    )
    spec = importlib.util.spec_from_file_location("openhands_admission_fixture", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    response = ModuleType("openhands.sdk.conversation.response_utils")
    response.get_agent_final_response = lambda events: "Answer to " + ", ".join(events)
    monkeypatch.setitem(sys.modules, response.__name__, response)
    module.emitted = []
    monkeypatch.setattr(module, "emit", module.emitted.append)
    return module


def conversation_fixture(client):
    class Conversation:
        def __init__(self):
            self.state = SimpleNamespace(
                events=[], execution_status=SimpleNamespace(value="idle")
            )
            self.started = threading.Event()
            self.finish = threading.Event()
            self.runs = 0

        def send_message(self, text, sender):
            self.state.events.append(text)
            client.inputs[sender] = "event-" + sender
            if self.state.execution_status.value == "finished":
                self.state.execution_status.value = "idle"

        def run(self):
            self.runs += 1
            self.started.set()
            assert self.finish.wait(5)
            self.state.execution_status.value = "finished"

    conversation = Conversation()
    client.conversation = conversation
    return conversation


def test_phase_reply_joins_async_recovery_without_a_second_worker(client_module):
    client = client_module.Client()
    conversation = conversation_fixture(client)
    first = client.submit({"text": "async answer", "sender": "async"})
    assert conversation.started.wait(5)
    worker = client.worker
    second = client.submit({"text": "phase reply", "sender": "phase"})
    assert client.worker is worker
    conversation.finish.set()
    worker.join(5)
    assert not worker.is_alive()
    assert conversation.runs == 1
    assert first == {"input_id": "event-async"}
    assert second == {"input_id": "event-phase"}
    assert client_module.emitted == [
        {
            "method": "conversation/completed",
            "params": {
                "input_id": "event-async",
                "input_ids": ["event-async", "event-phase"],
                "status": "finished",
                "message": "Answer to async answer, phase reply",
            },
        }
    ]
    with pytest.raises(RuntimeError, match="submitted twice"):
        client.submit({"text": "duplicate", "sender": "phase"})


def test_input_at_sdk_return_boundary_is_not_lost(client_module):
    client = client_module.Client()
    conversation = conversation_fixture(client)
    returned = threading.Event()
    release = threading.Event()

    def run():
        conversation.runs += 1
        conversation.state.execution_status.value = "finished"
        if conversation.runs == 1:
            returned.set()
            assert release.wait(5)

    conversation.run = run
    client.submit({"text": "first", "sender": "one"})
    assert returned.wait(5)
    # This reproduces send_message winning admission after SDK run finishes,
    # but before the client has sealed its completion.
    client.submit({"text": "late", "sender": "two"})
    release.set()
    client.worker.join(5)
    assert not client.worker.is_alive()
    assert conversation.runs == 2
    assert client_module.emitted[0]["params"]["input_ids"] == [
        "event-one",
        "event-two",
    ]
    assert client_module.emitted[0]["params"]["message"] == "Answer to first, late"


@pytest.mark.asyncio
async def test_controller_keeps_prior_completion_and_concurrent_phase_reply():
    session = OpenHandsConversationSession(None, parameters={})
    session.accepted_inputs["async-event"] = "async-sender"

    async def request(method, params, **_):
        assert method == "user"
        await session._notification(
            {
                "method": "event",
                "params": {
                    "event": {
                        "kind": "MessageEvent",
                        "source": "user",
                        "id": "phase-event",
                        "sender": params["sender"],
                        "llm_message": {
                            "content": [{"type": "text", "text": params["text"]}]
                        },
                    }
                },
            },
            AsyncMock(),
        )
        return {"input_id": "phase-event"}

    def completed(identity, text):
        return {
            "method": "conversation/completed",
            "params": {
                "input_id": identity,
                "input_ids": [identity],
                "status": "finished",
                "message": text,
            },
        }

    session.rpc = SimpleNamespace(
        request=AsyncMock(side_effect=request),
        event=AsyncMock(
            side_effect=[
                completed("async-event", "First delivery"),
                completed("phase-event", "Second delivery"),
            ]
        ),
    )
    session.inbox = SimpleNamespace(
        pending={}, active=asyncio.Event(), finish_turn=AsyncMock(return_value=True)
    )
    first = await session.execute_turn("Phase reply")
    assert session.has_pending_native_inputs
    session.inbox.finish_turn.assert_not_awaited()
    second = await session.execute_turn(None)
    assert (first.message, second.message) == ("First delivery", "Second delivery")
    assert session.rpc.request.await_count == 1
    assert session.accepted_inputs == {}
    assert session.input_echoes == {}
    session.inbox.finish_turn.assert_awaited_once()


@pytest.mark.asyncio
async def test_unsubmitted_echo_cannot_claim_completion_ownership():
    session = OpenHandsConversationSession(None, parameters={})
    with pytest.raises(NativeProtocolError, match="unsubmitted"):
        await session._notification(
            {
                "method": "event",
                "params": {
                    "event": {
                        "kind": "MessageEvent",
                        "source": "user",
                        "sender": "unknown",
                        "id": "forged-event",
                        "llm_message": {"content": [{"type": "text", "text": "hello"}]},
                    }
                },
            },
            AsyncMock(),
        )
    assert session.accepted_inputs == {}


@pytest.mark.asyncio
async def test_queued_terminal_ends_episode_even_with_already_accepted_reply(tmp_path):
    from harbor_cua.explicit_turn import ExplicitTurnProtocol
    from harbor_cua.native_conversation import NativeTurnResult, run_native_conversation

    class Session:
        session_id = "session"
        has_pending_native_inputs = False
        calls = []

        async def execute_turn(self, text, *, on_activity=None):
            self.calls.append(text)
            if len(self.calls) == 1:
                return NativeTurnResult(self.session_id, "first", "Interim delivery")
            if len(self.calls) == 2:
                assert text == "Phase reply"
                self.has_pending_native_inputs = True
                return NativeTurnResult(
                    self.session_id, "async", "Earlier answer\n[DONE]"
                )
            assert text is None
            self.has_pending_native_inputs = False
            on_activity()
            return NativeTurnResult(self.session_id, "phase", "Reply handled\n[DONE]")

    async def fast_forward():
        await asyncio.Event().wait()

    environment = SimpleNamespace(
        resolve_user_turn=AsyncMock(return_value="Phase reply"),
        fast_forward_idle_world=fast_forward,
        record_agent_termination=AsyncMock(),
    )
    session = Session()
    result = await run_native_conversation(
        session,
        environment,
        "Initial task",
        logs_dir=tmp_path,
        turn_protocol=ExplicitTurnProtocol,
    )
    assert result.turn_id == "async"
    # v3.6 F-9: the explicit-turn completion rule ends the first user message.
    from harbor_cua.explicit_turn import with_completion_request

    assert session.calls == [with_completion_request("Initial task"), "Phase reply"]
    environment.record_agent_termination.assert_awaited_once_with("DONE")


@pytest.mark.asyncio
async def test_native_stuck_is_agent_outcome_and_unknown_state_remains_fault():
    from harbor.models.trial.outcome import ClassifiedTrialError, TrialStatus

    for status, expected_status, expected_code in [
        ("stuck", TrialStatus.AGENT_FAILED, "agent_stuck"),
        (
            "unknown-state",
            TrialStatus.EVALUATOR_FAULTED,
            "openhands_unexpected_native_state",
        ),
    ]:
        session = OpenHandsConversationSession(None, parameters={})
        session.accepted_inputs["accepted-input"] = "source"
        session.rpc.event = AsyncMock(
            return_value={
                "method": "conversation/completed",
                "params": {
                    "input_id": "accepted-input",
                    "input_ids": ["accepted-input"],
                    "status": status,
                    "message": "",
                },
            }
        )
        with pytest.raises(ClassifiedTrialError) as raised:
            await session.execute_turn(None)
        failure = raised.value.failure
        assert failure.status == expected_status and failure.code == expected_code
        assert failure.retryable is (expected_status == TrialStatus.EVALUATOR_FAULTED)
        assert session.accepted_inputs == {"accepted-input": "source"}
