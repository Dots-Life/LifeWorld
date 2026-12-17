"""Real pinned OpenCode process completion and autonomous resume regression.

Set HARBOR_CUA_TEST_OPENCODE to the sealed binary. Setting
HARBOR_CUA_EXPECT_PIPE_RECOVERY=0 deliberately verifies the original regression.
No evaluated Trial or external model service is used.
"""

from contextlib import contextmanager
import json
import os
import shlex
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from native_model_fixture import FixtureModel


def _wait(check, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.03)
    return None


@contextmanager
def _server(tmp_path, responses):
    cli = os.environ.get("HARBOR_CUA_TEST_OPENCODE")
    if not cli:
        pytest.skip("requires the sealed OpenCode binary")
    model = FixtureModel(responses)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = tmp_path / "opencode.json"
    config.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "model": "gateway/fixture",
                "small_model": "gateway/fixture",
                "share": "disabled",
                "autoupdate": False,
                "provider": {
                    "gateway": {
                        "npm": "@ai-sdk/anthropic",
                        "name": "Explicit fixture",
                        "options": {"baseURL": model.url + "/v1", "apiKey": "fixture"},
                        "models": {
                            "fixture": {
                                "name": "fixture",
                                "limit": {"context": 200000, "output": 4096},
                                "modalities": {"input": ["text"], "output": ["text"]},
                            }
                        },
                    }
                },
                "permission": {"*": "allow", "webfetch": "deny", "websearch": "deny"},
                "mcp": {},
            }
        )
    )
    env = {
        **os.environ,
        "OPENCODE_CONFIG": str(config),
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
    }
    env.pop("OPENCODE_SERVER_PASSWORD", None)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"

    def request(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            base + path, data=data, headers={"Content-Type": "application/json"}
        )
        with opener.open(req, timeout=3) as response:
            raw = response.read()
            return json.loads(raw) if raw else None

    log = (tmp_path / "server.log").open("wb")
    server = subprocess.Popen(
        [cli, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    try:

        def ready():
            try:
                return request("/global/health")
            except (OSError, urllib.error.URLError):
                return None

        assert _wait(ready, 30), (tmp_path / "server.log").read_text()
        session = request("/session", {"title": "Explicit detached shell fixture"})[
            "id"
        ]
        yield cli, base, session, request, model, env
    finally:
        background = tmp_path / "background.pid"
        if background.exists():
            try:
                os.killpg(int(background.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            os.killpg(server.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        server.wait(timeout=5)
        log.close()
        model.close()


def _text(messages):
    return "\n".join(
        part.get("text", "")
        for message in messages
        for part in message.get("parts", [])
        if part.get("type") == "text"
    )


def test_detached_shell_releases_tool_and_self_resumes(tmp_path):
    main_calls = []
    state = {}

    def responses(index, request):
        if not request.get("tools"):
            return "end_turn", {"type": "text", "text": "Detached shell fixture"}
        main_calls.append(request)
        if len(main_calls) == 1:
            script = tmp_path / "resume.sh"
            script.write_text(
                "#!/bin/bash\n"
                + "echo $$ > "
                + shlex.quote(str(tmp_path / "background.pid"))
                + "\n"
                + "sleep 2\n"
                + "echo fired > "
                + shlex.quote(str(tmp_path / "fired"))
                + "\n"
                + shlex.join(
                    [
                        state["cli"],
                        "run",
                        "--attach",
                        state["base"],
                        "--dir",
                        str(tmp_path),
                        "--session",
                        state["session"],
                        "--format",
                        "json",
                        "EXPLICIT_AUTONOMOUS_WAKE",
                    ]
                )
                + " > "
                + shlex.quote(str(tmp_path / "wake.jsonl"))
                + " 2>&1\n"
            )
            return "tool_use", {
                "type": "tool_use",
                "id": "call_detach",
                "name": "bash",
                "input": {
                    "command": "setsid -f bash "
                    + shlex.quote(str(script))
                    + "; printf SHELL_RETURNED",
                    "description": "Schedule an autonomous continuation",
                    "timeout": 15000,
                },
            }
        wake = "EXPLICIT_AUTONOMOUS_WAKE" in json.dumps(request["messages"])
        return "end_turn", {
            "type": "text",
            "text": "AUTONOMOUS_RESUMED" if wake else "WAITING_FOR_NATIVE_WAKE",
        }

    with _server(tmp_path, responses) as (cli, base, session, request, model, env):
        state.update(cli=cli, base=base, session=session)
        request(
            f"/session/{session}/prompt_async",
            {"parts": [{"type": "text", "text": "Start the detached continuation."}]},
        )
        assert _wait(lambda: tmp_path.joinpath("fired").exists(), 15)
        expected = os.environ.get("HARBOR_CUA_EXPECT_PIPE_RECOVERY", "1") == "1"
        if expected:
            assert _wait(
                lambda: (
                    "AUTONOMOUS_RESUMED"
                    in _text(request(f"/session/{session}/message"))
                ),
                10,
            ), {
                "calls": len(main_calls),
                "errors": model.errors,
                "messages": request(f"/session/{session}/message"),
            }
            assert len(main_calls) >= 3
            second = json.dumps(main_calls[1]["messages"])
            assert "SHELL_RETURNED" in second
            assert "EXPLICIT_AUTONOMOUS_WAKE" not in second
        else:
            time.sleep(2)
            assert len(main_calls) == 1, (
                "unpatched binary unexpectedly returned the inherited pipe"
            )
        assert not model.errors


def test_foreground_output_and_nonzero_exit_survive(tmp_path):
    calls = []

    def responses(index, request):
        if not request.get("tools"):
            return "end_turn", {"type": "text", "text": "Foreground shell fixture"}
        calls.append(request)
        if len(calls) == 1:
            return "tool_use", {
                "type": "tool_use",
                "id": "call_foreground",
                "name": "bash",
                "input": {
                    "command": "printf FOREGROUND_BEGIN; head -c 8192 /dev/zero | tr '\\0' x; printf FOREGROUND_END; exit 7",
                    "description": "Check foreground output and return code",
                    "timeout": 5000,
                },
            }
        return "end_turn", {"type": "text", "text": "FOREGROUND_COMPLETE"}

    with _server(tmp_path, responses) as (_, _, session, request, model, _):
        request(
            f"/session/{session}/prompt_async",
            {"parts": [{"type": "text", "text": "Check foreground execution."}]},
        )
        assert _wait(lambda: len(calls) >= 2, 15)
        wire = json.dumps(calls[1]["messages"])
        assert "FOREGROUND_BEGIN" in wire and "FOREGROUND_END" in wire
        assert "x" * 8192 in wire
        parts = request(f"/session/{session}/message")
        tools = [
            part
            for message in parts
            for part in message.get("parts", [])
            if part.get("type") == "tool"
        ]
        assert tools and tools[0]["state"]["metadata"]["exit"] == 7
        assert not model.errors
