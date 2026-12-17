"""Native session events mapped to visible observations without model reasoning."""

from __future__ import annotations

from io import BytesIO
from harbor.utils.snapshots import SnapshotCache

import json
import logging
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

from .events import ObservationWriter
from .native_input_evidence import (
    NativeInputOriginPending,
    opencode_native_input_origin,
)

_CODEX_TOOL_ITEMS = {
    "fileChange": ("file_change", ("changes",), ("status",)),
    "dynamicToolCall": (None, ("arguments",), ("contentItems", "success", "status")),
    "collabAgentToolCall": (
        None,
        ("prompt", "model", "receiverThreadIds"),
        ("agentsStates", "status"),
    ),
    "webSearch": ("web_search", ("query", "action"), ("results",)),
    "imageView": ("view_image", ("path",), ("path",)),
    "sleep": ("clock.sleep", ("durationMs",), ("durationMs",)),
    "imageGeneration": (
        "image_generation",
        ("revisedPrompt", "transparentBackground"),
        ("savedPath", "result", "status", "failure"),
    ),
}


def _codex_question_call_id(params):
    # Native item ids are scoped to their thread/turn. Child sessions may use
    # the same model-supplied item id without sharing a question or its answer.
    return "codex:question:" + json.dumps(
        [params["threadId"], params["turnId"], params["itemId"]],
        separators=(",", ":"),
    )


def codex_event(event: dict):
    method = event.get("method")
    params = event.get("params") or {}
    item = params.get("item") or {}
    kind = item.get("type")
    if method == "item/tool/requestUserInput":
        return [
            (
                "tool_call",
                {
                    "call_id": _codex_question_call_id(params),
                    "name": "request_user_input",
                    "arguments": {"questions": params["questions"]},
                },
            )
        ]
    if kind in _CODEX_TOOL_ITEMS and method in {"item/started", "item/completed"}:
        name, input_fields, output_fields = _CODEX_TOOL_ITEMS[kind]
        if method == "item/started":
            arguments = (
                item["arguments"]
                if kind == "dynamicToolCall"
                else {key: item[key] for key in input_fields if key in item}
            )
            return [
                (
                    "tool_call",
                    {
                        "call_id": item["id"],
                        "name": name or item["tool"],
                        "arguments": arguments,
                    },
                )
            ]
        return [
            (
                "tool_result",
                {
                    "call_id": item["id"],
                    "output": {key: item[key] for key in output_fields if key in item},
                    "is_error": item.get("success") is False
                    or item.get("status") in {"failed", "declined", "errored"}
                    or bool(item.get("failure")),
                },
            )
        ]
    if method == "item/started":
        if item.get("type") == "commandExecution":
            return [
                (
                    "tool_call",
                    {
                        "call_id": item["id"],
                        "name": "shell",
                        "arguments": {
                            "command": item["command"],
                            "cwd": item.get("cwd"),
                        },
                    },
                )
            ]
        if item.get("type") == "mcpToolCall":
            return [
                (
                    "tool_call",
                    {
                        "call_id": item["id"],
                        "name": item["server"] + "." + item["tool"],
                        "arguments": item.get("arguments") or {},
                    },
                )
            ]
    if method == "item/completed":
        kind = item.get("type")
        if kind == "agentMessage":
            return (
                [("assistant_message", {"text": item["text"]})]
                if item["text"].strip()
                else []
            )
        if kind == "userMessage":
            text = "\n".join(
                part.get("text", "")
                for part in item.get("content", [])
                if part.get("type") == "text"
            )
            return [("user_message", {"text": text})]
        if kind == "functionCallOutput":
            return [
                (
                    "tool_result",
                    {
                        "call_id": item["id"],
                        "output": item["output"],
                        "is_error": False,
                    },
                )
            ]
        if kind == "plan":
            return (
                [("assistant_message", {"text": item["text"]})]
                if item["text"].strip()
                else []
            )
        if kind == "commandExecution":
            return [
                (
                    "tool_result",
                    {
                        "call_id": item["id"],
                        "output": item.get("aggregatedOutput", ""),
                        "is_error": item.get("status") in {"failed", "declined"}
                        or item.get("exitCode") not in {None, 0},
                    },
                )
            ]
        if kind == "mcpToolCall":
            return [
                (
                    "tool_result",
                    {
                        "call_id": item["id"],
                        "output": item.get("result") or item.get("error") or {},
                        "is_error": bool(item.get("error"))
                        or item.get("status") == "failed"
                        or (item.get("result") or {}).get("isError") is True,
                    },
                )
            ]
    return []


