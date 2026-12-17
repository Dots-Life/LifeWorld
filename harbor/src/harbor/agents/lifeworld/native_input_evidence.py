"""Classify observed OpenCode input using the native consumer's durable receipts.

The observation mirror may arrive before the consumer processes that event. An
absent classification is pending evidence, never evidence of compaction.
"""

import json
from pathlib import Path

from harbor.models.trial.outcome import EvidenceFaultError


class NativeInputOriginPending(Exception):
    """The independent native consumer has not classified this input yet."""


def _rows(path: Path):
    if not path.exists():
        return
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("receipt is not an object")
            except (ValueError, UnicodeError) as error:
                raise EvidenceFaultError(
                    f"Invalid native input evidence in {path.name}"
                ) from error
            yield row


def opencode_native_input_origin(root: Path, part: dict) -> str | None:
    """Return accepted origin or child-session exclusion; defer unknown input."""
    sessions = {
        row["session_id"]
        for row in _rows(root / "native-host-inputs.jsonl")
        if row.get("source") == "initial_task" and row.get("session_id")
    }
    if len(sessions) > 1:
        raise EvidenceFaultError("Native input evidence names multiple main sessions")
    if sessions and part.get("sessionID") and part["sessionID"] not in sessions:
        # Child-session prompts are not new input to the main conversation.
        return None
    accepted = False
    for row in _rows(root / "native-turn-origins.jsonl"):
        if row.get("source") != "native_session" or row.get(
            "native_part_id"
        ) != part.get("id"):
            continue
        if any(
            not row.get(receipt_key) or row[receipt_key] != part.get(part_key)
            for receipt_key, part_key in (
                ("session_id", "sessionID"),
                ("native_message_id", "messageID"),
                ("text", "text"),
            )
        ):
            raise EvidenceFaultError(
                "Native session input conflicts with its acceptance receipt"
            )
        accepted = True
    if accepted:
        return "native_session"
    raise NativeInputOriginPending(str(part.get("id")))
