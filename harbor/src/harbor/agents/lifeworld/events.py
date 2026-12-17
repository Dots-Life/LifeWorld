"""Controller-owned observations independent of a harness's native log format."""

from __future__ import annotations

from io import BytesIO
from harbor.utils.snapshots import SnapshotCache, append_snapshot, read_snapshot
from harbor.models.trial.outcome import EvidenceFaultError

import hashlib
import json
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

EVENTS_FILENAME = "agent-observations.jsonl"
KINDS = {
    "user_message",
    "assistant_message",
    "tool_call",
    "tool_result",
    "run_complete",
    # Harness status the model never receives (e.g. Claude Code's SDK
    # task_notification); kept for evidence and viewers, never a message.
    "runtime_event",
}
RUNTIME_EVENT_TYPES = {"harness_task_notification"}
USER_MESSAGE_ORIGINS = {
    "user",
    "scheduled_task",
    "background_process",
    "harness_task",
    "native_session",
}
_SECRET = re.compile(
    r"(?:api[_-]?key|auth(?:orization)?|token|secret|password|cookie)", re.I
)


def project(value: Any) -> Any:
    """Keep bounded, observable content, never credentials or binary payloads."""
    if isinstance(value, dict):
        vtype = value.get("type")
        if vtype == "image" and isinstance(value.get("image_urls"), list):
            return {
                "type": "binary_observation",
                "sha256": hashlib.sha256(
                    json.dumps(value["image_urls"]).encode()
                ).hexdigest(),
                "images": len(value["image_urls"]),
            }
        if (
            isinstance(vtype, str)
            and vtype in {"base64", "image", "audio"}
            and isinstance(value.get("data"), str)
        ):
            data = value["data"]
            return {
                "type": "binary_observation",
                "media_type": str(
                    value.get("media_type")
                    or value.get("mimeType")
                    or "application/octet-stream"
                ),
                "encoded_characters": len(data),
                "sha256": hashlib.sha256(data.encode()).hexdigest(),
            }
        return {
            str(k): "[REDACTED]" if _SECRET.search(str(k)) else project(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [project(v) for v in value]
    if isinstance(value, str) and len(value) > 8192:
        return {
            "type": "large_text_observation",
            "characters": len(value),
            "sha256": hashlib.sha256(value.encode()).hexdigest(),
            "prefix": value[:2048],
            "suffix": value[-512:],
        }
    return value


def validate_event(value: Any) -> dict:
    if not isinstance(value, dict) or set(value) != {
        "external_event_id",
        "observed_at",
        "kind",
        "data",
    }:
        raise ValueError("agent observation has invalid fields")
    if (
        not isinstance(value["external_event_id"], str)
        or not value["external_event_id"]
    ):
        raise ValueError("agent observation requires a stable event ID")
    if value["kind"] not in KINDS or not isinstance(value["data"], dict):
        raise ValueError("agent observation kind or data is invalid")
    at = datetime.fromisoformat(value["observed_at"])
    if at.tzinfo is None:
        raise ValueError("agent observation requires an aware controller timestamp")
    if value["kind"] == "user_message":
        fields = set(value["data"])
        if fields not in ({"text"}, {"text", "origin"}):
            raise ValueError("agent observation data does not match its kind")
        if "origin" in fields and value["data"]["origin"] not in USER_MESSAGE_ORIGINS:
            raise ValueError("agent user message origin is invalid")
    elif value["kind"] == "runtime_event":
        data = value["data"]
        if (
            set(data) != {"event_type", "text", "native"}
            or data["event_type"] not in RUNTIME_EVENT_TYPES
            or not isinstance(data["native"], dict)
        ):
            raise ValueError("agent runtime event data is invalid")
        if not isinstance(data["text"], str):
            raise ValueError("agent runtime event text must be text")
    else:
        fields = {
            "assistant_message": {"text"},
            "tool_call": {"call_id", "name", "arguments"},
            "tool_result": {"call_id", "output", "is_error"},
            "run_complete": {"message"},
        }[value["kind"]]
        if set(value["data"]) != fields:
            raise ValueError("agent observation data does not match its kind")
    if value["kind"].endswith("_message") and not isinstance(
        value["data"]["text"], str
    ):
        raise ValueError("agent message must be text")
    if value["kind"] == "run_complete" and (
        not isinstance(value["data"]["message"], str)
        or not value["data"]["message"].strip()
    ):
        raise ValueError("agent completion requires a nonempty final message")
    if value["kind"] in {"tool_call", "tool_result"}:
        if (
            not isinstance(value["data"]["call_id"], str)
            or not value["data"]["call_id"]
        ):
            raise ValueError("tool observations require call identity")
    if value["kind"] == "tool_call" and (
        not isinstance(value["data"]["name"], str)
        or not isinstance(value["data"]["arguments"], dict)
    ):
        raise ValueError("tool call requires a name and argument object")
    if value["kind"] == "tool_result" and type(value["data"]["is_error"]) is not bool:
        raise ValueError("tool result requires an explicit error flag")
    return value


def read_observation_jsonl(path: Path) -> list[Any]:
    """Read a completed observation journal snapshot using its LF framing.

    Unicode line separators, including NEL from document/tool output, are valid
    JSON string content. ``str.splitlines`` must not turn them into records.
    Snapshot callers hold the writer's lock or run after it has stopped; a
    missing final LF therefore indicates a broken publication, not a live tail.
    """
    raw = read_snapshot(path)
    if not raw:
        return []
    if not raw.endswith(b"\n"):
        raise ValueError(f"observation journal has an unterminated record: {path.name}")
    return [json.loads(line.decode("utf-8")) for line in raw[:-1].split(b"\n")]


class ObservationWriter:
    def __init__(self, root: Path, *, harness: str):
        from .desktop_health import DesktopHealthObserver

        self.desktop_health = DesktopHealthObserver(root, harness=harness)
        self.path = root / EVENTS_FILENAME
        self._seen = {}
        self._complete = False
        self._failed = False
        if self.path.exists():
            for row in read_observation_jsonl(self.path):
                event = validate_event(row)
                self._remember(event)
                self.desktop_health.observe(event)

    def _remember(self, event, *, commit=True):
        identity = event["external_event_id"]
        fingerprint = hashlib.sha256(
            json.dumps(
                event, ensure_ascii=False, sort_keys=True, allow_nan=False
            ).encode()
        ).hexdigest()
        if identity in self._seen:
            if self._seen[identity] != fingerprint:
                raise ValueError("agent observation ID conflicts with existing content")
            return False
        if self._complete:
            raise ValueError("agent observation follows terminal completion")
        if commit:
            self._seen[identity] = fingerprint
            if event["kind"] == "run_complete":
                self._complete = True
        return True

    def append(
        self,
        *,
        event_id: str,
        kind: str,
        data: dict,
        observed_at: str,
        host_observed_at: str | None = None,
        source_id: str | None = None,
    ):
        event = validate_event(
            {
                "external_event_id": event_id,
                "kind": kind,
                "data": data,
                "observed_at": observed_at,
            }
        )
        # Native adapters provide only visible fields; projection is done by the
        # environment at the Actor boundary. Full user files remain in artifacts.
        if self._failed:
            raise OSError("agent observation writer previously failed")
        if not self._remember(event, commit=False):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            append_snapshot(
                self.path,
                (
                    json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n"
                ).encode(),
            )
            if host_observed_at is not None:
                append_snapshot(
                    self.path.with_name("agent-observation-timing.jsonl"),
                    (
                        json.dumps(
                            {
                                "external_event_id": event_id,
                                "world_time": observed_at,
                                "host_observed_at": host_observed_at,
                                "source_id": source_id or event_id,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    ).encode(),
                )
            self.desktop_health.observe(event)
        except (OSError, EvidenceFaultError):
            self._failed = True
            raise
        self._remember(event)


def claude_observations(
    row: dict, *, complete_on_result: bool = True
) -> list[tuple[str, dict]]:
    if row.get("type") == "system" and row.get("subtype") == "task_notification":
        # SDK-only status for a task the harness tracked (every foreground Bash
        # call is one). The model never receives this row: a background task's
        # model-visible notice arrives separately as a native `user` row with
        # origin.kind=task-notification. Recording it as a user message would
        # invent a model input between a tool call and its result.
        summary = str(row.get("summary") or "Harness task notification")
        text = "\n".join(
            [
                "<task-notification>",
                f"<task-id>{row.get('task_id', '')}</task-id>",
                f"<status>{row.get('status', '')}</status>",
                f"<summary>{summary}</summary>",
                "</task-notification>",
            ]
        )
        native = {
            key: row[key]
            for key in ("task_id", "tool_use_id", "status", "summary", "output_file")
            if key in row
        }
        return [
            (
                "runtime_event",
                {
                    "event_type": "harness_task_notification",
                    "text": text,
                    "native": native,
                },
            )
        ]
    if row.get("type") == "result":
        if not complete_on_result:
            return []
        if row.get("subtype") != "success" or row.get("is_error") is not False:
            return []
        return [("run_complete", {"message": row.get("result")})]
    role = row.get("type")
    if role not in {"user", "assistant"}:
        return []
    content = (row.get("message") or {}).get("content", [])
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    result = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            data = {"text": block["text"]}
            if role == "user":
                data["origin"] = claude_user_message_origin(row, block["text"])
            result.append((role + "_message", data))
        elif kind == "tool_use":
            result.append(
                (
                    "tool_call",
                    {
                        "call_id": block["id"],
                        "name": block["name"],
                        "arguments": block.get("input") or {},
                    },
                )
            )
        elif kind == "tool_result":
            output = block.get("content", "")
            structured = row.get("tool_use_result", row.get("toolUseResult"))
            if isinstance(structured, dict) and (
                "stdout" in structured or "stderr" in structured
            ):
                streams = "\n".join(
                    part
                    for part in (structured.get("stdout"), structured.get("stderr"))
                    if isinstance(part, str) and part
                )
                # A background result reports its task ID and output path in
                # native content, even when the command has produced stdout.
                # Empty streams also must not erase a native status or error.
                if streams and (not structured.get("backgroundTaskId") or not output):
                    output = streams
            result.append(
                (
                    "tool_result",
                    {
                        "call_id": block["tool_use_id"],
                        "output": output,
                        "is_error": bool(block.get("is_error", False)),
                    },
                )
            )
    return result


def claude_internal_user_record(row: dict) -> bool:
    """Return whether a user-role SDK row is harness infrastructure.

    Claude Code injects background task completion notices into its own stream
    as user-role content. Those notices are agent context, not a message from
    the simulated person, and must never be projected into the Actor dialogue.
    """
    if row.get("type") != "user":
        return False
    content = (row.get("message") or {}).get("content", [])
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    else:
        return False
    value = text.strip()
    return (
        value.startswith("<task-notification>")
        and value.endswith("</task-notification>")
        and "<task-id>" in value
        and "<status>" in value
    )


def claude_user_message_origin(row: dict, text: str) -> str:
    """Classify native user-role rows without presenting them as human input."""
    if row.get("type") != "user":
        return "user"
    value = text.strip()
    origin = row.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "task-notification":
        if origin.get("subkind") == "scheduled-trigger":
            return "scheduled_task"
        if (
            value.startswith("<task-notification>")
            and "<summary>Background command " in value
        ):
            return "background_process"
        return "harness_task"
    if value.startswith("<task-notification>") and value.endswith(
        "</task-notification>"
    ):
        if "<summary>Background command " in value:
            return "background_process"
        return "harness_task"
    return "user"


class ClaudeObservationReader:
    """Translate the pinned Claude stream at the adapter boundary, incrementally."""

    def __init__(self, root: Path, *, complete_on_result: bool = True):
        self.complete_on_result = complete_on_result
        self.root = root
        self._snapshots = SnapshotCache()
        self.writer = ObservationWriter(root, harness="claude-code")
        self.offset = 0
        self.line = 0
        self.timing_offset = 0
        self.times = {}
        self.lock = threading.RLock()

    def sync(self, *, final=False):
        with self.lock:
            return self._sync(final=final)

    def _sync(self, *, final=False):
        from .source_time import source_timing, time_error
        from harbor_cua.native_input_provenance import host_generated_input_ids

        host_inputs = host_generated_input_ids(self.root)

        path = self.root / "claude-code.events.jsonl"
        if not path.exists():
            if final:
                raise time_error(
                    "native Claude completed without a World-timed source stream"
                )
            return
        snapshot = self._snapshots.read(path, final=final)
        timing_snapshot = b""
        if len(snapshot) < self.offset:
            raise ValueError("native harness event stream was truncated")
        timing = self.root / "claude-code.events.timing.jsonl"
        if timing.exists():
            timing_snapshot = self._snapshots.read(timing, final=final)
            if len(timing_snapshot) < self.timing_offset:
                raise ValueError("native event receipts were truncated")
            with BytesIO(timing_snapshot) as source:
                source.seek(self.timing_offset)
                for raw in source:
                    if not raw.endswith(b"\n"):
                        break
                    value = source_timing(json.loads(raw))
                    if value["line"] in self.times:
                        raise time_error("native timing source repeats a line")
                    self.times[value["line"]] = value
                    self.timing_offset += len(raw)
        with BytesIO(snapshot) as source:
            source.seek(self.offset)
            for raw in source:
                if not raw.endswith(b"\n"):
                    break
                # A mirrored line and its receipt can be written separately.
                stamp = self.times.get(self.line + 1)
                if stamp is None:
                    break
                row = json.loads(raw)
                projected = (
                    []
                    if (
                        row.get("type") == "user"
                        and row.get("uuid") in host_inputs
                        and not claude_internal_user_record(row)
                    )
                    else claude_observations(
                        row, complete_on_result=self.complete_on_result
                    )
                )
                for index, (kind, data) in enumerate(projected):
                    self.writer.append(
                        event_id=f"claude:{stamp['source_id']}:{self.line + 1}:{index}",
                        kind=kind,
                        data=data,
                        observed_at=stamp["world_time"],
                        host_observed_at=stamp["host_observed_at"],
                        source_id=stamp["source_id"],
                    )
                self.offset += len(raw)
                self.line += 1
                self.times.pop(self.line, None)
        if final and (
            self.offset != len(snapshot)
            or self.times
            or not timing.exists()
            or self.timing_offset != len(timing_snapshot)
        ):
            raise time_error(
                "native Claude stream contains steps without complete source World timestamps"
            )
