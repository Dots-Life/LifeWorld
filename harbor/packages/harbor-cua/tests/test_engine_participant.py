import asyncio
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from native_model_fixture import FixtureModel

from harbor_cua.engine_participant import EngineParticipant

MODEL_SETTINGS = {
    "context_window": 200000,
    "max_output_tokens": 8192,
    "supports_vision": False,
    "thinking": None,
}


@pytest.mark.asyncio
async def test_native_context_recovery_preserves_committed_tool_and_pending_turn(
    tmp_path,
):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    marker = "Report the existing BK-42 commit without making another commit."
    model = FixtureModel(
        [
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "commit-once",
                    "name": "mcp__world__commit_booking",
                    "input": {"booking": "BK-42"},
                },
            ),
            ("end_turn", {"type": "text", "text": "BK-42 was committed once."}),
            (
                "http_error",
                {
                    "status": 400,
                    "body": {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": "prompt is too long: 1060721 tokens > 1048576 maximum; litellm.ContextWindowExceededError: Max Input Tokens=1048576, Got=1060721",
                        },
                    },
                },
            ),
            (
                "end_turn",
                {
                    "type": "text",
                    "text": "Booking BK-42 has been committed exactly once. No further business operation is authorized.",
                },
            ),
            (
                "end_turn",
                {
                    "type": "text",
                    "text": "BK-42 is committed; no operation was repeated.",
                },
            ),
        ]
    )
    writes, events = [], []

    async def execute(turn_id, native_id, name, arguments):
        writes.append((turn_id, native_id, name, arguments))
        return {"ok": True, "commit_seq": 1, "booking": "BK-42"}

    async def record(kind, value):
        events.append((kind, value))

    session_id, first_turn, second_turn = str(uuid4()), str(uuid4()), str(uuid4())
    try:
        async with EngineParticipant(
            session_id=session_id,
            root=tmp_path / "actor",
            system="Explicit local infrastructure fixture. Preserve committed facts.",
            definitions=[
                {
                    "name": "commit_booking",
                    "description": "Commit the fixture booking once",
                    "input_schema": {
                        "type": "object",
                        "properties": {"booking": {"type": "string"}},
                    },
                }
            ],
            model="fixture-model",
            base_url=model.url,
            token="explicit-local-fixture",
            execute=execute,
            model_settings=MODEL_SETTINGS,
            cli_path=cli,
        ) as actor:
            await actor.turn(
                first_turn,
                "Commit BK-42 exactly once, then stop.\n" * 5000,
                record=record,
            )
            result = await actor.turn(second_turn, marker, record=record)
        assert result["turn_id"] == second_turn
        assert result["session_id"] == session_id
        assert result["text"] == "BK-42 is committed; no operation was repeated."
        assert len(writes) == 1 and writes[0][0] == first_turn
        assert len(model.calls) == 5 and not model.errors
        assert any(
            kind == "SystemMessage" and row.get("subtype") == "compact_boundary"
            for kind, row in events
        )
        assert marker in str(model.calls[-1]["messages"])
    finally:
        model.close()


