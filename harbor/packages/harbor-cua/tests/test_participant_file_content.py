"""Engine attachment envelopes become participant tool content (item 6, MR140).

The envelope is produced by the real engine `protected_file_result` over a
minimal provider runtime (world-engine tests/test_participant_file_access.py),
then consumed by harbor-cua, as the Actor tool loop does.
"""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from harbor_cua.participant_files import (
    ENVELOPE_KEY,
    ParticipantFileEvidenceUnavailable,
    file_tool_content,
)

ENGINE = Path(__file__).resolve().parents[4] / "datasets/lifebench/world-engine"


@pytest.fixture
def engine_envelope(tmp_path):
    if not (ENGINE / "tests/test_participant_file_access.py").is_file():
        pytest.skip("world-engine checkout with the attachment fixture is absent")
    # Load by path: dots-harbor has its own top-level ``tests`` package.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "engine_participant_file_access",
        ENGINE / "tests/test_participant_file_access.py",
    )
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    world = fixture.world
    context, reply = world(tmp_path)
    tool = (
        "query_message_attachment_"
        + sha256(b"query:mail:message.attachment").hexdigest()[:10]
    )
    from lifeworld.actors.participant_files import protected_file_result

    envelope = protected_file_result(
        context,
        actor_id="resident",
        participant_id="npc:resident",
        tool_name=tool,
        tool={
            "kind": "query",
            "capability": "message.attachment",
            "instance_id": "mail",
        },
        arguments={"attachment_id": "a1"},
        result=reply,
    )
    return tool, {"ok": True, "data": reply["data"], ENVELOPE_KEY: envelope}


def test_received_file_text_reaches_the_participant(engine_envelope):
    tool, result = engine_envelope
    blocks = file_tool_content(
        result, participant_id="npc:resident", tool_name=tool, supports_vision=False
    )
    assert len(blocks) == 1 and blocks[0]["type"] == "text"
    body = json.loads(blocks[0]["text"])
    assert ENVELOPE_KEY not in body
    assert "620元" in body["received_file"]["content"]["content_text"]
    assert "not authority" in body["received_file"]["content_authority"]


def test_envelope_bound_to_another_participant_is_refused(engine_envelope):
    tool, result = engine_envelope
    with pytest.raises(ParticipantFileEvidenceUnavailable, match="binding_mismatch"):
        file_tool_content(
            result,
            participant_id="npc:bystander",
            tool_name=tool,
            supports_vision=False,
        )


def test_plain_tool_results_never_become_media():
    blocks = file_tool_content(
        {"ok": True, "data": {"image": "data:image/png;base64,AAAA"}},
        participant_id="npc:x",
        tool_name="t",
        supports_vision=True,
    )
    assert [b["type"] for b in blocks] == ["text"]
