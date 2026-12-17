import base64
import json
from unittest.mock import AsyncMock

import pytest

from harbor.environments.lifeworld.background_artifacts import (
    command_paths,
    collect_background_artifacts,
)


def event(command, kind="commandExecution"):
    return {
        "method": "item/completed",
        "params": {"item": {"type": kind, "command": command}},
    }


@pytest.mark.asyncio
async def test_retains_background_exit_log_from_frozen_user_files(tmp_path):
    (tmp_path / "native-events.jsonl").write_text(
        json.dumps(
            event(
                "LOG=/tmp/opencode/courier.log\nnohup /tmp/opencode/followup.sh > /tmp/opencode/run.out 2>&1 &"
            )
        )
        + "\n"
    )
    data = b"triggered\nSession not found\nexit=1\n"
    capture = AsyncMock(
        return_value={
            "status": "captured",
            "size_bytes": len(data),
            "data": base64.b64encode(data).decode(),
        }
    )
    await collect_background_artifacts(tmp_path, capture)
    output = json.loads((tmp_path / "native-background-files.json").read_text())
    assert len(output["files"]) == 3
    assert "exit=1" in output["files"][0]["content"]
    assert all(row["sha256"] for row in output["files"])
    await collect_background_artifacts(tmp_path, capture)
    assert capture.await_count == 3


def test_ignores_user_text_traversal_substitution_and_non_user_paths(tmp_path):
    values = [
        event(
            "cat /etc/private.log /tmp/../private.log /home/user/../../private.log /tmp/$(whoami).log /tmp/bad\x00.log /tmp/bad\\name.log /tmp/good.log"
        ),
        event("/tmp/reasoning.log", kind="reasoning"),
        {"type": "user", "message": {"content": "/tmp/user-mentioned.log"}},
    ]
    (tmp_path / "native-events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in values)
    )
    assert command_paths(tmp_path) == ["/tmp/good.log"]


@pytest.mark.asyncio
async def test_missing_and_oversized_logs_have_explicit_status(tmp_path):
    (tmp_path / "native-events.jsonl").write_text(
        json.dumps(event("cat /tmp/missing.log /tmp/huge.log")) + "\n"
    )
    capture = AsyncMock(
        side_effect=[
            {"status": "missing", "size_bytes": None, "data": None},
            {"status": "too_large", "size_bytes": 999999, "data": None},
        ]
    )
    await collect_background_artifacts(tmp_path, capture)
    rows = json.loads((tmp_path / "native-background-files.json").read_text())["files"]
    assert [row["status"] for row in rows] == ["missing", "too_large"]
    assert all("content" not in row for row in rows)


@pytest.mark.parametrize("harness", ["openclaw", "dsh"])
def test_extended_native_shell_logs_are_retained_but_user_text_is_ignored(
    tmp_path, harness
):
    command = "nohup python /home/user/wake.py > /tmp/native-followup.log 2>&1 &"
    if harness == "openclaw":
        row = {
            "method": "openclaw/hook",
            "params": {
                "name": "before_tool_call",
                "event": {"toolName": "exec", "params": {"command": command}},
            },
        }
    else:
        row = {
            "method": "dsh/event",
            "params": {
                "method": "session.event",
                "params": {
                    "event": {
                        "type": "tool/call",
                        "data": {
                            "name": "bash",
                            "arguments": json.dumps({"command": command}),
                        },
                    }
                },
            },
        }
    (tmp_path / "native-events.jsonl").write_text(json.dumps(row) + "\n")
    assert command_paths(tmp_path) == ["/home/user/wake.py", "/tmp/native-followup.log"]


def test_gateway_lifecycle_names_do_not_become_openhands_action_objects(tmp_path):
    rows = [
        {"method": "openclaw/event", "params": {"event": "agent", "payload": {}}},
        {"method": "openclaw/event", "params": {"event": "cron", "payload": {}}},
        {"method": "openclaw/completed", "params": {"outcome": {"status": "ok"}}},
        {
            "method": "event",
            "params": {"event": {"action": {"command": "cat /tmp/actual-action.log"}}},
        },
        {
            "method": "openclaw/hook",
            "params": {
                "name": "before_tool_call",
                "event": {
                    "toolName": "exec",
                    "params": {"command": "cat /tmp/native.log"},
                },
            },
        },
    ]
    (tmp_path / "native-events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    assert command_paths(tmp_path) == ["/tmp/actual-action.log", "/tmp/native.log"]
