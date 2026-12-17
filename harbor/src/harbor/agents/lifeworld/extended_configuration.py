"""Guest-only, offline launch composition for OpenClaw and DSH."""

import hashlib
from pathlib import PurePosixPath
import re

from harbor_cua.model_budget import (
    PROVIDER_ID,
    dsh_token_budget,
    native_token_budget,
    openclaw_token_budget,
)

from harbor_cua.guest_paths import CLIENT_ROOT

CLIENTS = (
    "dsh_runtime_entry.mjs",
    "persistent_runtime_client.mjs",
    "native_question_mcp.mjs",
    "openclaw_session_plugin.mjs",
    "openclaw.plugin.json",
)


def dsh_mcp_namespace(name):
    """Use DSH's native namespace contract without changing the application host."""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
        return name
    stem = re.sub(r"[^A-Za-z0-9_-]", "-", name).strip("-_") or "mcp"
    return stem[:15] + "-" + hashlib.sha256(name.encode()).hexdigest()[:16]


def mcp_config(servers):
    result = {}
    for server in servers:
        row = server.model_dump(exclude_none=True)
        name = row.pop("name")
        if name in result:
            raise ValueError("duplicate native MCP server name")
        transport = row.pop("transport")
        if transport == "stdio":
            result[name] = {
                "command": row["command"],
                "args": row.get("args", []),
                "env": row.get("env", {}),
            }
        elif transport == "streamable-http":
            result[name] = {"url": row["url"], "headers": row.get("headers", {})}
        else:
            raise ValueError("OpenClaw/DSH requires stdio or streamable-http MCP")
    return result


