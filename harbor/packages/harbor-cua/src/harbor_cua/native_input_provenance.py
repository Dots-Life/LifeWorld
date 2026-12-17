"""Correlate initial native input and preserve provenance of archived host input."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path


def record_native_question_response(session, request, response):
    """Journal the response after transport write, without inventing a CLI ACK."""
    directory = getattr(session, "input_logs_dir", None)
    if directory is None:
        return
    receipt = session.rpc.transport.input_receipt()
    row = {
        "request": request,
        "response": response,
        "delivery": "input_queued" if receipt is not None else "transport_written",
        "world_time_ns": receipt.world_time_ns if receipt is not None else None,
        "host_observed_at": datetime.now(UTC).isoformat(),
    }
    path = Path(directory) / "native-question-responses.jsonl"
    from harbor.models.trial.outcome import EvidenceFaultError

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        raise EvidenceFaultError(
            "Native question response could not be persisted", phase="native_input"
        ) from error


def record_initial_input(session, identity: str, text: str):
    directory = getattr(session, "input_logs_dir", None)
    if directory is None:
        return
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "native-host-inputs.jsonl").open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "session_id": session.session_id,
                    "native_message_id": identity,
                    "source": "initial_task",
                    "text": text,
                },
                ensure_ascii=False,
            )
            + "\n"
        )


def host_generated_input_ids(directory: Path) -> set[str]:
    """Only explicitly journaled host input is excluded from user observations."""
    path = directory / "native-host-inputs.jsonl"
    if not path.exists():
        return set()
    return {
        row["native_message_id"]
        for line in path.read_text().splitlines(keepends=True)
        if line.endswith("\n")
        and (row := json.loads(line)).get("source")
        in {"host_continuation", "native_notification", "native_compaction"}
    }


def record_native_dialogue_input(session, identity, text, *, source):
    """Journal a real inline Actor reply or an explicit question's control ACK."""
    if source not in {"user_turn", "host_continuation"}:
        raise ValueError("native dialogue input requires an explicit source")
    directory = getattr(session, "input_logs_dir", None)
    if directory is None:
        return
    path = Path(directory) / "native-host-inputs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "session_id": session.session_id,
                    "native_message_id": identity,
                    "source": source,
                    "text": text,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        stream.flush()
        os.fsync(stream.fileno())


def record_native_continuation(session, part, parent_input):
    """Archive native compaction lineage without creating a user delivery ACK."""
    directory = getattr(session, "input_logs_dir", None)
    if directory is None:
        return
    path = Path(directory) / "native-host-inputs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "session_id": session.session_id,
                    "native_message_id": part["id"],
                    "source": "native_compaction",
                    "parent_input": parent_input,
                    "text": part["text"],
                },
                ensure_ascii=False,
            )
            + "\n"
        )


def record_native_session_input(session, part, parent_input, event_id):
    """Observe a guest-submitted request accepted by the existing native server.

    This is a native continuation, not a host submission or an Actor delivery
    acknowledgment. The native CLI owns creating the request.
    """
    directory = getattr(session, "input_logs_dir", None)
    if directory is None:
        return
    from harbor.models.trial.outcome import EvidenceFaultError

    path = Path(directory) / "native-turn-origins.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "session_id": session.session_id,
                        "native_message_id": part["messageID"],
                        "native_part_id": part["id"],
                        "native_event_id": event_id,
                        "source": "native_session",
                        "parent_input": parent_input,
                        "text": part["text"],
                        "host_observed_at": datetime.now(UTC).isoformat(),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        raise EvidenceFaultError(
            "Native session input origin could not be persisted", phase="native_input"
        ) from error


def submitted_native_input_ids(directory: Path) -> set[str]:
    """Submission journals precede native writes, including echoes during recovery."""
    result = set()
    for name, field, key, expected in (
        (
            "native-host-inputs.jsonl",
            "native_message_id",
            "source",
            {"initial_task", "user_turn"},
        ),
        (
            "native-user-delivery.jsonl",
            "submitted_message_id",
            "status",
            {"submitting"},
        ),
    ):
        path = directory / name
        if path.exists():
            for line in path.read_text().splitlines(keepends=True):
                if (
                    line.endswith("\n")
                    and (row := json.loads(line)).get(key) in expected
                ):
                    result.add(row[field])
    return result
