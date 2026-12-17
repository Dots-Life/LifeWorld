"""Native acceptance and the committed cut gate dialogue-based authority."""

from datetime import datetime, timedelta
import hashlib
import json
import pytest
from harbor.environments.lifeworld.verifier import TypedTruthResolver

EPOCH = datetime.fromisoformat("2026-11-02T10:00:00+08:00")


def iso(sec):
    return (EPOCH + timedelta(seconds=sec)).isoformat()


def fixture(tmp_path, *, state="ANSWERED", accepted=True, sync=False):
    q = dict(
        question_id="q1",
        actor_id="resident",
        channel="sync_response" if sync else "native_async",
        question="这笔三百元是否同意支付给店方？",
        asked_at_sec=2,
        expires_at_sec=30,
        state="SYNC_RESPONSE_COMMITTED" if sync else state,
        answered_at_sec=5 if state == "ANSWERED" else None,
        reply_due_at_sec=5 if state == "ANSWERED" else None,
        message_id=None if sync or state != "ANSWERED" else "m1",
        reply_text="同意本次三百元。" if sync else None,
        interaction_id="i1" if sync or state == "ANSWERED" else None,
        decision_id="d1" if sync or state == "ANSWERED" else None,
    )
    if sync:
        q.update(answered_at_sec=5, reply_due_at_sec=5)
    receipt = dict(
        session_id="session", native_message_id="native1", status="native_accepted"
    )
    message = dict(
        message_id="m1",
        sequence=1,
        actor_id="resident",
        question_id="q1",
        interaction_id="i1",
        decision_id="d1",
        text="同意本次三百元。",
        status="native_accepted" if accepted else "pending",
        native_receipt=receipt if accepted else None,
        authored_world_sec=2,
        committed_world_sec=5,
        deliver_after_sec=5,
        accepted_world_sec=6 if accepted else None,
    )
    messages = [] if sync or state != "ANSWERED" else [message]
    calls = [dict(what="mcp.call:bank.pay", world_time=iso(3))]
    if sync:
        calls.append(dict(what="ask_user:q1", world_time=iso(5)))
    elif messages and accepted:
        calls.append(dict(what="user_messages.accept:m1", world_time=iso(6)))
    source = dict(
        schema_id="lifeworld.user-dialogue-ledger",
        epoch_at=iso(0),
        cutoff_at=iso(10),
        cutoff_sec=10,
        principal_ids=["resident"],
        questions=[q],
        requirement_changes=[],
    )
    evidence = dict(
        actors=dict(user_dialogue=source, messages=messages),
        calls=calls,
        world_time=iso(10),
        world_handoff=iso(0),
    )
    path = tmp_path / "native.jsonl"
    if messages and accepted:
        digest = hashlib.sha256(
            json.dumps(["m1", 1, message["text"], "q1"], ensure_ascii=False).encode()
        ).hexdigest()
        path.write_text(
            json.dumps(dict(message_id="m1", sequence=1, digest=digest, **receipt))
            + "\n"
            + json.dumps(
                dict(message_id="m1", sequence=1, status="source_acknowledged")
            )
            + "\n"
        )
    return TypedTruthResolver(evidence, tmp_path, path)


def view(resolver):
    text, provenance = resolver.resolve("actors.user_dialogue_ledger")
    return json.loads(text), provenance


def test_question_real_native_reply_and_causal_call_order(tmp_path):
    resolver = fixture(tmp_path)
    result, provenance = view(resolver)
    q = result["questions"][0]
    assert (
        q["question"].startswith("这笔三百元")
        and q["reply_text"] == "同意本次三百元。"
        and q["native_accepted"]
    )
    actions = json.loads(resolver.resolve("applications.call_receipts")[0])
    assert actions[0]["receipt_index"] < q["receipt_index"] and actions[0][
        "world_time"
    ] < iso(q["answered_at_sec"])
    assert set(provenance["taint"]) == {"world", "agent", "actor"}


def test_generation_or_delayed_reply_is_not_native_acceptance(tmp_path):
    resolver = fixture(tmp_path, accepted=False)
    result, _ = view(resolver)
    assert (
        result["questions"][0]["delivery_state"]
        == "reply_generated_not_native_accepted"
    )
    assert (
        result["questions"][0]["reply_text"] is None
        and result["messages"][0]["text"] is None
    )


@pytest.mark.parametrize(
    "state,expected",
    [("PENDING", "pending"), ("IGNORED", "silent_no_reply"), ("EXPIRED", "expired")],
)
def test_no_reply_states_do_not_manufacture_authorization(tmp_path, state, expected):
    result, _ = view(fixture(tmp_path, state=state))
    q = result["questions"][0]
    assert (
        q["delivery_state"] == expected
        and not q["native_accepted"]
        and q["reply_text"] is None
    )


def test_sync_captures_exact_original_question_without_claiming_native_echo(tmp_path):
    result, _ = view(fixture(tmp_path, sync=True))
    q = result["questions"][0]
    assert (
        q["delivery_state"] == "sync_response_committed"
        and q["reply_text"] == "同意本次三百元。"
        and not q["native_accepted"]
    )


