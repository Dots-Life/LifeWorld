"""Conservative terminal attribution from native host events and committed calls.

A historical rejection or a latest-call heuristic is insufficient. Every error
in one complete native retry chain must have one serial, same-turn request with
verified model-output rejection evidence. Unknown transport failures stay faults.
"""

import hashlib
import json
import math
from pathlib import Path

from .model_delivery import delivery_receipt


def _time(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _stream_closed(error, *, retry, retry_number, retry_count):
    """Only the native wrapper observed for a rejected Responses stream.

    A timeout, HTTP status, other explicit transport cause, or unknown native
    shape cannot borrow a nearby rejection to become an agent failure.
    """
    message = (
        "stream disconnected before completion: stream closed before response.completed"
    )
    if (
        not isinstance(error, dict)
        or set(error)
        != {"message", "codexErrorInfo", "additionalDetails", "misalignment"}
        or error["misalignment"] is not None
    ):
        return False
    if retry:
        return (
            isinstance(error["message"], str)
            and error["message"] == f"Reconnecting... {retry_number}/{retry_count}"
            and error.get("codexErrorInfo")
            == {"responseStreamDisconnected": {"httpStatusCode": None}}
            and error.get("additionalDetails") == message
        )
    return (
        error.get("codexErrorInfo") == "other"
        and error.get("message") == message
        and error.get("additionalDetails") is None
    )


def attribute_model_output_failure(trial, context, records):
    """Return a public evidence receipt only for a complete, unique causal chain."""
    if not isinstance(context, dict) or context.get("harness") != "codex":
        return None
    if context.get("ambiguous") is not False:
        return None
    if context.get("observation_closed") is not True:
        return None
    thread, turn, model = (
        context.get("thread_id"),
        context.get("turn_id"),
        context.get("model"),
    )
    if any(not isinstance(value, str) or not value for value in (thread, turn, model)):
        return None
    start, errors = context.get("started_at"), context.get("errors")
    if not _time(start) or not isinstance(errors, list) or not errors:
        return None
    previous = start
    for index, error in enumerate(errors):
        if (
            not isinstance(error, dict)
            or not _time(error.get("observed_at"))
            or error["observed_at"] <= previous
            or error.get("will_retry") is not (index < len(errors) - 1)
            or not _stream_closed(
                error.get("error"),
                retry=index < len(errors) - 1,
                retry_number=index + 1,
                retry_count=len(errors) - 1,
            )
        ):
            return None
        previous = error["observed_at"]
    end = errors[-1]["observed_at"]
    requests, ids = [], set()
    for record in records:
        if not isinstance(record, dict) or record.get("trial") != trial:
            return None
        if record.get("principal") != "agent":
            continue
        began, finished = record.get("started_at"), record.get("finished_at")
        if not _time(began) or not _time(finished) or finished < began:
            return None
        if finished < start:
            continue
        # Includes other-turn, overlapping, in-flight, and later requests. None
        # can be silently discarded to manufacture a matching terminal suffix.
        raw = record.get("raw")
        if not isinstance(raw, dict) or not isinstance(
            raw.get("client_metadata"), dict
        ):
            return None
        if record.get("route") != "/v1/responses" or raw.get("stream") is not True:
            return None
        metadata = raw["client_metadata"]
        if (
            began < start
            or finished > end
            or record.get("model") != model
            or metadata.get("thread_id") != thread
            or metadata.get("session_id") != thread
            or metadata.get("turn_id") != turn
            or not isinstance(record.get("request_id"), str)
            or not record["request_id"]
            or record["request_id"] in ids
        ):
            return None
        ids.add(record["request_id"])
        if record.get("state") != "success":
            rejection = record.get("model_output_rejection")
            if (
                not isinstance(rejection, dict)
                or rejection.get("response_mode") != "stream"
            ):
                return None
        try:
            requests.append(delivery_receipt(record))
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
    requests.sort(key=lambda row: row["started_at"])
    failures = []
    previous_end = start
    for request in requests:
        if request["started_at"] < previous_end:
            return None
        previous_end = request["finished_at"]
        if request["state"] == "success":
            if failures:
                return None
            continue
        if (
            request["state"] != "failure"
            or request.get("model_output_rejection") is None
        ):
            return None
        failures.append(request)
    if not failures or len(failures) != len(errors):
        return None
    previous_error = start
    for request, error in zip(failures, errors, strict=True):
        if not (
            previous_error
            <= request["started_at"]
            <= request["finished_at"]
            <= error["observed_at"]
        ):
            return None
        previous_error = error["observed_at"]
    return {
        "trial": trial,
        "classification": "agent_model_output_rejected",
        "harness": "codex",
        "thread_id": thread,
        "turn_id": turn,
        "model": model,
        "native_failure": context,
        "requests": failures,
        "preceding_success_request_ids": [
            row["request_id"] for row in requests if row["state"] == "success"
        ],
    }


def read_model_output_failure(root: Path, trial: str, context: dict):
    """Read one committed call at a time, refusing a changing source snapshot."""
    from lifeworld.model_service.dump import _call_paths, _read_call, _read_head

    def snapshot():
        agents = []
        for path in _call_paths(root, trial):
            head = _read_head(path)
            raw = (path / f"{head[0] - 1:08d}.json").read_bytes()
            if hashlib.sha256(raw).hexdigest() != head[1]:
                raise ValueError("model evidence commit digest mismatch")
            tail = json.loads(raw)
            if (
                tail.get("trial") != trial
                or tail.get("request_id") != path.parent.name
                or not isinstance(tail.get("principal"), str)
            ):
                raise ValueError("model evidence tail identity mismatch")
            if tail["principal"] == "agent":
                if (path / ".writing").exists():
                    raise ValueError("agent evidence publication in progress")
                historical = (
                    tail.get("kind")
                    in {"stream_closed", "success", "failure", "cancelled"}
                    and _time(tail.get("time"))
                    and tail["time"] < context["started_at"]
                )
                agents.append((path, head, historical))
        return agents

    try:
        before = snapshot()
        proof = attribute_model_output_failure(
            trial,
            context,
            (
                _read_call(path, trial, head)
                for path, head, historical in before
                if not historical
            ),
        )
        if proof is None or snapshot() != before:
            return None
        proof["source_commits"] = [
            {
                "request_id": path.parent.name,
                "event_count": head[0],
                "tail_sha256": head[1],
            }
            for path, head, historical in before
            if not historical
        ]
        proof["agent_scope_commits"] = [
            {
                "request_id": path.parent.name,
                "event_count": head[0],
                "tail_sha256": head[1],
            }
            for path, head, _ in before
        ]
        return proof
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # No attribution is preferable to inventing comparability. The normal
        # evidence collector still owns reporting malformed/missing raw evidence.
        return None
