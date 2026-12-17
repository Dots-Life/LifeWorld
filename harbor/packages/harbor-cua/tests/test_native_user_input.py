import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from harbor_cua.native_user_input import NativeUserInput


@pytest.mark.asyncio
async def test_final_result_closes_input_before_slow_termination_settlement(tmp_path):
    polled, release = asyncio.Event(), asyncio.Event()

    async def source(_):
        polled.set()
        await release.wait()
        return [{"message_id": "late", "sequence": 1, "text": "A later followup"}]

    async def submit(*_):
        raise AssertionError("A main-session final result cannot start another turn")

    inbox = NativeUserInput(
        environment=SimpleNamespace(pending_user_messages=source),
        session_id=str(uuid4()),
        submit=submit,
        path=tmp_path / "receipts.jsonl",
        final_result_ends_episode=True,
    )
    inbox.active.set()
    worker = asyncio.create_task(inbox.run())
    await polled.wait()
    assert await inbox.finish_turn(has_final_text=True)
    assert inbox.closed
    release.set()
    await asyncio.wait_for(worker, 1)
    assert not inbox.pending and not inbox.receipts
    assert not inbox.path.exists()


@pytest.mark.asyncio
async def test_native_echo_authorizes_receipt_and_seals_the_turn(tmp_path):
    sent = []

    async def submit(text, identity):
        sent.append((text, identity))

    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id=str(uuid4()),
        submit=submit,
        path=tmp_path / "receipts.jsonl",
    )
    inbox.active.set()
    message = {
        "message_id": "request-1",
        "sequence": 1,
        "text": "Use the selected account.",
    }
    delivery = asyncio.create_task(inbox.submit_message(message))
    await asyncio.sleep(0)
    assert len(sent) == 1 and not delivery.done()
    assert not await inbox.finish_turn(has_final_text=True)
    inbox.observe_echo(sent[0][1], sent[0][0])
    receipt = await delivery
    assert receipt["status"] == "native_accepted"
    assert await inbox.finish_turn(has_final_text=True)
    assert not inbox.active.is_set()
    assert await inbox.submit_message(message) == receipt
    assert len(sent) == 1
    with pytest.raises(ValueError, match="identity changed"):
        await inbox.submit_message({**message, "text": "Use another account."})


@pytest.mark.asyncio
async def test_an_empty_source_does_not_end_the_native_episode(tmp_path):
    polled = asyncio.Event()

    async def source(_):
        polled.set()
        return []

    inbox = NativeUserInput(
        environment=SimpleNamespace(pending_user_messages=source),
        session_id=str(uuid4()),
        submit=None,
        path=tmp_path / "receipts.jsonl",
    )
    inbox.active.set()
    worker = asyncio.create_task(inbox.run())
    await polled.wait()
    assert not worker.done() and not inbox.closed
    inbox.close()
    await worker


@pytest.mark.asyncio
async def test_same_text_in_distinct_messages_has_distinct_native_identity(tmp_path):
    inbox = None
    sent = []

    async def submit(text, identity):
        sent.append(identity)
        inbox.observe_echo(identity, text)

    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id=str(uuid4()),
        submit=submit,
        path=tmp_path / "receipts.jsonl",
    )
    inbox.active.set()
    for sequence in (1, 2):
        await inbox.submit_message(
            {
                "message_id": f"request-{sequence}",
                "sequence": sequence,
                "text": "Approved.",
            }
        )
    assert len(set(sent)) == 2


@pytest.mark.asyncio
async def test_late_question_reply_keeps_identity_out_of_model_context(tmp_path):
    inbox = None
    sent = []

    async def submit(text, identity):
        sent.append(text)
        inbox.observe_echo(identity, text)

    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id=str(uuid4()),
        submit=submit,
        path=tmp_path / "receipts.jsonl",
    )
    inbox.active.set()
    await inbox.submit_message(
        {
            "message_id": "request-1",
            "sequence": 1,
            "question_id": "question-1",
            "text": "Use the work account.",
        }
    )
    assert sent == ["Use the work account."]
    assert "question_id" in inbox.path.read_text()
    assert "[USER_REPLY_TO_QUESTION" not in inbox.path.read_text()


@pytest.mark.asyncio
async def test_native_profile_can_supply_opaque_session_and_message_ids(tmp_path):
    inbox = None

    async def submit(text, identity):
        assert identity == "msg_notice_1"
        inbox.observe_echo(identity, text)

    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id="ses_desktop",
        submit=submit,
        path=tmp_path / "receipts.jsonl",
        native_message_id_factory=lambda identity: "msg_" + identity,
    )
    inbox.active.set()
    receipt = await inbox.submit_message(
        {"message_id": "notice_1", "sequence": 1, "text": "Please use this account."}
    )
    assert receipt == {
        "session_id": "ses_desktop",
        "native_message_id": "msg_notice_1",
        "status": "native_accepted",
    }


@pytest.mark.asyncio
async def test_sdk_generated_event_id_is_the_acceptance_receipt(tmp_path):
    inbox = None

    async def submit(text, identity):
        inbox.observe_echo(identity, text, accepted_message_id="sdk-event-accepted-123")

    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id="conversation-42",
        submit=submit,
        path=tmp_path / "receipts.jsonl",
        native_message_id_factory=lambda identity: "client-" + identity,
    )
    inbox.active.set()
    receipt = await inbox.submit_message(
        {
            "message_id": "notification",
            "sequence": 1,
            "text": "The selected time works.",
        }
    )
    assert receipt["native_message_id"] == "sdk-event-accepted-123"