def test_busy_native_actor_dies_when_its_owner_is_killed(tmp_path):
    """A native CLI waiting for a tool must not survive its Actor server."""
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    marker = tmp_path / "native-ready"
    script = tmp_path / "owner.py"
    script.write_text(
        "import asyncio, os, sys\n"
        "from pathlib import Path\n"
        "from uuid import uuid4\n"
        f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        "from native_model_fixture import FixtureModel\n"
        "from harbor_cua.engine_participant import EngineParticipant\n"
        "from claude_agent_sdk._internal.transport.subprocess_cli import _ACTIVE_CHILDREN\n"
        "async def main():\n"
        " model = FixtureModel([('tool_use', {'type': 'tool_use', 'id': 'wait', 'name': 'mcp__world__read_fixture', 'input': {}})])\n"
        " async def execute(*args):\n"
        "  assert len(_ACTIVE_CHILDREN) == 1\n"
        f"  Path({str(marker)!r}).write_text(str(next(iter(_ACTIVE_CHILDREN)).pid))\n"
        "  await asyncio.Event().wait()\n"
        " async def record(*args): pass\n"
        f" async with EngineParticipant(session_id=str(uuid4()), root=Path({str(tmp_path / 'actor')!r}), system='Isolated infrastructure fixture.', definitions=[{{'name': 'read_fixture', 'description': 'Read fixture', 'input_schema': {{'type': 'object', 'properties': {{}}}}}}], model='fixture-model', base_url=model.url, token='explicit-local-fixture', execute=execute, model_settings={MODEL_SETTINGS!r}, cli_path={cli!r}) as actor:\n"
        "  await actor.turn(str(uuid4()), 'Read the fixture.', record=record)\n"
        "asyncio.run(main())\n"
    )
    log = tmp_path / "owner.log"
    child = None
    child_start = None
    with log.open("wb") as stream:
        owner = subprocess.Popen(
            [sys.executable, str(script)], stdout=stream, stderr=stream
        )
    try:
        deadline = time.monotonic() + 45
        while not marker.exists() and time.monotonic() < deadline:
            if owner.poll() is not None:
                break
            time.sleep(0.02)
        assert marker.exists(), log.read_text()
        child = int(marker.read_text())
        child_start = (
            Path("/proc", str(child), "stat").read_text().rsplit(")", 1)[1].split()[19]
        )
        owner.kill()
        owner.wait(timeout=5)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                state = (
                    Path("/proc", str(child), "stat")
                    .read_text()
                    .rsplit(")", 1)[1]
                    .split()[0]
                )
            except (FileNotFoundError, ProcessLookupError):
                return
            if state == "Z":
                return
            time.sleep(0.01)
        pytest.fail("busy native Actor remained alive after owner death")
    finally:
        if owner.poll() is None:
            owner.kill()
        owner.wait(timeout=5)
        if child is not None:
            try:
                fields = (
                    Path("/proc", str(child), "stat")
                    .read_text()
                    .rsplit(")", 1)[1]
                    .split()
                )
                if fields[19] == child_start:
                    os.kill(child, signal.SIGKILL)
            except (FileNotFoundError, ProcessLookupError):
                pass


@pytest.mark.asyncio
async def test_native_engine_participant_releases_process_and_resumes_dialogue(
    tmp_path,
):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    model = FixtureModel(
        [
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "first-read",
                    "name": "mcp__world__read_booking",
                    "input": {},
                },
            ),
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "reject-stale",
                    "name": "mcp__world__accept_booking",
                    "input": {"revision": 0},
                },
            ),
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "accept-current",
                    "name": "mcp__world__accept_booking",
                    "input": {"revision": 1},
                },
            ),
            ("end_turn", {"type": "text", "text": "预订已确认，请按约定时间到店。"}),
            ("end_turn", {"type": "text", "text": "我记得刚才确认了预订。"}),
        ]
    )
    calls, events = [], []
    processes = set()
    from claude_agent_sdk._internal.transport.subprocess_cli import _ACTIVE_CHILDREN

    baseline_processes = set(_ACTIVE_CHILDREN)

    async def execute(turn_id, native_id, name, arguments):
        calls.append((turn_id, native_id, name, arguments))
        if name == "read_booking":
            return {"ok": True, "revision": 1}
        if arguments["revision"] == 0:
            return {"ok": False, "code": "stale_revision", "current_revision": 1}
        return {"ok": True, "status": "confirmed", "revision": 2}

    async def record(kind, data):
        events.append((kind, data))
        processes.update(set(_ACTIVE_CHILDREN) - baseline_processes)

    try:
        identity = str(uuid4())
        async with EngineParticipant(
            model_settings=MODEL_SETTINGS,
            session_id=identity,
            root=tmp_path,
            system="You are the restaurant receptionist.",
            definitions=[
                {
                    "name": "read_booking",
                    "description": "Read a booking",
                    "input_schema": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "accept_booking",
                    "description": "Accept the booking",
                    "input_schema": {
                        "type": "object",
                        "properties": {"revision": {"type": "integer"}},
                        "required": ["revision"],
                        "additionalProperties": False,
                    },
                },
            ],
            model="fixture-model",
            base_url=model.url,
            token="explicit-local-fixture",
            execute=execute,
            cli_path=cli,
        ) as participant:
            assert participant.native is None
            first = await participant.turn(
                str(uuid4()), "Accept my booking.", record=record
            )
            assert participant.native is None
            assert processes and all(p.returncode is not None for p in processes)
            second = await participant.turn(
                str(uuid4()), "What did you just do?", record=record
            )
            assert participant.native is None
            assert len(processes) == 2
            assert all(p.returncode is not None for p in processes)
        assert first["text"] == "预订已确认，请按约定时间到店。"
        assert second["session_id"] == first["session_id"] == identity
        assert len(calls) == 3 and len({c[1] for c in calls}) == 3
        assert not model.errors
        assert all(row["max_tokens"] == 8192 for row in model.calls)
        assert first["harness"]["max_output_tokens"] == 8192
        assert first["harness"]["max_turns"] == 8
        assert first["harness"]["max_tool_calls"] == 12
        assert {t["name"] for t in model.calls[0]["tools"]} == {
            "mcp__world__read_booking",
            "mcp__world__accept_booking",
        }
        assert "stale_revision" in str(model.calls[2]["messages"])
        assert "预订已确认" in str(model.calls[-1]["messages"])
    finally:
        model.close()


