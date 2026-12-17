"""Read one complete streamed rubric response without hiding partial output."""

import json
import urllib.error

MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class IncompleteJudgeStream(urllib.error.URLError):
    """A connection ended before a complete, admissible result was received."""


async def read_chat_completion(response):
    message = {"role": "assistant"}
    text, reasoning, tools = [], [], {}
    identity, model, usage, finish = None, None, None, None
    data, received = [], 0
    done = False
    async for line in response.aiter_lines():
        received += len(line.encode("utf-8"))
        if received > MAX_RESPONSE_BYTES:
            raise urllib.error.URLError("Judge stream exceeded its response bound")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
            continue
        if line or not data:
            continue
        raw, data = "\n".join(data), []
        if raw == "[DONE]":
            done = True
            break
        try:
            event = json.loads(raw)
            if not isinstance(event, dict) or event.get("error"):
                raise ValueError("provider returned a streaming error")
            for key, previous in (("id", identity), ("model", model)):
                if previous is not None and event.get(key, previous) != previous:
                    raise ValueError("stream changed completion identity")
            identity = event.get("id", identity)
            model = event.get("model", model)
            if event.get("usage") is not None:
                usage = event["usage"]
            for choice in event.get("choices", []):
                if choice.get("index") != 0:
                    raise ValueError("unexpected Judge choice")
                delta = choice.get("delta") or {}
                if delta.get("role") not in (None, "assistant"):
                    raise ValueError("unexpected Judge response role")
                if finish is not None:
                    # LiteLLM's usage trailer may retain choice zero with a
                    # nullable, empty delta. It is accounting, not new output.
                    if (
                        event.get("usage") is None
                        or choice.get("finish_reason") not in (None, finish)
                        or any(
                            value not in (None, "", [], {})
                            for key, value in delta.items()
                            if key != "role"
                        )
                    ):
                        raise ValueError("Judge output followed its terminal receipt")
                    continue
                for key, target in (
                    ("content", text),
                    ("reasoning_content", reasoning),
                ):
                    if delta.get(key) is not None:
                        if not isinstance(delta[key], str):
                            raise ValueError("invalid Judge text delta")
                        target.append(delta[key])
                for call in delta.get("tool_calls") or []:
                    index = call.get("index")
                    if type(index) is not int or not 0 <= index < 16:
                        raise ValueError("invalid Judge tool index")
                    tool = tools.setdefault(
                        index,
                        {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if call.get("type", "function") != "function":
                        raise ValueError("invalid Judge tool type")
                    if call.get("id"):
                        if tool["id"] and tool["id"] != call["id"]:
                            raise ValueError("stream changed tool identity")
                        tool["id"] = call["id"]
                    for key in ("name", "arguments"):
                        value = call.get("function", {}).get(key)
                        if value is not None:
                            if not isinstance(value, str):
                                raise ValueError("invalid Judge tool delta")
                            tool["function"][key] += value
                finish = choice.get("finish_reason")
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise urllib.error.URLError("Invalid Judge completion stream") from error
    if not done or finish is None or data:
        raise IncompleteJudgeStream("Judge stream ended before its terminal receipt")
    message["content"] = "".join(text) if text else None
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tools:
        if sorted(tools) != list(range(len(tools))):
            raise urllib.error.URLError("Judge stream omitted a tool call")
        message["tool_calls"] = [tools[i] for i in sorted(tools)]
    return json.dumps(
        {
            "id": identity,
            "model": model,
            "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": usage,
        },
        ensure_ascii=False,
    ).encode("utf-8")
