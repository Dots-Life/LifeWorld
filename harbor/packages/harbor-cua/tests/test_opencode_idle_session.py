"""The pinned CLI's attached guest request resumes the observed native server."""

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
from typing import cast

import pytest

from native_model_fixture import FixtureModel
from test_native_stdio_transport import LocalEnvironment

from harbor.agents.lifeworld.configuration import opencode_config
from harbor.environments.base import BaseEnvironment
from harbor_cua.native_conversation import _wait_for_native_event
from harbor_cua.opencode import OpenCodeServerSession
from harbor_cua.stdio_transport import RemoteStdioTransport


@pytest.mark.asyncio
async def test_attached_guest_request_resumes_without_host_submission(tmp_path):
    cli = os.environ.get("HARBOR_CUA_TEST_OPENCODE")
    if not cli:
        pytest.skip("requires HARBOR_CUA_TEST_OPENCODE pointing to the pinned server")
    calls = []

    def responses(_index, request):
        if request.get("tools"):
            calls.append(request)
        return "end_turn", {
            "type": "text",
            "text": "Follow-up complete."
            if "Check the receipt again." in json.dumps(request)
            else "Waiting for the follow-up.",
        }

    model = FixtureModel(responses)
    config = tmp_path / "opencode.json"
    config.write_text(json.dumps(opencode_config("fixture", model.url + "/v1", [])))
    native_env = {
        "OPENCODE_CONFIG": str(config),
        "DESKTOP_MODEL_API_KEY": "local-fixture",
        "OPENCODE_SERVER_PASSWORD": "explicit-local-fixture",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "PWD": str(tmp_path),
    }
    transport = RemoteStdioTransport(
        cast(BaseEnvironment, LocalEnvironment()),
        argv=[
            sys.executable,
            str(Path(__file__).parents[1] / "src/harbor_cua/opencode_http_client.py"),
        ],
        env=native_env,
        cwd=str(tmp_path),
        root=str(tmp_path / "transport"),
    )
    await transport.prepare()
    session = OpenCodeServerSession(
        transport,
        environment=None,
        argv=[cli, "serve", "--hostname", "127.0.0.1", "--port", "18432"],
        cwd=str(tmp_path),
        model="fixture",
        user=LocalEnvironment.default_user,
    )
    session.input_logs_dir = tmp_path / "logs"
    started, cancelled = asyncio.Event(), asyncio.Event()

    class Environment:
        async def fast_forward_idle_world(self):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    waiting, command = None, None
    try:
        await session.start()
        first = await asyncio.wait_for(session.execute_turn("Begin the task."), 45)
        assert first.message == "Waiting for the follow-up."
        host_input = session.latest_input
        waiting = asyncio.create_task(_wait_for_native_event(session, Environment()))
        await started.wait()
        # The attached CLI receives neither the administrator password nor
        # the model credential held by the existing server.
        cli_env = {**os.environ, **native_env}
        cli_env.pop("DESKTOP_MODEL_API_KEY")
        cli_env.pop("OPENCODE_SERVER_PASSWORD")
        command = await asyncio.create_subprocess_exec(
            cli,
            "run",
            "--attach",
            "http://127.0.0.1:18431",
            "--dir",
            str(tmp_path),
            "--session",
            session.session_id,
            "--auto",
            "Check the receipt again.",
            cwd=tmp_path,
            env=cli_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(command.communicate(), 30)
        assert command.returncode == 0, (stdout, stderr)
        result = await asyncio.wait_for(waiting, 10)
        assert result.session_id == first.session_id
        assert result.turn_id != first.turn_id
        assert result.message == "Follow-up complete."
        assert cancelled.is_set()
        assert len(calls) == 2
        assert not model.errors
        origins = [
            json.loads(line)
            for line in (tmp_path / "logs/native-turn-origins.jsonl")
            .read_text()
            .splitlines()
        ]
        assert len(origins) == 1
        assert origins[0]["source"] == "native_session"
        assert origins[0]["parent_input"] == host_input
        assert origins[0]["native_message_id"] == session.latest_input
        assert (
            len((tmp_path / "logs/native-host-inputs.jsonl").read_text().splitlines())
            == 1
        )
        assert not (tmp_path / "logs/native-user-delivery.jsonl").exists()
    finally:
        if command is not None and command.returncode is None:
            command.kill()
            await command.wait()
        if waiting is not None:
            waiting.cancel()
            with suppress(asyncio.CancelledError):
                await waiting
        await session.close()
        await transport.close()
        model.close()
