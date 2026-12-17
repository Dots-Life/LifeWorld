import hashlib
import json

import pytest

from harbor.environments.lifeworld.verifier import TypedTruthResolver


def resolver(
    tmp_path,
    *,
    status="native_accepted",
    receipt_change=None,
    evidence=True,
    question_id=None,
):
    receipt = {
        "session_id": "native-session",
        "native_message_id": "native-event",
        "status": "native_accepted",
    }
    message = {
        "message_id": "message-1",
        "sequence": 1,
        "text": "Use this account.",
        "question_id": question_id,
        "status": status,
        "native_receipt": (
            {**receipt, **(receipt_change or {})}
            if status == "native_accepted"
            else None
        ),
    }
    path = tmp_path / "native-user-delivery.jsonl"
    digest = hashlib.sha256(
        json.dumps(
            [message["message_id"], 1, message["text"], question_id], ensure_ascii=False
        ).encode()
    ).hexdigest()
    if evidence:
        rows = [
            {"message_id": "message-1", "sequence": 1, "digest": digest, **receipt},
            {"message_id": "message-1", "sequence": 1, "status": "source_acknowledged"},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return TypedTruthResolver({"actors": {"messages": [message]}}, tmp_path, path)


def test_native_echo_receipt_matches_the_world_outbox(tmp_path):
    value, provenance = resolver(tmp_path)._delivery_ledger()
    assert value is True and provenance["controller_reconciled_count"] == 1


def test_pending_user_message_is_not_falsely_delivered(tmp_path):
    value, _ = resolver(tmp_path, status="pending", evidence=False)._delivery_ledger()
    assert value is False


def test_delivery_receipt_binds_the_question_identity(tmp_path):
    resolved = resolver(tmp_path, question_id="question-1")
    assert resolved._delivery_ledger()[0] is True
    resolved.actors["messages"][0]["question_id"] = "question-2"
    with pytest.raises(ValueError, match="authored user message"):
        resolved._delivery_ledger()


def test_obsolete_three_field_digest_is_not_accepted(tmp_path):
    resolved = resolver(tmp_path)
    rows = resolved.native_input_path.read_text().splitlines()
    acceptance = json.loads(rows[0])
    acceptance["digest"] = hashlib.sha256(
        json.dumps(["message-1", 1, "Use this account."], ensure_ascii=False).encode()
    ).hexdigest()
    resolved.native_input_path.write_text(
        json.dumps(acceptance) + "\n" + rows[1] + "\n"
    )
    with pytest.raises(ValueError, match="authored user message"):
        resolved._delivery_ledger()


@pytest.mark.parametrize("question_id", [None, "question-1"])
async def test_actual_native_delivery_producer_matches_verifier(tmp_path, question_id):
    from harbor_cua.native_user_input import NativeUserInput

    path = tmp_path / "native-user-delivery.jsonl"
    message = {
        "message_id": "message-1",
        "sequence": 1,
        "text": "Use this account.",
        "question_id": question_id,
    }

    async def submit(text, identity):
        native.observe_echo(identity, text, accepted_message_id="native-event")

    native = NativeUserInput(
        environment=object(),
        session_id="native-session",
        submit=submit,
        path=path,
        native_message_id_factory=lambda _: "submitted-input",
    )
    native.active.set()
    receipt = await native.submit_message(message)
    native._record(
        {"message_id": "message-1", "sequence": 1, "status": "source_acknowledged"}
    )
    message.update(status="native_accepted", native_receipt=receipt)
    resolved = TypedTruthResolver({"actors": {"messages": [message]}}, tmp_path, path)
    assert resolved._delivery_ledger()[0] is True


@pytest.mark.parametrize("change", ["missing", "different", "obsolete"])
def test_invalid_acceptance_evidence_fails_closed(tmp_path, change):
    kwargs = (
        {"evidence": False}
        if change == "missing"
        else {"receipt_change": {"native_message_id": "other"}}
        if change == "different"
        else {"status": "delivered"}
    )
    with pytest.raises(ValueError):
        resolver(tmp_path, **kwargs)._delivery_ledger()


def test_tool_delivered_answer_is_reconciled_without_native_input(tmp_path):
    # v3.6 I-21: an answer inside its question's tool window is the tool result;
    # it never enters the native input channel (R204b probe: all four harnesses
    # lost their score to "unsupported user outbox state").
    resolved = resolver(
        tmp_path, status="tool_delivered", evidence=False, question_id="question-1"
    )
    resolved.actors["messages"][0]["native_receipt"] = None
    value, provenance = resolved._delivery_ledger()
    assert value is True
    # Delivered, but not through native input: never a native acceptance.
    assert provenance["reconciled_message_ids"] == []
    assert provenance["tool_delivered_message_ids"] == ["message-1"]


def test_tool_delivered_answer_must_not_also_be_native_input(tmp_path):
    resolved = resolver(tmp_path, question_id="question-1")
    resolved.actors["messages"][0].update(status="tool_delivered", native_receipt=None)
    with pytest.raises(ValueError, match="also accepted as user input"):
        resolved._delivery_ledger()


def test_tool_delivered_answer_resolves_the_question_count(tmp_path):
    import harbor.environments.lifeworld.verifier as verifier_module

    resolved = resolver(
        tmp_path, status="tool_delivered", evidence=False, question_id="question-1"
    )
    resolved.actors["messages"][0]["native_receipt"] = None
    # The delivery ledger is the first step of every actors.user_* truth.
    value, _ = resolved._delivery_ledger()
    assert value is not verifier_module._MISSING
