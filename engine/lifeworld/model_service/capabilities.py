"""Capabilities of the current isolated model route, before protocol conversion.

The route performs inference only. A provider's ordinary text must never stand
in for a server-executed search. Client function tools and their history remain
unchanged; their names alone do not imply a hosted capability.
"""

from fastapi import HTTPException


def declared_tool_surface(body):
    """Small declaration receipt, not a claim that a tool has connected or run."""
    tools = body.get("tools")
    pending = [("", value) for value in tools] if isinstance(tools, list) else []
    names, count = [], 0
    while pending:
        prefix, tool = pending.pop()
        if not isinstance(tool, dict):
            continue
        kind = tool.get("type")
        if kind == "namespace" and isinstance(tool.get("tools"), list):
            namespace = tool.get("name")
            child_prefix = (
                prefix + (namespace if isinstance(namespace, str) else "?") + "."
            )
            pending.extend((child_prefix, value) for value in tool["tools"])
            continue
        count += 1
        function = tool.get("function")
        name = (
            function.get("name")
            if isinstance(function, dict)
            else tool.get("name", kind)
        )
        if len(names) < 512 and isinstance(name, str):
            names.append((prefix + name)[:256])
    return {
        "scope": "request_declaration",
        "tool_count": count,
        "names": sorted(names),
        "names_complete": len(names) == count,
    }


def _hosted_web_tool(value):
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    return isinstance(kind, str) and any(
        kind == name or kind.startswith(name + "_")
        for name in ("web_search", "web_fetch")
    )


def validate_request_capabilities(body):
    """Reject unsupported hosted tools without rewriting the model request."""
    tools = body.get("tools")
    pending = list(tools) if isinstance(tools, list) else []
    unsupported = body.get("web_search_options") is not None or _hosted_web_tool(
        body.get("tool_choice")
    )
    while pending:
        tool = pending.pop()
        if _hosted_web_tool(tool):
            unsupported = True
            break
        # Responses namespaces contain tools, not arbitrary user message data.
        if isinstance(tool, dict) and tool.get("type") == "namespace":
            nested = tool.get("tools")
            if isinstance(nested, list):
                pending.extend(nested)
    if unsupported:
        raise HTTPException(
            400,
            {
                "code": "unsupported_model_capability",
                "capability": "hosted_web_access",
                "message": "This model endpoint does not provide web search or web fetch. "
                "Remove the hosted web tool declaration; use the available application tools.",
            },
        )
