"""Project only public main-session facts from pinned OpenClaw/DSH events."""

import json
import hashlib

from harbor_cua.native_input_provenance import (
    host_generated_input_ids,
    submitted_native_input_ids,
)
from harbor_cua.persistent_session import text_content
from .native_input_evidence import NativeInputOriginPending


def _session(reader):
    path = reader.root / "native-host-inputs.jsonl"
    if not path.exists():
        return None
    for line in path.read_text().splitlines(keepends=True):
        if line.endswith("\n"):
            row = json.loads(line)
            if row.get("source") == "initial_task":
                return row["session_id"]
    return None


def _user(reader, identity, text, *, native=None):
    if identity in reader.completed_text:
        return []
    submitted = submitted_native_input_ids(reader.root)
    mapped = {}
    path = reader.root / "native-input-identities.jsonl"
    if path.exists():
        mapped = {
            row["native_message_id"]: row["submitted_message_id"]
            for line in path.read_text().splitlines(keepends=True)
            if line.endswith("\n") and (row := json.loads(line))
        }
    if reader.harness == "dsh" and native is False and identity not in mapped:
        raise NativeInputOriginPending(
            "DSH input is awaiting its native acceptance identity"
        )
    reader.completed_text.add(identity)
    if mapped.get(identity, identity) in host_generated_input_ids(reader.root):
        return []
    if native is None:
        native = mapped.get(identity, identity) not in submitted
    return [
        (
            "user_message",
            {"text": text, **({"origin": "native_session"} if native else {})},
        )
    ]


def _tool(reader, identity, name, arguments):
    if not isinstance(identity, str) or not identity or identity in reader.tool_starts:
        raise ValueError("native tool omitted or reused its call identity")
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        raise ValueError("native tool arguments are not an object")
    reader.tool_starts.add(identity)
    return [
        (
            "tool_call",
            {
                "call_id": identity,
                "name": "shell" if name in {"bash", "exec"} else name,
                "arguments": arguments,
            },
        )
    ]


def _result(reader, identity, output, is_error):
    if identity not in reader.tool_starts or identity in reader.completed_tools:
        raise ValueError("native tool result has no unique timestamped call")
    reader.completed_tools.add(identity)
    return [
        ("tool_result", {"call_id": identity, "output": output, "is_error": is_error})
    ]