class NativeObservationReader:
    def __init__(self, root: Path, harness: str):
        self.root = root
        self._snapshots = SnapshotCache()
        self.harness = harness
        self.offset = 0
        self.line = 0
        self.timing_offset = 0
        self.times = {}
        self.writer = ObservationWriter(root, harness=harness)
        self.lock = threading.RLock()
        self.tool_starts = set()
        self.messages = {}
        self.completed_tools = set()
        self.completed_text = set()
        self.private_call_ids = set()
        self.question_calls = {}
        self.question_responses = set()
        self.resolved_question_requests = set()
        self.interrupted_questions = set()
        self.question_response_offset = 0

    def project(self, row):
        from harbor_cua.native_input_provenance import host_generated_input_ids

        host_inputs = host_generated_input_ids(self.root)
        params = row.get("params") or {}
        if self.harness == "codex":
            if row.get("method") == "item/tool/requestUserInput":
                self.question_calls[_codex_question_call_id(params)] = row
            elif row.get("method") == "serverRequest/resolved":
                self.resolved_question_requests.add(
                    (params["threadId"], params["requestId"])
                )
            elif row.get("method") == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("status") == "interrupted":
                    # The pinned native server emits interruption before
                    # resolving its outstanding requests. A request resolved
                    # earlier still requires its real written response.
                    self.interrupted_questions.update(
                        call
                        for call, request in self.question_calls.items()
                        if request["params"]["threadId"] == params["threadId"]
                        and request["params"]["turnId"] == turn["id"]
                        and (params["threadId"], request["id"])
                        not in self.resolved_question_requests
                    )
            item = params.get("item") or {}
            if (
                item.get("type") == "userMessage"
                and item.get("clientId") in host_inputs
            ):
                return []
            projected = codex_event(row)
            if item.get("type") == "userMessage" and item.get("clientId"):
                from harbor_cua.native_input_provenance import (
                    submitted_native_input_ids,
                )

                # Host submission journals are durable before the RPC write.
                # A different native client (e.g. `codex queue`) can submit the
                # same text, but that is not a new human/Actor delivery.
                if item["clientId"] not in submitted_native_input_ids(self.root):
                    for kind, data in projected:
                        if kind == "user_message":
                            data["origin"] = "native_session"
            return projected
        if self.harness == "opencode":
            from harbor_cua.native_input_provenance import submitted_native_input_ids

            part = (params.get("properties") or {}).get("part") or {}
            if part.get("id") in host_inputs:
                return []
            origin = None
            if (
                self.messages.get(part.get("messageID")) == "user"
                and part.get("type") == "text"
                and part.get("id") not in submitted_native_input_ids(self.root)
            ):
                if part.get("synthetic") or not str(part.get("text") or "").strip():
                    return []
                origin = opencode_native_input_origin(self.root, part)
                if origin is None:
                    return []
            if origin:
                projected = self.opencode_event(row["params"])
                for kind, data in projected:
                    if kind == "user_message":
                        data["origin"] = origin
                return projected
            return (
                self.opencode_event(row["params"])
                if row.get("method") == "event"
                else []
            )
        if self.harness == "openhands-sdk":
            event = params.get("event") or {}
            if (
                event.get("kind") == "MessageEvent"
                and event.get("sender") in host_inputs
            ):
                return []
            return (
                self.openhands_event(row["params"]["event"])
                if row.get("method") == "event"
                else []
            )
        if self.harness in {"openclaw", "dsh"}:
            from .extended_codecs import persistent_event

            return persistent_event(self, row)
        raise ValueError("unsupported native observation format")

    def opencode_event(self, event):
        properties = event.get("properties") or {}
        if event.get("type") == "message.updated":
            info = properties["info"]
            self.messages[info["id"]] = (
                "compaction" if info.get("summary") else info["role"]
            )
            return []
        if event.get("type") != "message.part.updated":
            return []
        part = properties["part"]
        if part.get("synthetic"):
            return []
        kind = part["type"]
        role = self.messages.get(part.get("messageID"))
        if kind == "text" and (part.get("time", {}).get("end") or role == "user"):
            if part["id"] in self.completed_text:
                return []
            if role in {"assistant", "user"} and part["text"].strip():
                self.completed_text.add(part["id"])
                return [(role + "_message", {"text": part["text"]})]
        if kind != "tool":
            return []
        state = part["state"]
        identity = part["callID"]
        result = []
        # A pending part is a streaming placeholder: its input is still {}.
        # Only running commits the real arguments and the source start time.
        if state["status"] == "running" and identity not in self.tool_starts:
            self.tool_starts.add(identity)
            result.append(
                (
                    "tool_call",
                    {
                        "call_id": identity,
                        "name": "shell" if part["tool"] == "bash" else part["tool"],
                        "arguments": state["input"],
                    },
                )
            )
        if (
            state["status"] in {"completed", "error"}
            and identity not in self.completed_tools
        ):
            if identity not in self.tool_starts:
                # I-9: Fast or reordered SSE tool completions may arrive before
                # an explicit "running" frame; backfill the start observation
                # defensively with a warning rather than faulting the Trial.
                logger.warning(
                    "Backfilling missing native tool start event for callID=%s tool=%s",
                    identity,
                    part.get("tool"),
                )
                self.tool_starts.add(identity)
                result.append(
                    (
                        "tool_call",
                        {
                            "call_id": identity,
                            "name": "shell" if part.get("tool") == "bash" else part.get("tool"),
                            "arguments": state.get("input") or {},
                            "start_event_backfilled": True,
                        },
                    )
                )
            self.completed_tools.add(identity)
            output = state.get("output") or state.get("error") or ""
            if state.get("attachments"):
                output = [{"type": "text", "text": output}]
                for attachment in state["attachments"]:
                    if attachment.get("mime", "").startswith("image/"):
                        output.append(
                            {"type": "image", "image_urls": [attachment["url"]]}
                        )
                    else:
                        output.append(
                            {
                                "type": "text",
                                "text": "Attachment: "
                                + attachment.get(
                                    "filename", attachment.get("mime", "file")
                                ),
                            }
                        )
            result.append(
                (
                    "tool_result",
                    {
                        "call_id": identity,
                        "output": output,
                        "is_error": state["status"] == "error",
                    },
                )
            )
        return result

    def openhands_event(self, event):
        kind = event.get("kind")
        if kind == "ActionEvent":
            action = event.get("action") or {}
            if action.get("kind") in {"FinishAction", "ThinkAction"}:
                self.private_call_ids.add(event["tool_call_id"])
                return []
            return [
                (
                    "tool_call",
                    {
                        "call_id": event["tool_call_id"],
                        "name": "shell"
                        if event["tool_name"] == "terminal"
                        else event["tool_name"],
                        "arguments": action["data"]
                        if action.get("kind") == "MCPToolAction"
                        else {
                            key: value for key, value in action.items() if key != "kind"
                        },
                    },
                )
            ]
        if kind in {"ObservationEvent", "AgentErrorEvent", "UserRejectObservation"}:
            if event.get("tool_call_id") in self.private_call_ids:
                return []
            if event.get("tool_call_id"):
                observation = event.get("observation") or {}
                return [
                    (
                        "tool_result",
                        {
                            "call_id": event["tool_call_id"],
                            "output": observation.get("content")
                            or observation
                            or event.get("error")
                            or {},
                            "is_error": kind != "ObservationEvent"
                            or bool(observation.get("is_error")),
                        },
                    )
                ]
        if kind == "MessageEvent":
            message = event.get("llm_message") or {}
            role = message.get("role")
            if role in {"assistant", "user"}:
                text = "\n".join(
                    part.get("text", "")
                    for part in message.get("content", [])
                    if part.get("type") == "text"
                )
                return [(role + "_message", {"text": text})] if text.strip() else []
        return []

    def _sync_question_responses(self, *, final):
        from harbor.models.trial.outcome import EvidenceFaultError
        from .source_time import world_iso

        path = self.root / "native-question-responses.jsonl"
        if self.harness != "codex":
            return
        if not path.exists():
            if self.question_response_offset:
                raise EvidenceFaultError("Native question response journal disappeared")
            if final:
                self._check_question_completions()
            return
        if path.stat().st_size < self.question_response_offset:
            raise EvidenceFaultError("Native question response journal was truncated")
        with path.open("rb") as stream:
            stream.seek(self.question_response_offset)
            for raw in stream:
                if not raw.endswith(b"\n"):
                    break
                try:
                    row = json.loads(raw)
                    request, response = row["request"], row["response"]
                    params = request["params"]
                    call = _codex_question_call_id(params)
                    if (
                        request["method"] != "item/tool/requestUserInput"
                        or request["id"] != response["id"]
                        or row["delivery"] != "input_queued"
                        or ("result" in response) == ("error" in response)
                    ):
                        raise ValueError(
                            "response does not match its native input receipt"
                        )
                    if call not in self.question_calls:
                        break
                    if request != self.question_calls[call]:
                        raise ValueError(
                            "question thread, turn or request identity changed"
                        )
                    if (
                        type(row["world_time_ns"]) is not int
                        or row["world_time_ns"] < 0
                    ):
                        raise ValueError("invalid question delivery time")
                    stamp = world_iso(row["world_time_ns"])
                    identity = "codex:question-response:" + call
                    self.writer.append(
                        event_id=identity,
                        kind="tool_result",
                        data={
                            "call_id": call,
                            "output": response.get("result", response.get("error")),
                            "is_error": "error" in response,
                        },
                        observed_at=stamp,
                        host_observed_at=row["host_observed_at"],
                        source_id=identity + ":input_queued",
                    )
                    self.question_responses.add(call)
                except (KeyError, TypeError, ValueError) as error:
                    raise EvidenceFaultError(
                        "Invalid native question response evidence: " + str(error)
                    ) from error
                self.question_response_offset += len(raw)
        if final and self.question_response_offset != path.stat().st_size:
            raise EvidenceFaultError(
                "Native question responses lack complete matching call evidence"
            )
        if final:
            self._check_question_completions()

    def _check_question_completions(self):
        from harbor.models.trial.outcome import EvidenceFaultError

        missing = [
            call
            for call in self.question_calls
            if call not in self.question_responses
            and call not in self.interrupted_questions
        ]
        if missing:
            raise EvidenceFaultError(
                "Native questions ended without response receipts or native "
                "turn interruption: " + ", ".join(sorted(missing))
            )

    def sync(self, *, final=False):
        from harbor.models.trial.outcome import EvidenceFaultError

        with self.lock:
            try:
                self._sync(final=final)
                self._sync_question_responses(final=final)
            except OSError as error:
                raise EvidenceFaultError(
                    "Native observation evidence could not be read or persisted"
                ) from error
            except (ValueError, TypeError, KeyError) as error:
                raise EvidenceFaultError(
                    "Native observation evidence is invalid: " + str(error),
                    code="native_observation_invalid",
                    phase="agent_observation_collection",
                ) from error

    def _sync(self, *, final=False):
        from .source_time import source_timing, time_error

        path = self.root / "native-events.jsonl"
        timing = self.root / "native-events.timing.jsonl"
        if not path.exists():
            if final:
                raise time_error(
                    "native episode completed without a World-timed source stream"
                )
            return
        snapshot = self._snapshots.read(path, final=final)
        timing_snapshot = b""
        if len(snapshot) < self.offset:
            raise ValueError("native observations were truncated")
        if timing.exists():
            timing_snapshot = self._snapshots.read(timing, final=final)
            if len(timing_snapshot) < self.timing_offset:
                raise ValueError("native observation receipts were truncated")
            with BytesIO(timing_snapshot) as source:
                source.seek(self.timing_offset)
                for raw in source:
                    if not raw.endswith(b"\n"):
                        break
                    row = source_timing(json.loads(raw))
                    if row["line"] in self.times:
                        raise time_error("native timing source repeats a line")
                    self.times[row["line"]] = row
                    self.timing_offset += len(raw)
        with BytesIO(snapshot) as source:
            source.seek(self.offset)
            for raw in source:
                if not raw.endswith(b"\n") or self.line + 1 not in self.times:
                    break
                row = json.loads(raw)
                stamp = self.times[self.line + 1]
                try:
                    projected = self.project(row)
                except NativeInputOriginPending as error:
                    if final:
                        from harbor.models.trial.outcome import EvidenceFaultError

                        raise EvidenceFaultError(
                            "Native input ended without classification evidence: "
                            + str(error)
                        ) from error
                    # Do not consume the source line or its timestamp. Return
                    # immediately: the live native consumer owns classification
                    # and must remain free to finish its output handoff.
                    break
                for index, (kind, data) in enumerate(projected):
                    self.writer.append(
                        event_id=f"{self.harness}:{stamp['source_id']}:{self.line + 1}:{index}",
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
                "native stream contains steps without complete source World timestamps"
            )
