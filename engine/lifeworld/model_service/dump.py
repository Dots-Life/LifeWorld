from __future__ import annotations

import hashlib
import errno
import json
import math
import os
import secrets
import time
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from uuid import uuid4


def state_root() -> Path:
    return Path(os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"]).resolve()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def trial_directory(root: Path, trial: str) -> Path:
    return root / "dump" / hashlib.sha256(trial.encode()).hexdigest()


def register_identity(root: Path, *, trial: str, principal: str, model: str) -> str:
    token = "sk-" + secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    write_json(
        root / "identities" / f"{digest}.json",
        {"trial": trial, "principal": principal, "model": model},
    )
    write_json(
        trial_directory(root, trial) / "scope.json",
        {"trial": trial, "publication": "committed-events"},
    )
    return token


def identity_for_token(root: Path, token: str) -> dict:
    path = root / "identities" / (hashlib.sha256(token.encode()).hexdigest() + ".json")
    if path.stat().st_mode & 0o077:
        raise ValueError("model identity registry must be controller-only")
    value = json.loads(path.read_text())
    if set(value) != {"trial", "principal", "model"} or not all(
        isinstance(part, str) and part for part in value.values()
    ):
        raise ValueError("invalid model identity registry entry")
    return value


def append_event(
    root: Path, identity: dict, request_id: str, kind: str, **value
) -> None:
    from .blobs import scope_owner

    with scope_owner(trial_directory(root, identity["trial"])):
        _append_event_owned(root, identity, request_id, kind, **value)


def _append_event_owned(root, identity, request_id, kind, **value):
    if not request_id or any(c not in "0123456789abcdef-" for c in request_id):
        raise ValueError("invalid dump request identity")
    directory = trial_directory(root, identity["trial"]) / request_id / "events"
    row = {
        "kind": kind,
        "time": time.time(),
        "request_id": request_id,
        **identity,
        **value,
    }
    from .blobs import encode_event

    scope = directory.parent.parent
    scope.mkdir(parents=True, exist_ok=True, mode=0o700)
    row = encode_event(scope, row)
    data = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode()
    if kind == "request":
        directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.mkdir(mode=0o700)  # The request identity is claimed exactly once.
    elif not (directory.parent / "head.json").is_file():
        raise FileNotFoundError("model evidence has no published original request")

    # One writer owns each request. mkdir provides cross-host exclusion; a
    # filesystem advisory lock does not. Never expose an event being written or
    # modify a published inode: CPFS append corruption must not damage earlier
    # evidence, and readers must not depend on append/cache coherence.
    claim = directory / ".writing"
    claim.mkdir(mode=0o700)
    try:
        sequence = 0 if kind == "request" else _read_head(directory)[0]
        _publish_event(directory / f"{sequence:08d}.json", data)
        head = {
            "event_count": sequence + 1,
            "tail_sha256": hashlib.sha256(data).hexdigest(),
        }
        _publish_event(
            directory.parent / "head.json",
            (json.dumps(head) + "\n").encode(),
            replace=kind != "request",
        )
    finally:
        claim.rmdir()


def _publish_event(path: Path, data: bytes, *, replace: bool = False) -> None:
    temporary = path.with_name(".event-" + uuid4().hex + ".tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        try:
            written = 0
            while written < len(data):
                size = os.write(descriptor, data[written:])
                if size <= 0:
                    raise OSError("model evidence write made no progress")
                written += size
            os.fsync(descriptor)
            checked = 0
            while checked < len(data):
                block = os.pread(
                    descriptor, min(1024 * 1024, len(data) - checked), checked
                )
                if not block or block != data[checked : checked + len(block)]:
                    raise OSError("model evidence readback differs from admitted bytes")
                checked += len(block)
            if os.fstat(descriptor).st_size != len(data):
                raise OSError("model evidence readback has an unexpected length")
        finally:
            os.close(descriptor)
        # The claim above owns this sequence. Existing events are immutable.
        if not replace and path.exists():
            raise FileExistsError(path)
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _read_head(directory: Path) -> tuple[int, str]:
    for attempt in range(8):
        try:
            data = (directory.parent / "head.json").read_bytes()
            break
        except OSError as error:
            # CPFS invalidates an open handle when this tiny commit pointer is
            # atomically replaced. Reopen EIO/ESTALE; corrupt or missing data
            # is never retried or replaced with an older accounting snapshot.
            if error.errno not in {errno.EIO, errno.ESTALE} or attempt == 7:
                raise
            time.sleep(min(0.002 * 2**attempt, 0.02))
    head = json.loads(data)
    if (
        not isinstance(head, dict)
        or set(head) != {"event_count", "tail_sha256"}
        or type(head["event_count"]) is not int
        or not 1 <= head["event_count"] <= 100_000_000
        or not isinstance(head["tail_sha256"], str)
        or len(head["tail_sha256"]) != 64
        or any(c not in "0123456789abcdef" for c in head["tail_sha256"])
    ):
        raise ValueError("invalid model evidence commit")
    return head["event_count"], head["tail_sha256"]


def _call_paths(root: Path, trial: str) -> list[Path]:
    directory = trial_directory(root, trial)
    scope = json.loads((directory / "scope.json").read_text())
    if scope != {"trial": trial, "publication": "committed-events"}:
        raise ValueError("model dump scope is invalid")
    if next(directory.glob("*/events.jsonl"), None) is not None:
        raise ValueError("model evidence journal requires immutable event publication")
    return sorted(path.parent / "events" for path in directory.glob("*/head.json"))


@lru_cache(maxsize=8192)
def _accounting_event(
    path: Path, signature: tuple[int, int, int, int]
) -> tuple[dict, str]:
    """Retain scalar accounting fields, never repeated prompts or stream bodies.

    The inode/stat signature changes on replacement as well as in-place damage.
    Forensic exports still read every original byte independently of this cache.
    """
    data = path.read_bytes()
    event = json.loads(data)
    compact = {
        key: event[key]
        for key in (
            "kind",
            "time",
            "request_id",
            "trial",
            "principal",
            "model",
            "route",
            "usage",
            "cost_usd",
            "error",
            "response_mode",
            "delivery",
            "terminal",
            "parse_complete",
        )
        if key in event
    }
    if event.get("kind") == "request":
        compact["raw"] = {}
    return compact, hashlib.sha256(data).hexdigest()


def _read_call(
    path: Path,
    trial: str,
    head: tuple[int, str] | None = None,
    *,
    accounting: bool = False,
) -> dict:
    # Directory enumeration is not a snapshot while rename adds new entries.
    # Capture a single commit and read exactly that immutable prefix, even if
    # the writer commits more events during this read.
    count, digest = _read_head(path) if head is None else head
    events = []
    archive_cache = {}
    blob_cache = {}
    for number in range(count):
        try:
            event_path = path / f"{number:08d}.json"
            if accounting:
                info = event_path.stat()
                event, actual_digest = _accounting_event(
                    event_path,
                    (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns),
                )
            else:
                data = event_path.read_bytes()
                event = json.loads(data)
                actual_digest = (
                    hashlib.sha256(data).hexdigest() if number == count - 1 else None
                )
        except FileNotFoundError:
            from .spool import archived_event

            event, actual_digest = archived_event(
                path, number, accounting=accounting, cache=archive_cache
            )
        if number == count - 1 and actual_digest != digest:
            raise ValueError("model evidence commit digest mismatch")
        if not accounting:
            from .blobs import decode_event

            event = decode_event(path.parent.parent, event, cache=blob_cache)
        events.append(event)
    if not events or events[0]["kind"] != "request":
        raise ValueError("model dump has no original request")
    first = events[0]
    if first["trial"] != trial or first["request_id"] != path.parent.name:
        raise ValueError("model dump scope differs from its artifact path")
    call = {
        "request_id": first["request_id"],
        "trial": trial,
        "principal": first["principal"],
        "model": first["model"],
        "route": first["route"],
        "raw": first["raw"],
        "started_at": first["time"],
        "state": "pending",
        "provider_attempts": [],
        "provider_responses": [],
        "events": events,
        "usage": None,
        "cost_usd": None,
    }
    if "controller_call_id" in first:
        from uuid import UUID

        owned = first["controller_call_id"]
        if first["principal"] != "judge" or str(UUID(owned)) != owned:
            raise ValueError("invalid Judge controller call ownership")
        call["controller_call_id"] = owned
    stream_error = None
    provider_error = None
    output_rejection = None
    for event in events[1:]:
        if any(
            event.get(key) != first[key]
            for key in ("trial", "principal", "model", "request_id")
        ):
            raise ValueError("model dump event identity differs from original request")
        if event["kind"] == "model_output_rejected":
            output_rejection = event
            call["state"] = "failure"
            call["finished_at"] = event["time"]
            call["error"] = event["error"]
        elif event["kind"] == "provider_request":
            call["provider_attempts"].append(event)
        elif event["kind"] == "provider_response_closed":
            call["provider_responses"].append(event)
            provider_error = event.get("error")
        elif event["kind"] == "provider_response_timeout":
            provider_error = event.get("error")
        elif event["kind"] in {"success", "failure", "cancelled"}:
            call["state"] = event["kind"]
            call["finished_at"] = event["time"]
            if event.get("usage") is not None:
                call["usage"] = event["usage"]
            if event.get("cost_usd") is not None:
                call["cost_usd"] = event["cost_usd"]
            if event.get("error") is not None:
                call["error"] = event["error"]
        elif event["kind"] == "stream_closed":
            call["delivery"] = event["delivery"]
            call["finished_at"] = event["time"]
            call["terminal"] = event.get("terminal", False)
            call["stream_parse_complete"] = event.get("parse_complete", True)
            if event.get("error") is not None:
                call["error"] = event["error"]
                stream_error = event["error"]
            if event.get("usage") is not None:
                call["usage"] = event["usage"]
    if call.get("delivery") == "cancelled":
        call["state"] = "cancelled"
    elif (
        call.get("delivery") == "failed"
        or call.get("stream_parse_complete") is False
        or (call.get("delivery") == "complete" and not call.get("terminal"))
    ):
        call["state"] = "failure"
        call["usage"] = None
    elif call.get("delivery") == "complete" and call.get("terminal"):
        call["state"] = "success"
    # Framework aggregation/failure hooks can arrive after the owned delivery
    # receipt. They must not erase a specific EOF/transport diagnosis.
    if call["state"] != "success" and (stream_error or provider_error):
        call["error"] = stream_error or provider_error
    if output_rejection is not None:
        call["model_output_rejection"] = output_rejection
        # This owned terminal response precedes the framework's generic HTTP
        # 502. A transport/storage failure must still retain its own cause.
        error = call.get("error") or {}
        if (
            output_rejection.get("response_mode") == "non_stream"
            and stream_error is None
            and provider_error is None
            and isinstance(error, dict)
            and (
                error == output_rejection["error"]
                or (
                    error.get("type") == "HTTPException"
                    and error.get("status_code") == 502
                    and error.get("category") is None
                    and error.get("rate_limit_type") is None
                    and set(error)
                    <= {"type", "status_code", "category", "rate_limit_type"}
                )
            )
        ):
            call["state"] = "failure"
            call["error"] = output_rejection["error"]
    if call["usage"] is not None and (
        set(call["usage"])
        != {
            "input_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "output_tokens",
        }
        or not all(type(n) is int and n >= 0 for n in call["usage"].values())
    ):
        raise ValueError("invalid measured model usage")
    cost = call["cost_usd"]
    if cost is not None and (
        type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0
    ):
        raise ValueError("invalid model cost")
    return call


def iter_calls(root: Path, trial: str, *, skip_committed=None) -> Iterator[dict]:
    """Read one complete request at a time, including its unmodified raw evidence."""
    for path in _call_paths(root, trial):
        head = _read_head(path)
        if skip_committed is not None and skip_committed(path.parent.name, head):
            continue
        yield _read_call(path, trial, head)


@lru_cache(maxsize=8192)
def _compact_usage(path: Path, trial: str, head: tuple[int, str]) -> dict:
    # Only scalar accounting data enters the bounded cache, never prompts or
    # responses. The committed prefix also fixes the cache's read snapshot.
    call = _read_call(path, trial, head, accounting=True)
    return {
        "principal": call["principal"],
        "state": call["state"],
        "usage": call["usage"],
        "cost_usd": call["cost_usd"],
        "attempts": max(
            len(call["provider_attempts"]), len(call["provider_responses"])
        ),
    }


def normalized_usage(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    output = value.get("output_tokens", value.get("completion_tokens"))
    if type(output) is not int or output < 0:
        return None
    details = (
        value.get("input_tokens_details") or value.get("prompt_tokens_details") or {}
    )
    cached = value.get("cache_read_input_tokens", details.get("cached_tokens", 0))
    created = value.get(
        "cache_creation_input_tokens", details.get("cache_creation_tokens", 0)
    )
    incoming = value.get("input_tokens", value.get("prompt_tokens"))
    if not all(type(n) is int and n >= 0 for n in (incoming, cached, created)):
        return None
    # Anthropic input_tokens excludes both cache classes; OpenAI includes them.
    if "prompt_tokens" in value or "input_tokens_details" in value:
        incoming -= cached + created
    if incoming < 0:
        raise ValueError("provider cache usage exceeds total input")
    return {
        "input_tokens": incoming,
        "cache_read_tokens": cached,
        "cache_creation_tokens": created,
        "output_tokens": output,
    }


def usage_summary(root: Path, trial: str) -> dict:
    totals = dict.fromkeys(
        ("input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens"),
        0,
    )
    requests = measured = costs = attempts = unmeasured_attempts = completed = 0
    total_cost = 0
    provider_trace_complete = True
    for path in _call_paths(root, trial):
        call = _compact_usage(path, trial, _read_head(path))
        if call["principal"] != "agent":
            continue
        requests += 1
        if call["state"] == "success" and not call["attempts"]:
            provider_trace_complete = False
        attempts += call["attempts"]
        unmeasured_attempts += max(0, call["attempts"] - int(call["usage"] is not None))
        completed += call["state"] == "success"
        if call["usage"] is not None:
            measured += 1
            for field in totals:
                totals[field] += call["usage"][field]
        if call["cost_usd"] is not None:
            costs += 1
            total_cost += call["cost_usd"]
    return {
        "schema_id": "lifeworld.model-usage",
        "trial": trial,
        "principal": "agent",
        "source": "litellm_dump",
        **{
            field: value if measured or not requests else None
            for field, value in totals.items()
        },
        "cost_usd": total_cost if costs or not requests else None,
        "requests": requests,
        "provider_attempts": attempts,
        "unmeasured_provider_attempts": unmeasured_attempts,
        "completed_requests": completed,
        "unknown_requests": requests - measured,
        "usage_complete": measured == requests
        and unmeasured_attempts == 0
        and provider_trace_complete,
        "cost_complete": costs == requests and costs == attempts,
    }
