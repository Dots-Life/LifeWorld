"""Adapt current provider message envelopes for the shared CUA text export."""

from copy import deepcopy
import json
from typing import Any


def _anthropic_typed_tool(tool):
    # Native hosted tools declare their type and name at the top level, with
    # no function schema. Chat function/custom tools nest their definitions;
    # Responses tools are handled separately by the explicit input envelope.
    return (
        isinstance(tool, dict)
        and isinstance(tool.get("type"), str)
        and tool["type"] not in {"", "function", "custom"}
        and isinstance(tool.get("name"), str)
        and bool(tool["name"])
        and "function" not in tool
    )


def _anthropic_content(parts):
    if isinstance(parts, str):
        return parts
    result = []
    for block in parts:
        if block.get("type") == "image":
            source = block["source"]
            if source["type"] == "base64":
                result.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:"
                            + source["media_type"]
                            + ";base64,"
                            + source["data"]
                        },
                    }
                )
            elif source["type"] == "url":
                result.append(
                    {"type": "image_url", "image_url": {"url": source["url"]}}
                )
            else:
                raise ValueError("Unsupported Anthropic image source")
        else:
            # Documents, signed thinking and other native blocks retain their
            # entire contents, even when a text-only viewer cannot render them.
            result.append(deepcopy(block))
    return result


def _anthropic_messages(messages):
    converted = []
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            converted.append(deepcopy(message))
            continue
        row = {**deepcopy(message), "content": []}
        for block in content:
            kind = block["type"]
            if kind == "tool_use":
                row.setdefault("tool_calls", []).append(
                    {
                        "id": block["id"],
                        "type": "function",
                        "function": {
                            "name": block["name"],
                            "arguments": json.dumps(block["input"], ensure_ascii=False),
                        },
                    }
                )
            elif kind == "tool_result":
                if row["content"] or row.get("tool_calls"):
                    converted.append(row)
                    row = {"role": message["role"], "content": []}
                result = {
                    "role": "tool",
                    "tool_call_id": block["tool_use_id"],
                    "content": _anthropic_content(block.get("content", [])),
                }
                if "is_error" in block:
                    result["is_error"] = block["is_error"]
                converted.append(result)
            else:
                row["content"].extend(_anthropic_content([block]))
        if row["content"] or row.get("tool_calls"):
            converted.append(row)
    return converted


def _responses_messages(items):
    if isinstance(items, str):
        return [{"role": "user", "content": items}]
    converted = []
    for item in items:
        kind = item.get("type", "message")
        if kind == "message":
            row = deepcopy(item)
            row.pop("type", None)
            content = row.get("content", [])
            if isinstance(content, list):
                for block in content:
                    if block.get("type") in {"input_text", "output_text"}:
                        block["type"] = "text"
                    elif block.get("type") == "input_image":
                        block["type"] = "image_url"
                        if isinstance(block.get("image_url"), str):
                            block["image_url"] = {"url": block["image_url"]}
            converted.append(row)
        elif kind == "function_call":
            converted.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "id": item["call_id"],
                            "function": {
                                "name": item["name"],
                                "arguments": item["arguments"],
                            },
                        }
                    ],
                }
            )
        elif kind == "function_call_output":
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": item["call_id"],
                    "content": deepcopy(item["output"]),
                }
            )
        else:
            # Preserve provider-native reasoning and hosted-tool evidence.
            converted.append({"role": "assistant", "content": [deepcopy(item)]})
    return converted


def _gemini_content_blocks(parts):
    content = []
    for part in parts:
        if not isinstance(part, dict):
            content.append(deepcopy(part))
            continue
        if "text" in part and isinstance(part["text"], str):
            content.append({"type": "text", "text": part["text"]})
        elif "inline_data" in part or "inlineData" in part:
            inline = part.get("inline_data") or part.get("inlineData") or {}
            mime = inline.get("mime_type") or inline.get("mimeType") or ""
            data = inline.get("data") or ""
            if isinstance(mime, str) and mime.startswith("image/") and isinstance(data, str):
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{data}"},
                    }
                )
            else:
                content.append(deepcopy(part))
        elif "file_data" in part or "fileData" in part:
            file_data = part.get("file_data") or part.get("fileData") or {}
            mime = file_data.get("mime_type") or file_data.get("mimeType") or ""
            uri = file_data.get("file_uri") or file_data.get("fileUri") or ""
            if isinstance(mime, str) and mime.startswith("image/") and isinstance(uri, str) and uri:
                content.append({"type": "image_url", "image_url": {"url": uri}})
            else:
                content.append(deepcopy(part))
        else:
            content.append(deepcopy(part))
    return content