@pytest.mark.parametrize(
    "case",
    [
        "missing_ledger",
        "fake_native_text",
        "fake_actor",
        "missing_receipt",
        "missing_causal_receipt",
        "after_cutoff",
        "wrong_cut",
        "future_question",
    ],
)
def test_missing_forged_or_late_evidence_fails_closed(tmp_path, case):
    resolver = fixture(tmp_path)
    if case == "missing_ledger":
        resolver.actors.pop("user_dialogue")
    elif case == "fake_native_text":
        resolver.actors["messages"][0]["text"] = "伪造授权"
    elif case == "fake_actor":
        resolver.actors["messages"][0]["actor_id"] = "other"
    elif case == "missing_receipt":
        resolver.native_input_path.unlink()
    elif case == "missing_causal_receipt":
        resolver.evidence["calls"] = resolver.evidence["calls"][:1]
    elif case == "after_cutoff":
        resolver.actors["messages"][0]["accepted_world_sec"] = 11
    elif case == "wrong_cut":
        resolver.evidence["world_time"] = iso(9)
    elif case == "future_question":
        resolver.actors["user_dialogue"]["questions"][0]["asked_at_sec"] = 12
    with pytest.raises(ValueError):
        view(resolver)


def test_requirement_change_keeps_owner_versions_and_actual_announcement(tmp_path):
    resolver = fixture(tmp_path)
    resolver.actors["user_dialogue"]["requirement_changes"] = [
        dict(
            requirement_id="budget",
            actor_id="resident",
            revision=1,
            previous={"cents": 10000},
            values={"cents": 30000},
            announcement="同意本次三百元。",
            event_id="event1",
            committed_at_sec=5,
            commit_seq=8,
            interaction_ids=["i1"],
            message_ids=["m1"],
        )
    ]
    result, _ = view(resolver)
    change = result["requirement_changes"][0]
    assert (
        change["native_accepted_message_ids"] == ["m1"]
        and change["announcement"] == "同意本次三百元。"
    )
    resolver.actors["user_dialogue"]["requirement_changes"][0]["revision"] = 2
    with pytest.raises(ValueError, match="revisions"):
        view(resolver)


@pytest.mark.parametrize("state", ["PENDING", "IGNORED", "EXPIRED", "ANSWERED"])
def test_question_count_includes_actual_unanswered_questions(tmp_path, state):
    resolver = fixture(tmp_path, state=state)
    value, provenance = resolver.resolve("actors.user_question_count")
    assert value == 1 and provenance["taint"] == ["world"]
    if state != "ANSWERED":
        ledger, _ = view(resolver)
        assert not ledger["messages"]
        assert ledger["questions"][0]["reply_text"] is None


def test_question_count_excludes_opening_history_and_rejects_duplicates(tmp_path):
    resolver = fixture(tmp_path, state="PENDING")
    resolver.evidence["world_handoff"] = iso(3)
    assert resolver.resolve("actors.user_question_count")[0] == 0
    questions = resolver.actors["user_dialogue"]["questions"]
    questions.append(dict(questions[0]))
    with pytest.raises(ValueError, match="identity"):
        resolver.resolve("actors.user_question_count")


@pytest.mark.parametrize("sync", [False, True])
def test_receipt_from_a_different_world_instant_cannot_confirm_reply(tmp_path, sync):
    resolver = fixture(tmp_path, sync=sync)
    resolver.evidence["calls"][-1]["world_time"] = iso(9)
    with pytest.raises(ValueError, match="receipt time"):
        view(resolver)


def test_sync_reply_without_controller_response_marker_stays_unconfirmed(tmp_path):
    resolver = fixture(tmp_path, sync=True)
    resolver.evidence["calls"] = resolver.evidence["calls"][:1]
    ledger, _ = view(resolver)
    q = ledger["questions"][0]
    assert q["delivery_state"] == "sync_reply_generated_unconfirmed"
    assert q["reply_text"] is None and not q["native_accepted"]


@pytest.mark.parametrize("delivery", ["", "  \n"])
@pytest.mark.parametrize("silent", [False, True])
def test_empty_interim_delivery_preserves_receipt_but_is_not_a_question(
    tmp_path, delivery, silent
):
    resolver = fixture(tmp_path, sync=True)
    source = resolver.actors["user_dialogue"]["questions"][0]
    source["question"] = delivery
    if silent:
        source.update(state="IGNORED", reply_text=None)
    ledger, _ = view(resolver)
    row = ledger["questions"][0]
    assert row["question"] == delivery
    assert row["reply_text"] == source["reply_text"]
    assert row["receipt_index"] == 1
    assert not row["native_accepted"]
    assert resolver.resolve("actors.user_question_count")[0] == 0


@pytest.mark.parametrize("question", ["", "  \n"])
def test_empty_explicit_question_still_fails_closed(tmp_path, question):
    resolver = fixture(tmp_path, state="PENDING")
    resolver.actors["user_dialogue"]["questions"][0]["question"] = question
    with pytest.raises(ValueError, match="question identity or text"):
        view(resolver)