def runtime_configuration(
    harness,
    *,
    model,
    base_url,
    cwd,
    directory,
    servers,
    vision,
    gateway_token,
    system_instructions,
    context_window,
    max_tokens,
):
    budget = native_token_budget(context_window, max_tokens)
    endpoint = base_url.rstrip("/").removesuffix("/v1")
    mcp = mcp_config(servers)
    if (
        not PurePosixPath(cwd).is_absolute()
        or not PurePosixPath(directory).is_absolute()
    ):
        raise ValueError("native runtime directories must be absolute guest paths")
    if harness == "openclaw":
        claw = openclaw_token_budget(context_window, max_tokens)
        return {
            "gateway": {
                "mode": "local",
                "bind": "loopback",
                "port": 18789,
                "auth": {"mode": "token", "token": gateway_token},
            },
            "agents": {
                "defaults": {
                    "workspace": cwd,
                    "skipBootstrap": True,
                    "model": {"primary": PROVIDER_ID + "/" + model},
                    # pi-ai falls back to min(model.maxTokens, 32000) unless
                    # the request carries an explicit output budget.
                    "models": {
                        PROVIDER_ID + "/" + model: {
                            "params": {"maxTokens": claw["max_output_tokens"]}
                        }
                    },
                    # Compaction triggers at window - reserveTokensFloor - 4000,
                    # a quarter-window before the tool-loop overflow guard.
                    "compaction": {"reserveTokensFloor": claw["compaction_reserve"]},
                    # v3.6 I-8: replace screenshots in tool results older than
                    # the last few assistant turns with a text marker once the
                    # estimate passes 30% of the window. OpenClaw only prunes
                    # from a session's second attempt (cache-ttl touch), which
                    # is exactly where overflow retries ran out of room.
                    "contextPruning": {
                        "mode": "cache-ttl",
                        "ttl": "1ms",
                        "keepLastAssistants": 4,
                        "softTrimRatio": 0.3,
                        "hardClearRatio": 0.5,
                    },
                    "heartbeat": {"every": "0m"},
                    "timeoutSeconds": 36000,
                }
            },
            "models": {
                "mode": "replace",
                "providers": {
                    PROVIDER_ID: {
                        "baseUrl": endpoint,
                        "apiKey": {
                            "source": "env",
                            "provider": "default",
                            "id": "DESKTOP_MODEL_API_KEY",
                        },
                        "api": "anthropic-messages",
                        "models": [
                            {
                                "id": model,
                                "name": model,
                                "input": ["text", "image"] if vision else ["text"],
                                # The tool-loop guard reads contextWindow
                                # (x4 chars x0.9); compaction and pruning read
                                # contextTokens first (v3.6 I-8).
                                "contextWindow": claw["guard_window"],
                                "contextTokens": claw["input_budget"],
                                "maxTokens": claw["max_output_tokens"],
                            }
                        ],
                    }
                },
            },
            "tools": {
                "profile": "full",
                "exec": {"host": "gateway", "security": "full", "ask": "off"},
                "deny": ["web_search", "web_fetch", "browser"],
            },
            "browser": {"enabled": False},
            # The pinned Gateway excludes enabled-only channel configurations
            # from startup discovery. Declare the real local account so the
            # plugin's Gateway methods load before any Agent input is accepted.
            "channels": {
                "desktop-session": {
                    "enabled": True,
                    "accounts": {"default": {"enabled": True}},
                }
            },
            "discovery": {"mdns": {"mode": "off"}, "wideArea": {"enabled": False}},
            "update": {"checkOnStart": False},
            "plugins": {
                "allow": ["desktop-session"],
                "slots": {"memory": "none"},
                "load": {"paths": [CLIENT_ROOT + "/openclaw_session_plugin.mjs"]},
                "entries": {
                    "desktop-session": {
                        "enabled": True,
                        "config": {"instructions": system_instructions},
                    },
                    "memory-core": {"enabled": False},
                },
            },
            "mcp": {"servers": mcp},
        }
    if harness != "dsh":
        raise ValueError("unsupported persistent runtime")
    if "desktop-contact" in mcp:
        raise ValueError("DSH desktop-contact MCP name is reserved for user questions")
    dsh = dsh_token_budget(context_window, max_tokens)
    plugins = [
        {"id": "server", "name": "@deepseek-ai/dsh-sdk-jsonrpc-server"},
        {
            "id": "agent",
            "name": "@deepseek-ai/dsh-agent-spine-demo",
            "config": {
                "workspaceContext": {"maxBytes": 65536},
                "persona": system_instructions,
                "skills": {"enabled": False},
            },
        },
        {
            "id": "model",
            "name": "@deepseek-ai/dsh-llm-pi-ai",
            "config": {
                "providers": {
                    PROVIDER_ID: {
                        "api": "anthropic-messages",
                        "baseURL": endpoint,
                        "apiKeyEnv": "DESKTOP_MODEL_API_KEY",
                        "streamIdleTimeoutMs": 900000,
                        "retryPolicy": {
                            "mode": "normal",
                            "maxRetries": 5,
                            "backoff": {
                                "initialDelayMs": 1000,
                                "maxDelayMs": 15000,
                                "jitterRatio": 0.2,
                            },
                        },
                        "models": [
                            {
                                "id": model,
                                "name": model,
                                # dsh-compaction-basic compacts at
                                # floor(contextWindow * 0.8) of this input share,
                                # leaving 20% (> maxTokens) before clamping.
                                "contextWindow": dsh["input_budget"],
                                "maxTokens": dsh["max_output_tokens"],
                                "input": ["text", "image"] if vision else ["text"],
                            }
                        ],
                    }
                }
            },
        },
        {
            "id": "sessions",
            "name": "@deepseek-ai/dsh-session-persistence-jsonl",
            "config": {"root": directory + "/sessions"},
        },
        {"id": "checkpoints", "name": "@deepseek-ai/dsh-session-checkpoint-policy"},
        {"id": "subprocess", "name": "@deepseek-ai/dsh-subprocess-local"},
        {"id": "bash", "name": "@deepseek-ai/dsh-bash-local", "config": {"cwd": cwd}},
        {"id": "files", "name": "@deepseek-ai/dsh-fs-local", "config": {"cwd": cwd}},
        {"id": "images", "name": "@deepseek-ai/dsh-attachment-local"},
        {"id": "file-tools", "name": "@deepseek-ai/dsh-tool-fs"},
        {"id": "token-meter", "name": "@deepseek-ai/dsh-token-meter"},
        {"id": "tool-pruner", "name": "@deepseek-ai/dsh-compaction-tool-result-pruner"},
        {"id": "compaction", "name": "@deepseek-ai/dsh-compaction-basic"},
        {"id": "schedule", "name": "@deepseek-ai/dsh-schedule"},
    ]
    mcp["desktop-contact"] = {
        "command": "/usr/local/bin/node",
        "args": [CLIENT_ROOT + "/native_question_mcp.mjs"],
        # Read at native process startup, after the outer bridge owns the socket.
        "env": {"DESKTOP_SESSION_SOCKET": directory + "/session.sock"},
    }
    namespaces = {name: dsh_mcp_namespace(name) for name in mcp}
    if len(set(namespaces.values())) != len(namespaces):
        raise ValueError("DSH MCP namespace collision")
    for name, server in mcp.items():
        namespace = namespaces[name]
        plugins.append(
            {
                "id": "mcp-" + namespace,
                "name": "@deepseek-ai/dsh-mcp-client",
                "config": {
                    "serverName": namespace,
                    "transport": "stdio" if "command" in server else "streamable-http",
                    **server,
                    "failOnStartupError": True,
                    "toolCallTimeoutMs": 360000,
                },
            }
        )
    return plugins
