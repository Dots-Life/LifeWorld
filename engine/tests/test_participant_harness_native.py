"""Native CLI -> controller RPC -> Engine transaction -> next native turn."""

import importlib.util
import os
from pathlib import Path
import socket
import threading
import time

import pytest
import uvicorn

from lifeworld.actors.model import RuntimeActorModelClient
from lifeworld.actors.participant_tools import catalogue
from lifeworld.model_service import participants
from lifeworld.model_service.dump import register_identity
from lifeworld.model_service.participant_server import app
from tests.test_principal_package_actions import build


def test_native_actor_roundtrip_commits_on_engine_owner_thread_and_keeps_session(
    tmp_path, monkeypatch
):
    cli = os.environ.get("LIFEWORLD_TEST_PARTICIPANT_CLAUDE")
    harbor = os.environ.get("LIFEWORLD_TEST_HARBOR_ROOT")
    if not cli or not harbor:
        pytest.skip("requires explicit native CLI and Harbor fixture source")
    fixture = Path(harbor) / "packages/harbor-cua/tests/native_model_fixture.py"
    spec = importlib.util.spec_from_file_location("participant_native_fixture", fixture)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    world, package, runtime = build(action=False)
    registration = runtime.registry.registrations()[0]
    tools = catalogue(world.ctx, registration)
    operation = next(
        name
        for name, row in tools.items()
        if row.get("capability") == "personal.respond"
    )
    query = next(
        name for name, row in tools.items() if row.get("capability") == "personal.inbox"
    )
    provider = module.FixtureModel(
        [
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "read-request",
                    "name": "mcp__world__" + query,
                    "input": {},
                },
            ),
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "accept-request",
                    "name": "mcp__world__" + operation,
                    "input": {"response": "accepted"},
                },
            ),
            ("end_turn", {"type": "text", "text": "我已确认这次安排。"}),
            ("end_turn", {"type": "text", "text": "刚才已经确认，不需要重复办理。"}),
        ]
    )
    from lifeworld.model_service.configuration import model_digest
    from lifeworld.model_service.dump import write_json

    model = {
        "model_name": "fixture-model",
        "model_info": {
            "max_input_tokens": 200000,
            "max_output_tokens": 8192,
            "harness_capabilities": {"supports_vision": False},
            "supported_endpoints": ["/v1/messages"],
        },
    }
    write_json(tmp_path / "models.json", [model])
    write_json(
        tmp_path / "availability.json",
        {"fixture-model": {"digest": model_digest(model), "protocols": ["anthropic"]}},
    )
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", provider.url)
    monkeypatch.setenv("LIFEWORLD_PARTICIPANT_CLAUDE", cli)
    monkeypatch.setattr(
        participants,
        "_sessions",
        participants.ParticipantSessions(tmp_path / "participants"),
    )
    token = register_identity(
        tmp_path,
        trial="native-fixture",
        principal="actor:default",
        model="fixture-model",
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    registration.policy.model = RuntimeActorModelClient(
        protocol="anthropic",
        base_url=f"http://127.0.0.1:{port}",
        model="fixture-model",
        api_key=token,
    )
    owner = threading.get_ident()
    original = package.invoke_actor_command
    executions = []

    def command(*args, **kwargs):
        executions.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(package, "invoke_actor_command", command)
    try:
        first = runtime.ask("resident", "请确认安排。", request_id="native-question-1")
        assert (
            runtime.ask("resident", "请确认安排。", request_id="native-question-1")
            == first
        )
        second = runtime.ask(
            "resident", "刚才处理了吗？", request_id="native-question-2"
        )
        assert first["reply"] == "我已确认这次安排。"
        assert second["reply"] == "刚才已经确认，不需要重复办理。"
        assert executions == [owner]
        assert runtime.failure_count == 0
        results = [
            r["audit"]["participant_result"]
            for r in runtime.interactions
            if "participant_result" in r["audit"]
        ]
        assert (
            len(results) == 2 and results[0]["session_id"] == results[1]["session_id"]
        )
        assert len(provider.calls) == 4 and not provider.errors
        assert len(package.state["records"]["responses"]) == 1
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        provider.close()
        sock.close()
    assert not thread.is_alive()
