"""Shared message normalization and prefix-comparison helpers."""

import hashlib
import json
import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

IMAGE_PLACEHOLDER = "<|img|><|imgpad|><|endofimg|>"


def _image_ref(part: Dict[str, Any]) -> str | None:
    """Return the URL/data URI carried by an OpenAI image content block."""
    if part.get("type") not in {"image_url", "input_image"}:
        return None
    value = part.get("image_url") or part.get("url")
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str) or not value:
        raise ValueError(f"Image content block is missing image_url.url: {part!r}")
    return value


def extract_image_refs(messages: List[Any]) -> List[str]:
    """Extract image references from OpenAI messages in prompt order."""
    refs: List[str] = []
    for message in messages:
        content = (
            message.get("content")
            if isinstance(message, dict)
            else getattr(message, "content", None)
        )
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and (ref := _image_ref(part)) is not None:
                refs.append(ref)
    return refs


def _image_prefix_marker(ref: str) -> str:
    digest = hashlib.sha256(ref.encode("utf-8")).hexdigest()
    return f"<image:{digest}>"


def _parse_tool_call_args(args) -> dict:
    """Parse tool call arguments to a dict for structural comparison."""
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning(
                "Failed to parse tool call arguments as JSON: %s, args=%r", e, args
            )
    return {"__raw__": args}


def _tool_call_args_match(args_a: dict, args_b: dict) -> bool:
    """Check if two arg dicts match on their shared keys (intersection match).

    Only compares keys present in both dicts. Keys unique to either side are ignored,
    allowing clients to add/remove default parameters.
    """
    common_keys = set(args_a.keys()) & set(args_b.keys())
    return all(args_a[k] == args_b[k] for k in common_keys)


def _tool_calls_match(stored_calls: list, incoming_calls: list) -> bool:
    """Check if stored tool_calls match incoming via bipartite greedy matching.

    Handles: different ordering of parallel tool calls, different tool_call IDs,
    and client adding/removing default parameters.
    """
    if not stored_calls and not incoming_calls:
        return True
    if len(stored_calls) != len(incoming_calls):
        return False

    used = [False] * len(incoming_calls)
    for s_call in stored_calls:
        s_name = s_call.get("function", {}).get("name", "")
        s_args = _parse_tool_call_args(
            s_call.get("function", {}).get("arguments", "{}")
        )
        matched = False
        for j, i_call in enumerate(incoming_calls):
            if used[j]:
                continue
            i_name = i_call.get("function", {}).get("name", "")
            if s_name != i_name:
                continue
            i_args = _parse_tool_call_args(
                i_call.get("function", {}).get("arguments", "{}")
            )
            if _tool_call_args_match(s_args, i_args):
                used[j] = True
                matched = True
                break
        if not matched:
            return False
    return True


def message_content_to_str(content) -> str:
    """Flatten OpenAI content while preserving image positions as VE markers."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif isinstance(item, dict) and _image_ref(item) is not None:
                parts.append(IMAGE_PLACEHOLDER)
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return str(content)


def message_content_to_prefix_str(content) -> str:
    """Normalize content for prefix matching, including image identity."""
    if content is None:
        return ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", "").strip())
            elif isinstance(item, dict) and (ref := _image_ref(item)) is not None:
                parts.append(_image_prefix_marker(ref))
            elif isinstance(item, str):
                parts.append(item.strip())
        return "\n\n".join(parts).strip()
    if isinstance(content, str):
        return content.strip()
    return str(content).strip()


def messages_match_for_prefix(
    stored: Dict[str, Any],
    incoming: Dict[str, Any],
) -> bool:
    """Return whether two messages match under the old prefix semantics."""
    if stored.get("role", "") != incoming.get("role", ""):
        return False

    think_1 = stored.get("reasoning_content", "")
    think_2 = incoming.get("reasoning_content", "")
    if think_1 is None:
        think_1 = ""
    if think_2 is None:
        think_2 = ""
    if think_1.strip() != think_2.strip():
        return False

    if message_content_to_prefix_str(
        stored.get("content")
    ) != message_content_to_prefix_str(incoming.get("content")):
        return False

    # Compare tool_calls on assistant messages (ignore tool_call_id, handle ordering & defaults)
    # stored_calls = stored.get("tool_calls") or []
    # incoming_calls = incoming.get("tool_calls") or []
    # if not _tool_calls_match(stored_calls, incoming_calls):
    #     return False

    # For tool result messages, tool_call_id is ignored (content + role already compared above)
    return True
