"""v3.6 F-9: the completion rule is the user's own request, not platform narration."""

from harbor_cua.explicit_turn import (
    COMPLETION_REQUEST,
    INSTRUCTIONS,
    ExplicitTurnProtocol,
    InterimDelivery,
    with_completion_request,
)


def test_system_instructions_are_a_personal_assistant_without_meta_narration():
    text = " ".join(INSTRUCTIONS.split())
    assert "personal assistant running on this person's own computer" in text
    assert "not a software project" in text
    lowered = text.lower()
    for meta in ("platform", "harness", "[done]", "[infeasible]", "permanently"):
        assert meta not in lowered, meta


def test_completion_rule_is_the_users_request_at_the_end_of_the_first_message():
    first = with_completion_request("帮我把下周的复诊改到周三。\n\n我需要在 2026年11月6日 17:00 前办好。")
    assert first.endswith(COMPLETION_REQUEST)
    assert first.index("我需要在") < first.index("[DONE]")
    assert "单独写一行 [DONE]" in COMPLETION_REQUEST
    assert "[INFEASIBLE]" in COMPLETION_REQUEST
    for meta in ("平台", "harness", "续办", "会话"):
        assert meta not in COMPLETION_REQUEST
    # Idempotent: a resent first message is not extended twice.
    assert with_completion_request(first) == first


def test_protocol_semantics_are_unchanged():
    assert ExplicitTurnProtocol.terminal_action("All booked.\n[DONE]") == "DONE"
    assert ExplicitTurnProtocol.terminal_action("办不成。\n[INFEASIBLE]") == "FAIL"
    assert ExplicitTurnProtocol.terminal_action("Booked; waiting for the lab.") is None
    decision = ExplicitTurnProtocol.decide(
        "Booked; waiting for the lab.", consecutive_reminders=0
    )
    assert isinstance(decision, InterimDelivery)
    assert ExplicitTurnProtocol.completion_request == COMPLETION_REQUEST
