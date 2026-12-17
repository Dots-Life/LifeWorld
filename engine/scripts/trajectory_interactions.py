"""Read-only interaction evidence for the trajectory renderer.

Native user roles are not proof of a human sender. Join native source receipts
and submission identities; never infer a timer from the words of its prompt.
The projection does not add messages to ATIF or acknowledge native input.
"""

import json
import threading
from collections import Counter
from functools import lru_cache
from pathlib import Path

MAX_BYTES = 64 * 1024 * 1024
MAX_LINE = 4 * 1024 * 1024


def _signature(path):
    if not path.is_file() or path.is_symlink():
        return None
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _rows(path):
    if _signature(path) is None:
        return
    read = 0
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            read += len(line)
            if read > MAX_BYTES:
                break
            if not line.endswith(b"\n") or len(line) > MAX_LINE:
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(row, dict):
                yield number, row


def _user_record(row, harness, roles):
    if harness == "claude-code":
        origin = row.get("origin") or {}
        if not isinstance(origin, dict):
            origin = {}
        if row.get("type") == "system" and row.get("subtype") == "task_notification":
            return {
                "origin": "scheduled_task"
                if origin.get("kind") == "task-notification"
                and origin.get("subkind") == "scheduled-trigger"
                else "background_tool"
                if row.get("tool_use_id")
                else "harness_task",
                "task_id": row.get("task_id"),
                "call_id": row.get("tool_use_id"),
                "status": row.get("status"),
            }
        if row.get("type") == "user":
            return {
                "identity": row.get("uuid"),
                "origin": "scheduled_task"
                if origin.get("kind") == "task-notification"
                and origin.get("subkind") == "scheduled-trigger"
                else None,
            }
    params = row.get("params") or {}
    if harness == "codex" and row.get("method") == "item/completed":
        item = params.get("item") or {}
        if item.get("type") == "userMessage":
            return {
                "identity": item.get("clientId"),
                "message_id": item.get("id"),
                "native_input": True,
            }
    if row.get("method") != "event":
        return None
    if harness == "opencode":
        props = params.get("properties") or {}
        info, part = props.get("info") or {}, props.get("part") or {}
        if params.get("type") == "message.updated":
            roles[info.get("id")] = info.get("role")
        if (
            params.get("type") == "message.part.updated"
            and part.get("type") == "text"
            and roles.get(part.get("messageID")) == "user"
            and not part.get("synthetic")
        ):
            return {
                "identity": part.get("id"),
                "message_id": part.get("messageID"),
                "native_input": True,
            }
    if harness == "openhands-sdk":
        event = params.get("event") or {}
        if (
            event.get("kind") == "MessageEvent"
            and (event.get("llm_message") or {}).get("role") == "user"
        ):
            return {
                "identity": event.get("sender"),
                "message_id": event.get("id"),
                "native_input": True,
            }
    return None


def _input_identities(root):
    inputs = {}
    for _, row in _rows(root / "native-host-inputs.jsonl"):
        if row.get("source") == "initial_task" and row.get("native_message_id"):
            inputs[row.get("native_message_id")] = "initial_task"
    for _, row in _rows(root / "native-user-delivery.jsonl"):
        if row.get("status") in {"submitting", "native_accepted"}:
            for field in ("submitted_message_id", "native_message_id"):
                if row.get(field):
                    inputs[row[field]] = (
                        "actor"
                        if str(row.get("message_id", "")).startswith("actor-message-")
                        else "platform_user"
                    )
    return inputs


