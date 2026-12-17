"""Probe assertions must measure native pending tools, not whole-turn elapsed time."""

import pytest

from experiments.native_cua.native_work_probe import (
    FINAL_MESSAGE,
    WAIT_MARKER,
    ToolWaitEvidence,
    WaitingToolFixture,
)


def result(identity, text):
    return {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": identity, "content": text}
                ],
            }
        ]
    }


def test_foreground_wait_finishes_in_one_native_plain_text_turn():
    fixture = WaitingToolFixture(60)
    reason, tool = fixture.respond(0, {})
    assert reason == "tool_use" and tool["name"] == "Bash"
    assert not tool["input"]["run_in_background"]
    reason, final = fixture.respond(1, result(tool["id"], WAIT_MARKER + "\n"))
    assert reason == "end_turn" and final == {"type": "text", "text": FINAL_MESSAGE}
    with pytest.raises(AssertionError, match="post-final"):
        fixture.respond(2, {"messages": []})


def test_auto_background_receipt_requires_blocking_taskoutput_until_completion():
    fixture = WaitingToolFixture(300)
    _, tool = fixture.respond(0, {})
    _, waiting = fixture.respond(
        1, result(tool["id"], "Command running in background with ID: native123.")
    )
    assert waiting["name"] == "TaskOutput" and waiting["input"]["block"] is True
    assert waiting["input"]["task_id"] == "native123"
    _, waiting_again = fixture.respond(
        2, result(waiting["id"], "<retrieval_status>timeout</retrieval_status>")
    )
    assert waiting_again["input"] == waiting["input"]
    completed = (
        "<status>completed</status>\n<exit_code>0</exit_code>\n<output>\n"
        + WAIT_MARKER
        + "\n</output>"
    )
    assert fixture.respond(3, result(waiting_again["id"], completed))[0] == "end_turn"


def test_missing_native_tool_receipt_cannot_be_reported_as_completion():
    fixture = WaitingToolFixture(60)
    _, tool = fixture.respond(0, {})
    with pytest.raises(AssertionError, match="actual native tool result"):
        fixture.respond(1, result("other-tool", WAIT_MARKER))
    with pytest.raises(AssertionError, match="completion/task receipt"):
        fixture.respond(1, result(tool["id"], "The task probably finished."))


def test_fast_forward_evidence_counts_only_native_tool_pending_interval():
    clock = [10]
    evidence = ToolWaitEvidence(lambda: {"fast_forward_ns": clock[0]})

    class Message(dict):
        world_time_ns = 0

    call = Message(
        type="assistant",
        message={
            "content": [{"type": "tool_use", "id": "fixture-wait-0", "name": "Bash"}]
        },
    )
    evidence.observe(call)
    clock[0] = 70
    with pytest.raises(AssertionError, match="before its wait tool result"):
        evidence.observe(Message(type="result"))
    evidence.observe(
        Message(
            type="user",
            message={
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "fixture-wait-0",
                        "content": WAIT_MARKER,
                    }
                ]
            },
        )
    )
    clock[0] = 500
    evidence.observe(Message(type="result"))
    assert evidence.completed[0]["fast_forward_ns"] == 60
    assert not evidence.pending and len(evidence.finals) == 1
