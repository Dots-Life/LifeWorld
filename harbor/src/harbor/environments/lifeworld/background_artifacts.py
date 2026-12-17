"""Retain bounded user-created background logs from a frozen desktop cut."""

import base64
from hashlib import sha256
import json
from pathlib import Path
import re

PATH = re.compile(
    r"/(?:tmp|home/user)/[^\s\"'`$<>;|&(){}]+\.(?:log|out|sh|py)(?=[\s\"'`;|&)]|$)"
)
MAXIMUM = 256 * 1024


def command_paths(directory):
    paths = {}
    for name in ("native-events.jsonl", "claude-code.events.jsonl"):
        source = Path(directory) / name
        if not source.exists():
            continue
        with source.open() as stream:
            for line in stream:
                if not line.endswith("\n"):
                    continue
                event = json.loads(line)
                params = event.get("params") or {}
                commands = []
                item = params.get("item") or {}
                if item.get("type") == "commandExecution":
                    commands.append(item.get("command"))
                part = (params.get("properties") or {}).get("part") or {}
                if part.get("type") == "tool":
                    commands.append(
                        ((part.get("state") or {}).get("input") or {}).get("command")
                    )
                # OpenHands embeds an event object; OpenClaw's Gateway uses
                # "event" for its event name. Only the former carries actions.
                if event.get("method") == "event" and isinstance(
                    params.get("event"), dict
                ):
                    action = params["event"].get("action") or {}
                    commands.append(action.get("command"))
                if (
                    event.get("method") == "openclaw/hook"
                    and params.get("name") == "before_tool_call"
                ):
                    fact = params.get("event") or {}
                    if fact.get("toolName") == "exec":
                        commands.append((fact.get("params") or {}).get("command"))
                if (
                    event.get("method") == "dsh/event"
                    and params.get("method") == "session.event"
                ):
                    fact = (params.get("params") or {}).get("event") or {}
                    data = fact.get("data") or {}
                    if fact.get("type") == "tool/call" and data.get("name") == "bash":
                        arguments = data.get("arguments") or {}
                        if isinstance(arguments, str):
                            arguments = json.loads(arguments)
                        if isinstance(arguments, dict):
                            commands.append(arguments.get("command"))
                if event.get("type") == "assistant":
                    for block in (event.get("message") or {}).get("content", []):
                        if (
                            block.get("type") == "tool_use"
                            and block.get("name") == "Bash"
                        ):
                            commands.append((block.get("input") or {}).get("command"))
                for command in commands:
                    if not isinstance(command, str):
                        continue
                    for match in PATH.finditer(command):
                        value = match.group()
                        if (
                            len(value) <= 4096
                            and not any(
                                ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value
                            )
                            and all(
                                p not in {"", ".", ".."} for p in value.split("/")[1:]
                            )
                        ):
                            paths.pop(value, None)
                            paths[value] = None
    # Prioritize the last commands; never infer a path from reasoning or user text.
    return list(paths)[-32:]


async def collect_background_artifacts(directory, capture):
    directory = Path(directory)
    destination = directory / "native-background-files.json"
    if destination.exists():
        return
    records = []
    for path in command_paths(directory):
        result = await capture(path, MAXIMUM)
        row = {
            "path": path,
            "status": result["status"],
            "size_bytes": result["size_bytes"],
        }
        if result["status"] == "captured":
            content = base64.b64decode(result["data"], validate=True)
            if len(content) > MAXIMUM or len(content) != result["size_bytes"]:
                raise ValueError("background file snapshot violates its byte bound")
            row.update(
                sha256=sha256(content).hexdigest(),
                content=content.decode("utf-8", errors="replace"),
            )
        records.append(row)
    pending = destination.with_suffix(".pending")
    pending.write_text(
        json.dumps(
            {
                "source": "frozen-persona-files",
                "maximum_file_bytes": MAXIMUM,
                "files": records,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    pending.replace(destination)
