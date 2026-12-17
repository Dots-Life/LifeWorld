"""User input must not deadlock a native question inside an SDK step."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import threading

import pytest


def test_question_completes_while_input_waits_for_sdk_state(monkeypatch):
    pytest.importorskip("openhands.sdk")
    from openhands.sdk.conversation.fifo_lock import FIFOLock
    from openhands.sdk.conversation import response_utils
    from harbor_cua.openhands_question_tool import QuestionExecutor

    source = (
        Path(__file__).parents[4]
        / "packages/harbor-cua/src/harbor_cua/openhands_sdk_client.py"
    )
    spec = importlib.util.spec_from_file_location("question_admission_fixture", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(response_utils, "get_agent_final_response", lambda _: "Done")
    client = module.Client()
    emitted = []

    def emit(value):
        emitted.append(value)
        if value.get("method") == "question":
            client.pending_questions[value["id"]].put_nowait({"result": {}})

    monkeypatch.setattr(module, "emit", emit)
    state_lock = FIFOLock()
    step_started = threading.Event()
    input_waiting = threading.Event()
    question_returned = threading.Event()
    errors = []

    class Conversation:
        id = "question-admission"
        state = SimpleNamespace(
            events=[], execution_status=SimpleNamespace(value="idle")
        )

        def send_message(self, text, sender):
            if sender == "reply":
                input_waiting.set()
            # Match SDK 1.49.2's send_message state lock. Bound the fixture so
            # a failing implementation leaves no blocked test threads.
            if not state_lock.acquire(timeout=3):
                raise TimeoutError("input waits for the active SDK step")
            try:
                client.inputs[sender] = "event-" + sender
                self.state.events.append(text)
            finally:
                state_lock.release()

        def run(self):
            # LocalConversation.run owns its state lock during agent.step().
            with state_lock:
                step_started.set()
                assert input_waiting.wait(3)
                action = SimpleNamespace(
                    questions=[
                        SimpleNamespace(
                            model_dump=lambda mode: {
                                "question": "Which account?",
                                "options": [],
                            }
                        )
                    ]
                )
                result = QuestionExecutor(client, emit)(action)
                assert "has not replied yet" in result.text
                question_returned.set()
                self.state.execution_status.value = "finished"

    client.conversation = Conversation()
    client.submit({"text": "initial", "sender": "initial"})
    assert step_started.wait(3)

    def deliver_reply():
        try:
            client.submit({"text": "asynchronous reply", "sender": "reply"})
        except BaseException as error:
            errors.append(error)

    delivery = threading.Thread(target=deliver_reply, daemon=True)
    delivery.start()
    try:
        assert input_waiting.wait(3)
        # The Actor response must not hold AskUserQuestion until the outer
        # episode deadline. Its pending receipt is available immediately.
        assert question_returned.wait(1), (
            "native question and user admission deadlocked"
        )
    finally:
        delivery.join(4)
        client.worker.join(4)
    assert not delivery.is_alive() and not client.worker.is_alive()
    assert not errors
    assert set(client.inputs) == {"initial", "reply"}
    completed = [e for e in emitted if e.get("method") == "conversation/completed"]
    assert len(completed) == 1
    assert completed[0]["params"]["input_ids"] == ["event-initial", "event-reply"]