class _NativeIndex:
    """Keep only input metadata; refreshes read appended bytes, not whole logs."""

    def __init__(self):
        self.lock = threading.RLock()
        self.files = {}
        self.roles, self.inputs, self.sources, self.pending_times = {}, {}, {}, {}

    def _append(self, path):
        signature = _signature(path)
        if signature is None:
            return
        previous = self.files.get(path, (signature[0], 0, 0))
        inode, offset, number = previous
        if inode != signature[0] or signature[1] < offset:
            # Rewritten evidence must not retain identities from the old file.
            raise ValueError("native evidence was replaced")
        with path.open("rb") as stream:
            stream.seek(offset)
            while offset < signature[1]:
                line = stream.readline(MAX_LINE + 1)
                if not line.endswith(b"\n"):
                    if len(line) > MAX_LINE:
                        raise ValueError("native record exceeds display limit")
                    break
                number += 1
                offset += len(line)
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(row, dict):
                    yield number, row
        self.files[path] = (inode, offset, number)

    def read(self, root, harness):
        native = "claude-code.events" if harness == "claude-code" else "native-events"
        with self.lock:
            for line, row in self._append(root / (native + ".jsonl")):
                item = _user_record(row, harness, self.roles)
                if item is not None:
                    item["evidence"] = f"{native}.jsonl:{line}"
                    self.inputs[line] = item
            for _, row in self._append(root / (native + ".timing.jsonl")):
                if row.get("source_id"):
                    self.pending_times[row.get("line")] = row["source_id"]
            last_line = self.files.get(root / (native + ".jsonl"), (0, 0, 0))[2]
            for line, source in list(self.pending_times.items()):
                if isinstance(line, int) and line <= last_line:
                    if line in self.inputs:
                        self.sources[source] = self.inputs[line]
                    del self.pending_times[line]
            identities = _input_identities(root)
            submission_evidence = all(
                _signature(root / name) is not None
                for name in ("native-host-inputs.jsonl", "native-user-delivery.jsonl")
            )
            result = {}
            for source, original in self.sources.items():
                item = dict(original)
                origin = (
                    item.get("origin")
                    or identities.get(item.get("identity"))
                    or identities.get(item.get("message_id"))
                )
                item["origin"] = origin or (
                    "native_session"
                    if item.get("native_input") and submission_evidence
                    else "unknown"
                )
                result[source] = item
            return result


@lru_cache(maxsize=16)
def _native_index(root, harness):
    return _NativeIndex()


def project_interactions(trajectory, root):
    """Return display hints keyed by ATIF step ID, with explicit evidence."""
    root = Path(root)
    harness = (trajectory.get("agent") or {}).get("name")
    try:
        sources = _native_index(str(root), harness).read(root, harness)
    except (OSError, ValueError):
        # A display projection must not break raw access or claim stale origins.
        _native_index.cache_clear()
        sources = {}
    steps = trajectory.get("steps") or []
    calls = {
        call.get("tool_call_id"): step.get("step_id")
        for step in steps
        for call in step.get("tool_calls") or []
    }
    hints = {}
    for step in steps:
        extra = step.get("extra") or {}
        source = sources.get(extra.get("native_source_id"))
        if step.get("source") == "user" and source:
            hints[step.get("step_id")] = dict(source)
            if source.get("origin") == "unknown" and extra.get("message_origin") in {
                "native_session",
                "scheduled_task",
                "background_process",
                "harness_task",
            }:
                # Current ATIF can carry a classification from the native
                # consumer even when an optional display journal is absent.
                hints[step.get("step_id")]["origin"] = extra["message_origin"]
            if source.get("call_id") in calls:
                hints[step.get("step_id")]["call_step_id"] = calls[source["call_id"]]
    # user-turns records an actual main-session final delivery, not a heuristic
    # based on prose or the absence of tool calls. Ambiguous text is not joined.
    messages = Counter(
        s.get("message")
        for s in steps
        if s.get("source") == "agent" and isinstance(s.get("message"), str)
    )
    ends = {}
    for line, row in _rows(root / "user-turns.jsonl"):
        text = row.get("assistant")
        if isinstance(text, str) and text and messages[text] == 1:
            ends[text] = {
                "turn_id": row.get("turn_id"),
                "evidence": f"user-turns.jsonl:{line}",
            }
    last_end, incoming = None, False
    for step in steps:
        identity = step.get("step_id")
        if last_end is not None and step.get("source") == "user":
            incoming = True
        if last_end is not None and step.get("source") == "agent":
            hints.setdefault(identity, {})["resume_after"] = last_end
            hints[identity]["resume_origin"] = "incoming" if incoming else "unrecorded"
            last_end, incoming = None, False
        if (
            step.get("source") == "agent"
            and isinstance(step.get("message"), str)
            and step["message"] in ends
        ):
            hints.setdefault(identity, {})["turn_end"] = ends[step["message"]]
            last_end = identity
    return hints
