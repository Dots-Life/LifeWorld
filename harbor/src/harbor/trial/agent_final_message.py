"""Controller-owned terminal delivery channel for an agent's final message."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

AGENT_FINAL_MESSAGE_FILENAME = "agent-final-message.jsonl"
AGENT_FINAL_MESSAGE_CHANNEL = "agent.final_message"
_MAX_MESSAGE_BYTES = 1024 * 1024
_MAX_DELIVERY_BYTES = _MAX_MESSAGE_BYTES + 4096
_ROOT_FIELDS = frozenset({"channel", "sequence", "message"})


class AgentFinalMessageDeliveryError(ValueError):
    """A fail-closed violation of the terminal delivery contract."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _canonical_delivery(message: Any) -> dict[str, Any]:
    if not isinstance(message, str) or not message.strip():
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_malformed",
            "agent.final_message must contain a non-empty string",
        )
    encoded = message.encode("utf-8")
    if len(encoded) > _MAX_MESSAGE_BYTES:
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_malformed",
            "agent.final_message exceeds the delivery size limit",
        )
    return {
        "channel": AGENT_FINAL_MESSAGE_CHANNEL,
        "sequence": 1,
        "message": message,
    }


def deliver_agent_final_message(path: Path, message: Any) -> None:
    """Atomically publish the one immutable terminal delivery for a run."""
    payload = _canonical_delivery(message)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError as error:
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_duplicate",
            "agent.final_message was delivered more than once",
        ) from error
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def load_agent_final_message(path: Path) -> tuple[str, dict[str, Any]]:
    """Load exactly one validated terminal delivery from the fixed channel."""
    if not path.is_file() or path.is_symlink():
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_missing",
            "agent.final_message terminal delivery is missing",
        )
    try:
        size = path.stat().st_size
        if size <= 0 or size > _MAX_DELIVERY_BYTES:
            raise AgentFinalMessageDeliveryError(
                "agent_final_message_malformed",
                "agent.final_message delivery has an invalid size",
            )
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_malformed",
            "agent.final_message delivery is not UTF-8",
        ) from error
    except OSError as error:
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_malformed",
            f"agent.final_message delivery cannot be read: {error}",
        ) from error

    rows = text.splitlines()
    if len(rows) != 1:
        code = (
            "agent_final_message_duplicate"
            if len(rows) > 1
            else "agent_final_message_malformed"
        )
        raise AgentFinalMessageDeliveryError(
            code,
            "agent.final_message must contain exactly one terminal delivery",
        )
    try:
        value = json.loads(rows[0])
    except json.JSONDecodeError as error:
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_malformed",
            "agent.final_message delivery is not strict JSON",
        ) from error
    if not isinstance(value, dict) or set(value) != _ROOT_FIELDS:
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_malformed",
            "agent.final_message delivery has invalid fields",
        )
    if (
        value.get("channel") != AGENT_FINAL_MESSAGE_CHANNEL
        or value.get("sequence") != 1
    ):
        raise AgentFinalMessageDeliveryError(
            "agent_final_message_malformed",
            "agent.final_message delivery has invalid channel identity",
        )
    canonical = _canonical_delivery(value.get("message"))
    message = str(canonical["message"])
    return message, {
        "source": AGENT_FINAL_MESSAGE_CHANNEL,
        "delivery_sequence": 1,
        "character_count": len(message),
    }
