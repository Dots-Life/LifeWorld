"""An empty turn is an interim delivery of empty text; other channels stay nonempty."""

import pytest

from lifeworld.actors.dialogue import DialogueRequest, DialogueRequestError


def test_interim_delivery_channel_accepts_empty_text():
    request = DialogueRequest("phase-1", "principal", "", allow_empty=True)
    assert request.message == ""
    # Identity still covers the (empty) words, so a replay is recognized.
    assert request.digest == DialogueRequest(
        "phase-1", "principal", "", allow_empty=True
    ).digest


@pytest.mark.parametrize("message", ["", "  \n "])
def test_questions_and_user_messages_still_require_text(message):
    with pytest.raises(DialogueRequestError, match="nonempty"):
        DialogueRequest("question-1", "principal", message)
    with pytest.raises(DialogueRequestError, match="nonempty"):
        DialogueRequest("question-1", "principal", message, deliver_via_outbox=True)