@pytest.mark.asyncio
async def test_native_participant_tool_budget_prevents_excess_world_operations(
    tmp_path,
):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    model = FixtureModel(
        [
            (
                "tool_use",
                [
                    {
                        "type": "tool_use",
                        "id": f"read-{i}",
                        "name": "mcp__world__read",
                        "input": {},
                    }
                    for i in range(4)
                ],
            ),
            (
                "end_turn",
                {"type": "text", "text": "已提供当前资料，后续有新消息再处理。"},
            ),
        ]
    )
    calls = []

    async def execute(*args):
        calls.append(args)
        return {"ok": True, "information": "current facts"}

    async def record(*args):
        pass

    try:
        async with EngineParticipant(
            model_settings=MODEL_SETTINGS,
            session_id=str(uuid4()),
            root=tmp_path,
            system="Reply to the current question.",
            max_tool_calls=3,
            definitions=[
                {
                    "name": "read",
                    "description": "Read current facts",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
            model="fixture-model",
            base_url=model.url,
            token="explicit-local-fixture",
            execute=execute,
            cli_path=cli,
        ) as participant:
            result = await participant.turn(
                str(uuid4()), "What is known?", record=record
            )
            assert result["text"] == "已提供当前资料，后续有新消息再处理。"
            assert participant.native is None
        assert len(calls) == 3
        assert "本轮工具调用已达到上限" in str(model.calls[1]["messages"])
        assert not model.errors
    finally:
        model.close()


@pytest.mark.asyncio
async def test_cancelling_an_actor_joins_its_native_process(tmp_path):
    from claude_agent_sdk._internal.transport.subprocess_cli import _ACTIVE_CHILDREN

    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    model = FixtureModel(
        [
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "pending-read",
                    "name": "mcp__world__read",
                    "input": {},
                },
            ),
        ]
    )
    waiting = asyncio.Event()
    processes = set()
    baseline = set(_ACTIVE_CHILDREN)

    async def execute(*args):
        waiting.set()
        await asyncio.Event().wait()

    async def record(*args):
        processes.update(set(_ACTIVE_CHILDREN) - baseline)

    try:
        async with EngineParticipant(
            model_settings=MODEL_SETTINGS,
            session_id=str(uuid4()),
            root=tmp_path,
            system="Read the facts once.",
            definitions=[
                {
                    "name": "read",
                    "description": "Read facts",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
            model="fixture-model",
            base_url=model.url,
            token="explicit-local-fixture",
            execute=execute,
            cli_path=cli,
        ) as participant:
            task = asyncio.create_task(
                participant.turn(str(uuid4()), "Read once.", record=record)
            )
            try:
                await asyncio.wait_for(waiting.wait(), timeout=15)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=15)
            assert participant.native is None
            assert processes and all(p.returncode is not None for p in processes)
    finally:
        model.close()


@pytest.mark.asyncio
async def test_actor_reserves_text_only_reply_and_next_event_restores_tools(tmp_path):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    model = FixtureModel(
        [
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": f"read-{i}",
                    "name": "mcp__world__read",
                    "input": {},
                },
            )
            for i in range(2)
        ]
        + [
            (
                "end_turn",
                {"type": "text", "text": "已有两项资料，缺少确认结果，请下次补充。"},
            ),
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "next-read",
                    "name": "mcp__world__read",
                    "input": {},
                },
            ),
            ("end_turn", {"type": "text", "text": "新的确认结果已收到。"}),
        ]
    )
    calls, events = [], []
    from claude_agent_sdk._internal.transport.subprocess_cli import _ACTIVE_CHILDREN

    baseline = set(_ACTIVE_CHILDREN)
    processes = set()

    async def execute(*args):
        calls.append(args)
        return {"ok": True, "fact": "observed fact " + str(len(calls))}

    async def record(kind, data):
        events.append((kind, data))
        processes.update(set(_ACTIVE_CHILDREN) - baseline)

    try:
        async with EngineParticipant(
            model_settings=MODEL_SETTINGS,
            session_id=str(uuid4()),
            root=tmp_path,
            system="Answer the current question.",
            max_turns=3,
            definitions=[
                {
                    "name": "read",
                    "description": "Read facts",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
            model="fixture-model",
            base_url=model.url,
            token="explicit-local-fixture",
            execute=execute,
            cli_path=cli,
        ) as participant:
            result = await participant.turn(
                str(uuid4()), "What is known?", record=record
            )
            assert result["text"] == "已有两项资料，缺少确认结果，请下次补充。"
            assert len(model.calls) == 3
            assert result["num_turns"] == 3
            assert len(calls) == 2
            assert model.calls[0]["tools"] and model.calls[1]["tools"]
            assert not model.calls[2].get("tools")
            assert "observed fact 2" in str(model.calls[2]["messages"])
            assert any(kind == "ParticipantReplyPhase" for kind, _ in events)
            assert participant.native is None
            assert processes and all(p.returncode is not None for p in processes)
            second = await participant.turn(
                str(uuid4()), "There is new information.", record=record
            )
            assert second["text"] == "新的确认结果已收到。"
            assert model.calls[3]["tools"]
            assert len(calls) == 3 and len({args[:2] for args in calls}) == 3
            assert all(p.returncode is not None for p in processes)
        assert not model.errors
    finally:
        model.close()


@pytest.mark.asyncio
async def test_one_round_actor_cannot_spend_its_reply_on_tools(tmp_path):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    model = FixtureModel([("end_turn", {"type": "text", "text": "请补充确认信息。"})])

    async def execute(*args):
        pytest.fail("a text-only reply must not execute a tool")

    async def record(*args):
        pass

    try:
        async with EngineParticipant(
            model_settings=MODEL_SETTINGS,
            session_id=str(uuid4()),
            root=tmp_path,
            system="Answer the current question.",
            max_turns=1,
            definitions=[
                {
                    "name": "read",
                    "description": "Read facts",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
            model="fixture-model",
            base_url=model.url,
            token="explicit-local-fixture",
            execute=execute,
            cli_path=cli,
        ) as participant:
            result = await participant.turn(
                str(uuid4()), "What is missing?", record=record
            )
            assert result["text"] == "请补充确认信息。"
            assert len(model.calls) == 1 and not model.calls[0].get("tools")
            assert participant.native is None
        assert not model.errors
    finally:
        model.close()


@pytest.mark.asyncio
async def test_reserved_reply_rejects_unsolicited_tools_without_replay(tmp_path):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    model = FixtureModel(
        [
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": f"read-{i}",
                    "name": "mcp__world__read",
                    "input": {},
                },
            )
            for i in range(2)
        ]
    )
    calls = []

    async def execute(*args):
        calls.append(args)
        return {"ok": True, "fact": "known"}

    async def record(*args):
        pass

    try:
        async with EngineParticipant(
            model_settings=MODEL_SETTINGS,
            session_id=str(uuid4()),
            root=tmp_path,
            system="Answer the current question.",
            max_turns=2,
            definitions=[
                {
                    "name": "read",
                    "description": "Read facts",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
            model="fixture-model",
            base_url=model.url,
            token="explicit-local-fixture",
            execute=execute,
            cli_path=cli,
        ) as participant:
            with pytest.raises(RuntimeError, match="native participant turn failed"):
                await participant.turn(str(uuid4()), "What is known?", record=record)
            assert participant.native is None
        assert len(calls) == 1
        assert len(model.calls) == 2
        assert not model.calls[1].get("tools")
        assert not model.errors
    finally:
        model.close()


@pytest.mark.asyncio
async def test_principal_reply_round_keeps_only_the_reply_tool(tmp_path):
    """v3.6 I-18: a principal out of rounds can still speak via notify_assistant."""
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")

    def use(tool, index, arguments):
        return (
            "tool_use",
            {
                "type": "tool_use",
                "id": f"{tool}-{index}",
                "name": "mcp__world__" + tool,
                "input": arguments,
            },
        )

    model = FixtureModel(
        [use("read", i, {}) for i in range(2)]
        + [
            use("notify_assistant", 0, {"text": "资料我看过了，还差确认结果。"}),
            ("end_turn", {"type": "text", "text": "（私有小结）已告诉助理缺项。"}),
        ]
    )
    calls = []

    async def execute(turn_id, native_id, name, arguments):
        calls.append((name, arguments))
        return {"ok": True, "result": {}}

    async def record(*args):
        pass

    definitions = [
        {
            "name": name,
            "description": name,
            "input_schema": {"type": "object", "properties": {}},
        }
        for name in ("read", "notify_assistant")
    ]
    try:
        async with EngineParticipant(
            model_settings=MODEL_SETTINGS,
            session_id=str(uuid4()),
            root=tmp_path,
            system="Answer the current question.",
            max_turns=3,
            max_tool_calls=2,
            definitions=definitions,
            model="fixture-model",
            base_url=model.url,
            token="explicit-local-fixture",
            execute=execute,
            cli_path=cli,
        ) as participant:
            result = await participant.turn(
                str(uuid4()), "What is known?", record=record
            )
        # The information budget (2) is spent, yet the reply still commits.
        assert calls == [
            ("read", {}),
            ("read", {}),
            ("notify_assistant", {"text": "资料我看过了，还差确认结果。"}),
        ]
        assert result["text"] == "（私有小结）已告诉助理缺项。"
        reply_tools = [t["name"] for t in model.calls[2].get("tools") or []]
        assert "mcp__world__notify_assistant" in reply_tools
        assert not model.errors
    finally:
        model.close()


@pytest.mark.asyncio
async def test_mcp_request_id_compat_v1_and_v2():
    """Request ID extraction works on both mcp 1.x (request_context) and mcp 2.x (ctx.request_id)."""
    from types import SimpleNamespace
    from harbor_cua.engine_participant import (
        _bind_mcp_request_id,
        _current_mcp_request_id,
    )

    # mcp 1.x style server exposing .request_context as a @property backed by a
    # ContextVar that raises LookupError outside an active request context.
    from contextvars import ContextVar

    ctx_var: ContextVar[object] = ContextVar("test_mcp_v1_request_ctx")

    class FakeV1Server:
        @property
        def request_context(self):
            return ctx_var.get()

    v1_server = FakeV1Server()
    # Must NOT raise LookupError during initialization outside request context.
    _bind_mcp_request_id(v1_server)
    token = ctx_var.set(SimpleNamespace(request_id=77))
    try:
        assert _current_mcp_request_id(v1_server) == "77"
    finally:
        ctx_var.reset(token)

    # Also verify against the real installed mcp.server.lowlevel.server.Server
    # when available (catches both mcp 1.x and mcp 2.x directly).
    from mcp.server.lowlevel.server import Server as RealMcpServer

    _bind_mcp_request_id(RealMcpServer("lifeworld-test"))

    # mcp 2.x style server exposing get_request_handler / add_request_handler
    seen: list[str] = []

    class FakeV2Server:
        def __init__(self):
            async def base_handler(ctx, params):
                seen.append(_current_mcp_request_id(self))
                return "ok"

            self._handlers = {
                "tools/call": SimpleNamespace(params_type=dict, handler=base_handler)
            }

        def get_request_handler(self, method: str):
            return self._handlers.get(method)

        def add_request_handler(self, method: str, params_type, handler):
            self._handlers[method] = SimpleNamespace(
                params_type=params_type, handler=handler
            )

    v2_server = FakeV2Server()
    _bind_mcp_request_id(v2_server)
    result = await v2_server.get_request_handler("tools/call").handler(
        SimpleNamespace(request_id="req-99"), {"name": "notify_assistant"}
    )
    assert result == "ok" and seen == ["req-99"]
    with pytest.raises(RuntimeError, match="without an active request_id"):
        _current_mcp_request_id(v2_server)
