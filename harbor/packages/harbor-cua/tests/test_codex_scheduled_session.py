"""The actual pinned CLI must deliver an agent-owned delayed request end to end."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor_cua import codex_local_server
from harbor_cua.codex import CuaCodex
from harbor_cua.codex_server import CodexAppServerSession, CuaCodexAppServer
from test_native_stdio_transport import LocalEnvironment


@pytest.mark.asyncio
async def test_sleep_queue_wakes_same_codex_session_after_turn_ends(
    tmp_path, monkeypatch
):
    cli = os.environ.get("HARBOR_CUA_TEST_CODEX")
    if not cli:
        pytest.skip("requires HARBOR_CUA_TEST_CODEX pointing to the pinned app-server")
    requests, errors = [], []
    wakeup = "继续我安排的材料跟进。"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            index = len(requests)
            requests.append(request)
            try:
                assert index < 3
                if index == 0:
                    item = {
                        "type": "function_call",
                        "call_id": "scheduled_followup",
                        "name": "exec_command",
                        "arguments": json.dumps(
                            {
                                "cmd": "sleep 3; TERM=xterm "
                                + shlex.quote(cli)
                                + ' queue --thread "$CODEX_THREAD_ID" --message '
                                + shlex.quote(wakeup),
                                "login": False,
                                "yield_time_ms": 1000,
                            }
                        ),
                    }
                else:
                    item = {
                        "type": "message",
                        "id": f"message_{index}",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Scheduled; I will follow up."
                                if index == 1
                                else "The scheduled follow-up ran.\n[DONE]",
                            }
                        ],
                    }
                response = {
                    "id": f"response_{index}",
                    "output": [item],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                }
                events = [
                    {"type": "response.created", "response": {"id": response["id"]}},
                    {"type": "response.output_item.done", "item": item},
                    {"type": "response.completed", "response": response},
                ]
                body = "".join(
                    f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                    for event in events
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as error:
                errors.append(repr(error))
                self.send_error(400)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    # Native Unix paths have a small OS limit; pytest's nested path can exceed it.
    with tempfile.TemporaryDirectory(prefix="codex-queue-") as directory:
        config = Path(directory)
        config_text = f"""model = "gpt-5.1-codex"
model_provider = "fixture"
approval_policy = "never"
sandbox_mode = "danger-full-access"
check_for_update_on_startup = false
web_search = "disabled"
[model_providers.fixture]
name = "Static local test"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
"""
        # Use the production setup path to stage the guest launcher and select
        # the explicitly configured interpreter, not a fixture-only launch argv.
        monkeypatch.setattr(CuaCodex, "setup", AsyncMock())
        environment = LocalEnvironment()
        agent = object.__new__(CuaCodexAppServer)
        agent._working_directory = str(tmp_path)
        agent._config_directory = str(config)
        agent._cua_server_url = None
        agent._model_catalog_path = None
        agent.native_transport_root = str(tmp_path / "transport")
        agent.harness_profile = SimpleNamespace(
            transport_python=sys.executable, provider_env_key="FIXTURE_MODEL_KEY"
        )
        agent._get_env = lambda _: "local-fixture"
        agent._build_config_toml = lambda *_args, **_kwargs: config_text

        async def exec_as_agent(_environment, command, **kwargs):
            if command == "command -v codex":
                return SimpleNamespace(stdout=cli, return_code=0)
            return await environment.exec(command, **kwargs)

        agent.exec_as_agent = exec_as_agent
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(key, "http://127.0.0.1:9")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        await agent.setup(environment)
        transport = agent._native_transport
        assert (config / "local_app_server.py").read_bytes() == Path(
            codex_local_server.__file__
        ).read_bytes()
        session = CodexAppServerSession(
            transport,
            environment=transport.environment,
            model="gpt-5.1-codex",
            provider="fixture",
            cwd=str(tmp_path),
        )
        try:
            async with asyncio.timeout(45):
                await session.start()
                children = (
                    Path(
                        f"/proc/{transport.native_pid}/task/{transport.native_pid}/children"
                    )
                    .read_text()
                    .split()
                )
                assert len(children) == 1
                socket = config / "app-server-control/app-server-control.sock"
                assert socket.stat().st_mode & 0o077 == 0
                first = await session.execute_turn("Arrange the requested follow-up.")
                assert first.message == "Scheduled; I will follow up."
                assert len(requests) == 2, "wakeup must occur after the first turn ends"
                await session.rpc.finish_current()
                resumed = await session.execute_turn(None)
                assert resumed.session_id == first.session_id
                assert resumed.turn_id != first.turn_id
                assert resumed.message == "The scheduled follow-up ran.\n[DONE]"
                assert wakeup in json.dumps(requests[2]["input"], ensure_ascii=False)
                assert "session ID" in json.dumps(requests[1]["input"])
                assert "SIGKILL" in json.dumps(requests[0]["input"])
                state = await session.rpc.request(
                    "thread/read", {"threadId": first.session_id, "includeTurns": True}
                )
                assert len(state["thread"]["turns"]) == 2
                assert all(
                    turn["status"] == "completed" for turn in state["thread"]["turns"]
                )
        finally:
            await session.close()
            server.shutdown()
            server.server_close()
            worker.join()
        assert not errors
        assert transport._job.done()
        assert not socket.exists(), "owned native server socket must be cleaned up"
        for pid in children:
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid), 0)


@pytest.mark.parametrize("failure", ["startup", "connection"])
def test_local_server_failure_cleans_up_owned_process(tmp_path, failure):
    # Real subprocesses exercise cleanup even when there is no JSON-RPC stream.
    fake = tmp_path / "codex"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os,pathlib,signal,socket,sys,time\n"
        "home=pathlib.Path(os.environ['CODEX_HOME'])\n"
        "if os.environ['FAILURE']=='startup': sys.exit(17)\n"
        "(home/'server.pid').write_text(str(os.getpid()))\n"
        "path=home/'app-server-control/app-server-control.sock'\n"
        "path.parent.mkdir()\n"
        "sock=socket.socket(socket.AF_UNIX); sock.bind(str(path)); sock.listen()\n"
        "client,_=sock.accept(); client.close()\n"
        "client,_=sock.accept(); client.sendall(b'HTTP/1.1 500 Failed\\r\\nContent-Length: 0\\r\\n\\r\\n'); client.close()\n"
        "signal.pause()\n"
    )
    fake.chmod(0o755)
    with tempfile.TemporaryDirectory(prefix="codex-failure-") as directory:
        result = subprocess.run(
            [sys.executable, codex_local_server.__file__, str(fake)],
            env={**os.environ, "CODEX_HOME": directory, "FAILURE": failure},
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == 1
        pid_file = Path(directory) / "server.pid"
        if pid_file.exists():
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)


def test_local_server_does_not_reuse_an_existing_endpoint(tmp_path, monkeypatch):
    endpoint = tmp_path / "app-server-control/app-server-control.sock"
    endpoint.parent.mkdir()
    endpoint.write_text("owned by another process")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    with pytest.raises(RuntimeError, match="already exists"):
        codex_local_server.run("must-not-be-executed")
    assert endpoint.read_text() == "owned by another process"


def test_local_server_readiness_has_a_bounded_failure(tmp_path):
    server = SimpleNamespace(poll=lambda: None)
    with pytest.raises(TimeoutError, match="did not become ready"):
        codex_local_server._ready(server, tmp_path / "absent", timeout=0)
