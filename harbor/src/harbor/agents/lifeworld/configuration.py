"""Pinned native client configurations; model keys stay in scoped environment variables."""

from __future__ import annotations

from typing import Literal

from harbor_cua.model_budget import (
    PROVIDER_ID,
    PROVIDER_LABEL,
    opencode_token_budget,
    validate_token_limits,
)

VERSIONS = {
    "codex": "0.153.4",
    "opencode": "1.18.31",
    "openhands-sdk": "1.49.2",
    "openclaw": "2026.4.15",
    "dsh": "0.1.0-rc.7",
}
PROTOCOLS: dict[str, Literal["responses", "anthropic", "openai"]] = {
    "codex": "responses",
    "opencode": "anthropic",
    "openhands-sdk": "openai",
    "openclaw": "anthropic",
    "dsh": "anthropic",
}
IMPORTS = {
    "codex": "harbor.agents.lifeworld.adapters:LifeWorldCodex",
    "opencode": "harbor.agents.lifeworld.adapters:LifeWorldOpenCode",
    "openhands-sdk": "harbor.agents.lifeworld.adapters:LifeWorldOpenHands",
    "openclaw": "harbor.agents.lifeworld.extended:LifeWorldOpenClaw",
    "dsh": "harbor.agents.lifeworld.extended:LifeWorldDSH",
}
STATE_NAMES = {
    "claude-code": "Claude",
    "codex": "Codex",
    "opencode": "opencode",
    "openhands-sdk": "OpenHands",
    "openclaw": "OpenClaw",
    "dsh": "DSH",
}


def state_directory_name(name, import_path):
    if import_path == "harbor.agents.lifeworld.claude:LifeWorldClaude":
        return "Claude"
    identity = next(
        (key for key, value in IMPORTS.items() if value == import_path), name
    )
    return STATE_NAMES.get(identity)


def opencode_config(
    model: str,
    base_url: str,
    servers: list[dict],
    *,
    token_limits: dict,
    compaction_plugin: str | None = None,
) -> dict:
    """OpenCode server configuration.

    ``compaction_plugin`` is the guest path of opencode_compaction_plugin.mjs;
    it bounds the reasoning OpenCode inlines into its history summary request
    (v3.6 I-8).
    """
    limits = validate_token_limits(token_limits)
    budget = opencode_token_budget(limits["context_window"], limits["max_output_tokens"])
    mcp = {}
    for server in servers:
        if server["transport"] == "stdio":
            mcp[server["name"]] = {
                "type": "local",
                "command": [server["command"], *server["args"]],
                "enabled": True,
                "timeout": 360000,
            }
        elif server["transport"] in {"sse", "streamable-http"}:
            mcp[server["name"]] = {
                "type": "remote",
                "url": server["url"],
                "enabled": True,
                "timeout": 360000,
            }
        else:
            raise ValueError("unsupported OpenCode MCP transport")
    plugin = (
        {
            "plugin": [
                [
                    "file://" + compaction_plugin,
                    {"budget": budget["summary_reasoning_chars"]},
                ]
            ]
        }
        if compaction_plugin
        else {}
    )
    return {
        **plugin,
        "model": PROVIDER_ID + "/" + model,
        "small_model": PROVIDER_ID + "/" + model,
        "share": "disabled",
        "autoupdate": False,
        # v3.6 I-8: compact while a whole extra turn still fits upstream.
        "compaction": {"auto": True, "prune": True, "reserved": budget["compaction_reserved"]},
        "provider": {
            PROVIDER_ID: {
                "npm": "@ai-sdk/anthropic",
                "name": PROVIDER_LABEL,
                "options": {
                    "baseURL": base_url.rstrip("/").removesuffix("/v1") + "/v1",
                    "apiKey": "{env:DESKTOP_MODEL_API_KEY}",
                    "timeout": 900000,
                },
                "models": {
                    model: {
                        "name": model,
                        "limit": {
                            "context": budget["context_window"],
                            "input": budget["input_limit"],
                            "output": budget["max_output_tokens"],
                        },
                        "modalities": {"input": ["text", "image"], "output": ["text"]},
                    }
                },
            }
        },
        "permission": {
            "*": "allow",
            "webfetch": "deny",
            "websearch": "deny",
        },
        "mcp": mcp,
    }