def _gemini_system_message(instruction):
    if isinstance(instruction, str):
        return {"role": "system", "content": instruction}
    if isinstance(instruction, dict):
        parts = instruction.get("parts")
        if isinstance(parts, list):
            blocks = _gemini_content_blocks(parts)
            if len(blocks) == 1 and isinstance(blocks[0], dict) and blocks[0].get("type") == "text":
                return {"role": "system", "content": blocks[0]["text"]}
            return {"role": "system", "content": blocks}
    return {"role": "system", "content": deepcopy(instruction)}


def _gemini_messages(contents):
    converted = []
    for item in contents:
        if not isinstance(item, dict):
            raise ValueError("Invalid Gemini content item")
        raw_role = item.get("role") or "user"
        if raw_role == "model":
            role = "assistant"
        elif raw_role in {"function", "tool"}:
            role = "tool"
        else:
            role = raw_role
        parts = item.get("parts") or []
        if not isinstance(parts, list):
            raise ValueError("Invalid Gemini content parts")
        row: dict[str, Any] = {"role": role, "content": []}
        reasoning_parts: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                row["content"].append(deepcopy(part))
                continue
            if part.get("thought") is True and isinstance(part.get("text"), str):
                reasoning_parts.append(part["text"])
            elif "function_call" in part or "functionCall" in part:
                fc = part.get("function_call") or part.get("functionCall")
                if not isinstance(fc, dict) or not isinstance(fc.get("name"), str):
                    raise ValueError("Invalid Gemini function_call part")
                args = fc.get("args", {})
                arguments = (
                    args
                    if isinstance(args, str)
                    else json.dumps(args, ensure_ascii=False)
                )
                row.setdefault("tool_calls", []).append(
                    {
                        "id": fc.get("id") or part.get("id") or "",
                        "type": "function",
                        "function": {
                            "name": fc["name"],
                            "arguments": arguments,
                        },
                    }
                )
            elif "function_response" in part or "functionResponse" in part:
                if row["content"] or row.get("tool_calls") or reasoning_parts:
                    if reasoning_parts:
                        row["reasoning_content"] = "\n".join(reasoning_parts)
                        reasoning_parts = []
                    if not row["content"]:
                        row["content"] = None
                    converted.append(row)
                    row = {"role": role, "content": []}
                fr = part.get("function_response") or part.get("functionResponse")
                if not isinstance(fr, dict):
                    raise ValueError("Invalid Gemini function_response part")
                payload = fr.get("response")
                content_val = (
                    payload
                    if isinstance(payload, str)
                    else json.dumps(payload, ensure_ascii=False)
                )
                tool_msg: dict[str, Any] = {
                    "role": "tool",
                    "tool_call_id": fr.get("id") or "",
                    "content": content_val,
                }
                if isinstance(fr.get("name"), str) and fr["name"]:
                    tool_msg["name"] = fr["name"]
                converted.append(tool_msg)
            else:
                row["content"].extend(_gemini_content_blocks([part]))
        if reasoning_parts:
            row["reasoning_content"] = "\n".join(reasoning_parts)
        if row["content"] or row.get("tool_calls") or row.get("reasoning_content"):
            if not row["content"]:
                row["content"] = None
            converted.append(row)
    return converted


def _gemini_tools(raw_tools):
    tools = []
    for entry in raw_tools:
        if not isinstance(entry, dict):
            raise ValueError("Invalid Gemini tool description")
        decls = entry.get("function_declarations")
        if decls is None:
            decls = entry.get("functionDeclarations")
        if decls is not None:
            if not isinstance(decls, list):
                raise ValueError("Invalid Gemini function_declarations")
            for decl in decls:
                if not isinstance(decl, dict) or not isinstance(decl.get("name"), str):
                    raise ValueError("Invalid Gemini function declaration")
                tools.append({"type": "function", "function": deepcopy(decl)})
        extra = {
            k: deepcopy(v)
            for k, v in entry.items()
            if k not in {"function_declarations", "functionDeclarations"}
        }
        if extra:
            tools.append(extra)
    return tools