def persistent_event(reader, row):
    session = _session(reader)
    if session is None:
        return []
    p = row.get("params") or {}
    if reader.harness == "openclaw":
        if (
            row.get("method") == "openclaw/hook"
            and p["name"] == "before_tool_call"
            and not p["context"].get("sessionKey")
        ):
            event = p["event"]
            identity = event.get("toolCallId") or p["context"].get("toolCallId")
            bindings = reader.root / "native-tool-identities.jsonl"
            receipts = (
                [
                    json.loads(line)
                    for line in bindings.read_text().splitlines(keepends=True)
                    if line.endswith("\n")
                ]
                if bindings.exists()
                else []
            )
            matches = [
                receipt for receipt in receipts if receipt["call_id"] == identity
            ]
            if not matches:
                raise NativeInputOriginPending(
                    "OpenClaw MCP start awaits its scoped native completion"
                )
            if (
                len(matches) != 1
                or matches[0]["name"] != event["toolName"]
                or matches[0]["arguments"] != event["params"]
            ):
                raise ValueError(
                    "OpenClaw MCP ownership receipt differs from its original call"
                )
            if matches[0]["session_id"] != session:
                return []
            return _tool(reader, identity, event["toolName"], event["params"])
        if (
            row.get("method") != "openclaw/hook"
            or p["context"].get("sessionKey") != session
        ):
            return []
        event, context = p["event"], p["context"]
        if p["name"] == "llm_input":
            return _user(
                reader,
                p.get("execution_id") or event["runId"],
                p.get("input_echo", {}).get("text", event["prompt"]),
            )
        if p["name"] == "llm_output":
            if p.get("reply_suppressed"):
                return []
            text = text_content((event.get("lastAssistant") or {}).get("content"))
            return [("assistant_message", {"text": text})] if text.strip() else []
        identity = event.get("toolCallId") or context.get("toolCallId")
        if p["name"] == "before_tool_call":
            return _tool(reader, identity, event["toolName"], event["params"])
        if p["name"] == "after_tool_call":
            result = event.get("result") or event.get("error") or {}
            if isinstance(result, dict) and any(
                block.get("type") == "image" and block.get("omitted")
                for block in result.get("content", [])
            ):
                path = (
                    reader.root
                    / "native-tool-images"
                    / (hashlib.sha256(identity.encode()).hexdigest() + ".json")
                )
                if not path.exists():
                    raise NativeInputOriginPending(
                        "OpenClaw screenshot awaits native persisted bytes"
                    )
                receipt = json.loads(path.read_text())
                if (
                    receipt["call_id"] != identity
                    or receipt["session_id"] != session
                    or receipt["name"] != event["toolName"]
                ):
                    raise ValueError(
                        "OpenClaw persisted image belongs to a different tool"
                    )
                originals = iter(receipt["images"])
                content = []
                for block in result["content"]:
                    if block.get("type") == "image" and block.get("omitted"):
                        image = next(originals, None)
                        if (
                            image is None
                            or not isinstance(image.get("data"), str)
                            or len(image["data"]) != block.get("bytes")
                            or image.get("mimeType") != block.get("mimeType")
                        ):
                            raise ValueError(
                                "OpenClaw persisted image differs from native result metadata"
                            )
                        content.append(image)
                    else:
                        content.append(block)
                if next(originals, None) is not None:
                    raise ValueError(
                        "OpenClaw persistence contains unrelated image blocks"
                    )
                result = result | {"content": content}
            rejected = []
            if identity not in reader.tool_starts and event.get("error"):
                # Native argument validation may reject before before_tool_call.
                # This scoped result carries the actual attempted arguments;
                # both observations use this original receipt, never an earlier
                # invented invocation timestamp.
                rejected = _tool(reader, identity, event["toolName"], event["params"])
            return rejected + _result(
                reader,
                identity,
                result,
                bool(event.get("error"))
                or (
                    isinstance(event.get("result"), dict)
                    and event["result"].get("isError") is True
                ),
            )
        return []
    if row.get("method") != "dsh/event" or p.get("method") != "session.event":
        return []
    if p["params"].get("sessionId") != session:
        return []
    event = p["params"]["event"]
    data = event.get("data") or {}
    queued = getattr(reader, "native_queued_inputs", None)
    if queued is None:
        queued = reader.native_queued_inputs = {}
    if event["type"] == "agent/inbox/spliced":
        for message in data.get("inserted", []):
            if message.get("role") == "user":
                queued[message["id"]] = message.get("source", {}).get("kind")
        return []
    if event["type"] == "user/message":
        if data["id"] not in queued:
            return []  # Context replacement/checkpoint; not a new native input.
        return _user(
            reader,
            data["id"],
            text_content(data["content"]),
            native=queued[data["id"]] != "user",
        )
    if event["type"] == "assistant/message":
        text = text_content(data["message"]["content"])
        return [("assistant_message", {"text": text})] if text.strip() else []
    if event["type"] == "tool/call":
        return _tool(reader, data["callId"], data["name"], data["arguments"])
    if event["type"] == "tool/result":
        if isinstance(event.get("surfaceOp"), dict):
            if event["surfaceOp"].get("op") != "replace":
                raise ValueError("unsupported native DSH tool surface operation")
            return []  # Native compaction preserves the original tool fact.
        result = []
        for block in data["message"]["content"]:
            if block["type"] != "tool-result":
                continue

            def images(value):
                if isinstance(value, list):
                    return [images(item) for item in value]
                if isinstance(value, dict):
                    if value.get("type") == "image" and "attachment" in value:
                        ref = value["attachment"]
                        actual = row.get("attachments", {}).get(ref["attachmentId"])
                        if actual is None or actual["mimeType"] != ref["mediaType"]:
                            raise ValueError(
                                "DSH screenshot omitted its verified native bytes"
                            )
                        return {"type": "image", **actual}
                    return {key: images(item) for key, item in value.items()}
                return value

            output = images(block["content"])
            if (
                block.get("isError")
                and len(output) == 1
                and output[0].get("type") == "text"
            ):
                output = output[0]["text"]
            result.extend(
                _result(
                    reader, block["toolCallId"], output, block.get("isError", False)
                )
            )
        return result
    return []
