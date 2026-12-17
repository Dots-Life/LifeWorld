"""Promote owned CUA fatal results; never infer health from model-written text."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import tempfile

from harbor.models.trial.outcome import EvidenceFaultError
from harbor.utils.snapshots import read_snapshot


FILENAME = "desktop-health.json"
TOOLS = frozenset(
    {
        "key",
        "key_down",
        "key_up",
        "type",
        "hold_key",
        "mouse_move",
        "click",
        "drag",
        "mouse_down",
        "mouse_up",
        "scroll",
        "screenshot",
        "cursor_position",
        "get_screen_size",
    }
)
PREFIXES = {
    "claude-code": "mcp__cua-desktop__",
    "codex": "cua-desktop.",
    "opencode": "cua-desktop_",
    "openhands-sdk": "",
    "openclaw": "cua-desktop__",
    "dsh": "mcp__cua-desktop__",
}
FAILURE_CODES = frozenset(
    {
        "desktop_timeout",
        "desktop_worker_failed",
        "desktop_process_ended",
        "desktop_transport_failed",
        "desktop_invalid_response",
        "desktop_backend_failed",
    }
)
COMMANDS = frozenset(
    {
        "left_click",
        "right_click",
        "double_click",
        "mouse_down",
        "mouse_up",
        "move_cursor",
        "scroll_direction",
        "type_text",
        "press_keys",
        "paste_text",
        "run_command",
        "xdotool",
        "get_screen_size",
        "get_cursor_position",
        "screenshot",
        "read_bytes",
        "write_text",
        "key_down",
        "key_up",
    }
)


def valid_failure(value):
    return (
        isinstance(value, dict)
        and set(value) == {"source", "code", "command", "fatal", "effect_unknown"}
        and value["source"] == "xdg-desktop-bridge"
        and isinstance(value["code"], str)
        and value["code"] in FAILURE_CODES
        and (
            value["command"] is None
            or isinstance(value["command"], str)
            and value["command"] in COMMANDS
        )
        and value["fatal"] is True
        and type(value["effect_unknown"]) is bool
        and (value["command"] is not None or value["effect_unknown"] is False)
    )


def _text_carrier(text):
    if not isinstance(text, str) or len(text) > 4096 or "\n" in text or "\r" in text:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, dict) and set(value) == {"desktop_failure"}:
        return value["desktop_failure"]
    return None


def _carriers(output, *, flattened=False):
    # Only called AFTER binding this result to the installed CUA tool call.
    # The standalone text block mirrors MCP structuredContent for native
    # clients that intentionally discard unknown result fields.
    if isinstance(output, dict):
        structured = output.get("structuredContent")
        if isinstance(structured, dict) and set(structured) == {"desktop_failure"}:
            yield structured["desktop_failure"]
        if output.get("type") == "text":
            yield _text_carrier(output.get("text"))
        elif "content" in output:
            yield from _carriers(output["content"])
    elif isinstance(output, list):
        for part in output:
            if isinstance(part, dict) and part.get("type") == "text":
                yield _text_carrier(part.get("text"))
    elif flattened and isinstance(output, str):
        # Both pinned clients flatten MCP errors. OpenCode joins with LF LF;
        # DSH's extractText + ToolRuntime catch joins with LF. The installed
        # CUA producer escapes untrusted text into ONE line. Accept exactly two
        # native blocks, never a JSON fragment within user-controlled content.
        blocks = output.split("\n" if flattened == "dsh" else "\n\n")
        if (
            len(blocks) == 2
            and blocks[0]
            and "\n" not in blocks[0]
            and "\r" not in blocks[0]
        ):
            yield _text_carrier(blocks[1])


def validate_receipt(value):
    fields = {
        "source",
        "harness",
        "call_id",
        "tool_name",
        "call_event_id",
        "result_event_id",
        "observed_at",
        "failure",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("desktop health receipt has invalid fields")
    if value["source"] != "controller-observed-cua" or value["harness"] not in PREFIXES:
        raise ValueError("desktop health receipt has invalid origin")
    if any(
        not isinstance(value[key], str) or not value[key]
        for key in fields - {"failure"}
    ):
        raise ValueError("desktop health receipt requires native event identities")
    if value["tool_name"] not in {PREFIXES[value["harness"]] + tool for tool in TOOLS}:
        raise ValueError("desktop health receipt is not an installed CUA tool")
    if (
        not valid_failure(value["failure"])
        or datetime.fromisoformat(value["observed_at"]).tzinfo is None
    ):
        raise ValueError("desktop health receipt has invalid failure evidence")
    return value


def read_receipt(root: Path):
    try:
        return validate_receipt(json.loads(read_snapshot(root / FILENAME)))
    except FileNotFoundError:
        return None


def _publish_first(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".desktop-health-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write((json.dumps(value, ensure_ascii=False) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Atomically publish a complete inode without replacing the first
            # cause when two observers happen to discover it concurrently.
            os.link(temporary, path)
        except FileExistsError:
            read_receipt(path.parent)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class DesktopHealthObserver:
    def __init__(self, root: Path, *, harness: str):
        if harness not in PREFIXES:
            raise ValueError("desktop health requires an explicit native harness")
        self.root, self.harness = root, harness
        self.allowed = {PREFIXES[harness] + tool for tool in TOOLS}
        self.calls = {}
        self.failure = read_receipt(root)

    def observe(self, event):
        if self.failure is not None:
            return
        data = event["data"]
        if event["kind"] == "tool_call":
            owned = data["name"] in self.allowed
            if data["call_id"] in self.calls and (
                self.calls[data["call_id"]] is not None or owned
            ):
                raise EvidenceFaultError("desktop tool call identity was reused")
            # Only ambiguous live CUA ownership is a health-evidence fault.
            # Completed calls and unrelated shell scopes impose no new global
            # call-id uniqueness rule on native harnesses or Workspace turns.
            self.calls[data["call_id"]] = event if owned else None
        elif event["kind"] == "tool_result":
            call = self.calls.pop(data["call_id"], None)
            if call is None or data["is_error"] is not True:
                return
            failures = [
                item
                for item in _carriers(
                    data["output"],
                    flattened=self.harness
                    if self.harness in {"opencode", "dsh"}
                    else False,
                )
                if valid_failure(item)
            ]
            if not failures:
                return
            if any(item != failures[0] for item in failures):
                raise EvidenceFaultError(
                    "desktop fatal result has conflicting structured receipts"
                )
            value = validate_receipt(
                {
                    "source": "controller-observed-cua",
                    "harness": self.harness,
                    "call_id": data["call_id"],
                    "tool_name": call["data"]["name"],
                    "call_event_id": call["external_event_id"],
                    "result_event_id": event["external_event_id"],
                    "observed_at": event["observed_at"],
                    "failure": failures[0],
                }
            )
            _publish_first(self.root / FILENAME, value)
            self.failure = read_receipt(self.root)
