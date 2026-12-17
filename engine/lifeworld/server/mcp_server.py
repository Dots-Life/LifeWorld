"""MCP server (P0.1) — JSON-RPC 2.0 over stdio, MCP-protocol-compatible.

Wraps a WorldMCPService and speaks the subset of the Model Context Protocol that
matters for tool use: ``initialize``, ``tools/list``, ``tools/call`` (plus a
convenience ``shutdown``). One JSON message per line (newline-delimited JSON-RPC),
so any harness — or a shell one-liner — can drive it over a subprocess pipe.

We implement the framing ourselves (no external ``mcp`` dependency) so the demo
runs anywhere. The method names and result shapes follow MCP, so swapping in the
official SDK's stdio transport later is a drop-in replacement — the
WorldMCPService underneath is unchanged.

Message shapes:
    --> {"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
    <-- {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"...","serverInfo":{...}}}
    --> {"jsonrpc":"2.0","id":2,"method":"tools/list"}
    <-- {"jsonrpc":"2.0","id":2,"result":{"tools":[...]}}
    --> {"jsonrpc":"2.0","id":3,"method":"tools/call",
         "params":{"name":"travel.search_hotels","arguments":{"city":"dali"}}}
    <-- {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"..."}],
         "isError":false}}
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from .service import ToolError, WorldMCPService

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "lifeworld"


class MCPServer:
    def __init__(self, service: WorldMCPService):
        self.service = service

    # ---- request handling ----

    def handle(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one JSON-RPC request; return a response dict (or None for notifications)."""
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        # Notifications (no id) get no response.
        is_notification = "id" not in msg

        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": "0.1.0"},
                    "world": self.service.describe(),
                }
            elif method in ("notifications/initialized", "initialized"):
                return None
            elif method == "tools/list":
                result = {"tools": self.service.list_tools()}
            elif method == "tools/call":
                result = self._call(params)
            elif method in ("shutdown", "exit"):
                result = {"ok": True}
            else:
                return self._error(mid, -32601, f"method not found: {method}")
        except ToolError as e:
            # Tool-level errors are returned as a normal result with isError,
            # matching MCP semantics (the model sees the error and can recover).
            if method == "tools/call":
                return self._ok(mid, {
                    "content": [{"type": "text", "text": str(e)}], "isError": True})
            return self._error(mid, -32602, str(e))
        except Exception as e:  # noqa: BLE001
            return self._error(mid, -32603, f"internal error: {e}")

        if is_notification:
            return None
        return self._ok(mid, result)

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not name:
            raise ToolError("tools/call requires 'name'")
        result = self.service.call_tool(name, arguments)
        text = json.dumps(result, ensure_ascii=False, indent=2)
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        # If the result is an error dict, flag it.
        is_error = isinstance(result, dict) and "error" in result
        return {"content": content, "isError": bool(is_error),
                "structuredContent": result}

    @staticmethod
    def _ok(mid: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    @staticmethod
    def _error(mid: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    # ---- stdio loop ----

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Read newline-delimited JSON-RPC from stdin, write responses to stdout."""
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self._write(stdout, self._error(None, -32700, "parse error"))
                continue
            response = self.handle(msg)
            if response is not None:
                self._write(stdout, response)
            if msg.get("method") in ("shutdown", "exit"):
                break

    @staticmethod
    def _write(stdout: TextIO, obj: dict[str, Any]) -> None:
        stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        stdout.flush()