def provider_conversation(record):
    """Use the last actual provider attempt and its associated model response.

    The current LiteLLM gateways send Chat messages to OpenAI-compatible
    providers, native Messages to Anthropic, Responses inputs to OpenAI
    Responses, or native generateContent contents to Gemini. No client-side
    transcript is mistaken for the transformed prompt the provider actually
    received.
    """
    attempts = record["provider_attempts"]
    if not attempts:
        return None
    attempt = attempts[-1]
    request = attempt["request"]
    is_gemini = isinstance(request.get("contents"), list)
    if (
        "input" not in request
        and not isinstance(request.get("messages"), list)
        and not is_gemini
    ):
        raise ValueError("Provider conversation requires a recorded messages request")
    response = None
    for event in record["events"]:
        if (
            event["kind"] in {"success", "cancelled"}
            and event.get("litellm_call_id") == attempt["litellm_call_id"]
            and isinstance(event.get("response"), dict)
        ):
            response = event["response"]
    # Identify the recorded provider envelope, not the original client route:
    # a Messages client can have its request translated to OpenAI Chat or Gemini
    # generateContent. Native typed tools also identify Anthropic requests with
    # no system or function tools, even when the provider response has been
    # normalized or is absent after failure.
    native = (
        not is_gemini
        and (
            "system" in request
            or any(
                isinstance(tool, dict)
                and ("input_schema" in tool or _anthropic_typed_tool(tool))
                for tool in request.get("tools", [])
            )
            or (response is not None and response.get("type") == "message")
        )
    )
    if is_gemini:
        messages = []
        sys_inst = request.get("system_instruction")
        if sys_inst is None:
            sys_inst = request.get("systemInstruction")
        if sys_inst is not None:
            messages.append(_gemini_system_message(sys_inst))
        messages.extend(_gemini_messages(request["contents"]))
        tools = _gemini_tools(request.get("tools", []))
    elif "input" in request:
        messages = _responses_messages(request["input"])
        if request.get("instructions"):
            messages.insert(
                0, {"role": "system", "content": deepcopy(request["instructions"])}
            )
        tools = []
        for tool in request.get("tools", []):
            if tool.get("type") == "function":
                tools.append(
                    {
                        "type": "function",
                        "function": {
                            k: deepcopy(v) for k, v in tool.items() if k != "type"
                        },
                    }
                )
            else:
                tools.append(deepcopy(tool))
    elif native:
        messages = []
        if "system" in request:
            messages.append({"role": "system", "content": deepcopy(request["system"])})
        messages.extend(_anthropic_messages(request["messages"]))
        tools = []
        for tool in request.get("tools", []):
            if not isinstance(tool, dict):
                raise ValueError("Invalid provider-native tool description")
            if "input_schema" not in tool:
                if not _anthropic_typed_tool(tool):
                    raise ValueError("Invalid provider-native tool description")
                tools.append(deepcopy(tool))
                continue
            definition = {
                k: deepcopy(v) for k, v in tool.items() if k != "input_schema"
            }
            definition["parameters"] = deepcopy(tool["input_schema"])
            tools.append({"type": "function", "function": definition})
    else:
        messages, tools = (
            deepcopy(request["messages"]),
            deepcopy(request.get("tools", [])),
        )
    assistant: dict[str, Any] | None = None
    usage = None
    if response is not None:
        if "choices" in response:
            choices = response["choices"]
            if (
                not choices
                or any(not isinstance(c, dict) or not isinstance(c.get("message"), dict) for c in choices)
            ):
                raise ValueError(
                    "CUA export requires exactly one recorded assistant completion"
                )
            if len(choices) == 1:
                assistant = deepcopy(choices[0]["message"])
            elif (request.get("n") in (None, 1)) and all(
                c["message"].get("role", "assistant") == "assistant" for c in choices
            ):
                # LiteLLM's Responses-API-to-ChatCompletion bridge splits a single
                # assistant turn containing both text and tool_calls into multiple
                # choices (index 0: text/reasoning, index 1+: tool_calls).
                merged: dict[str, Any] = {"role": "assistant", "content": None}
                text_parts: list[str] = []
                list_parts: list[Any] = []
                tool_calls: list[Any] = []
                reasoning_parts: list[str] = []
                reasoning_items: list[Any] = []
                for c in choices:
                    msg = deepcopy(c["message"])
                    content = msg.get("content")
                    if isinstance(content, str) and content:
                        text_parts.append(content)
                    elif isinstance(content, list) and content:
                        list_parts.extend(content)
                    if msg.get("tool_calls"):
                        tool_calls.extend(msg["tool_calls"])
                    rc = msg.get("reasoning_content")
                    if isinstance(rc, str) and rc:
                        reasoning_parts.append(rc)
                    if msg.get("reasoning_items"):
                        reasoning_items.extend(msg["reasoning_items"])
                if list_parts:
                    merged["content"] = [
                        *({"type": "text", "text": t} for t in text_parts),
                        *list_parts,
                    ]
                elif text_parts:
                    merged["content"] = "\n".join(text_parts)
                if tool_calls:
                    merged["tool_calls"] = tool_calls
                if reasoning_parts:
                    merged["reasoning_content"] = "\n".join(reasoning_parts)
                if reasoning_items:
                    merged["reasoning_items"] = reasoning_items
                assistant = merged
            else:
                raise ValueError(
                    "CUA export requires exactly one recorded assistant completion"
                )
        elif response.get("object") == "response":
            values = _responses_messages(response["output"])
            assistant = {"role": "assistant", "content": []}
            for value in values:
                if value["role"] != "assistant":
                    raise ValueError(
                        "Responses output contains a non-assistant message"
                    )
                content = value.get("content")
                if isinstance(content, str):
                    assistant["content"].append({"type": "text", "text": content})
                elif content:
                    assistant["content"].extend(content)
                if value.get("tool_calls"):
                    assistant.setdefault("tool_calls", []).extend(value["tool_calls"])
        elif response.get("type") == "message":
            values = _anthropic_messages(
                [{"role": "assistant", "content": response["content"]}]
            )
            if len(values) != 1:
                raise ValueError("Native provider returned no single assistant message")
            assistant = values[0]
        elif "candidates" in response:
            candidates = response["candidates"]
            if (
                not isinstance(candidates, list)
                or len(candidates) != 1
                or not isinstance(candidates[0], dict)
                or not isinstance(candidates[0].get("content"), dict)
            ):
                raise ValueError(
                    "CUA export requires exactly one recorded assistant completion"
                )
            cand_content = deepcopy(candidates[0]["content"])
            cand_content.setdefault("role", "model")
            values = _gemini_messages([cand_content])
            if len(values) != 1 or values[0].get("role") != "assistant":
                raise ValueError("Native provider returned no single assistant message")
            assistant = values[0]
        else:
            raise ValueError("Unsupported provider response envelope")
        measured = response.get("usage")
        if not isinstance(measured, dict) and isinstance(response.get("usageMetadata"), dict):
            measured = response["usageMetadata"]
        if isinstance(measured, dict):
            if "prompt_tokens" in measured and "completion_tokens" in measured:
                usage = deepcopy(measured)
                usage.setdefault(
                    "total_tokens",
                    measured["prompt_tokens"] + measured["completion_tokens"],
                )
            elif "input_tokens" in measured and "output_tokens" in measured:
                incoming = (
                    measured["input_tokens"]
                    + measured.get("cache_read_input_tokens", 0)
                    + measured.get("cache_creation_input_tokens", 0)
                )
                usage = {
                    "prompt_tokens": incoming,
                    "completion_tokens": measured["output_tokens"],
                    "total_tokens": incoming + measured["output_tokens"],
                }
            elif (
                "promptTokenCount" in measured
                and "candidatesTokenCount" in measured
            ):
                prompt_tokens = measured["promptTokenCount"]
                completion_tokens = measured["candidatesTokenCount"]
                usage = {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": measured.get(
                        "totalTokenCount", prompt_tokens + completion_tokens
                    ),
                }
    return messages, tools, assistant, usage
