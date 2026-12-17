import asyncio
import json
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.lifeworld.codecs import NativeObservationReader
from harbor.agents.lifeworld.configuration import IMPORTS, PROTOCOLS, VERSIONS
from harbor.agents.lifeworld.extended import LifeWorldDSH, LifeWorldOpenClaw
from harbor.agents.lifeworld.extended_configuration import runtime_configuration
from harbor.models.task.config import MCPServerConfig
from harbor_cua.native_rpc import NativeProtocolError
from harbor_cua.persistent_session import PersistentRuntimeSession


def configuration(harness, **kwargs):
    values = dict(
        model="example",
        base_url="http://guest-model:19968/v1",
        cwd="/home/user/Documents",
        directory="/home/user/.config/desktop",
        servers=[],
        vision=True,
        gateway_token="local-fixture",
        system_instructions="Task completion contract",
        context_window=200000,
        max_tokens=16384,
    )

    return runtime_configuration(harness, **(values | kwargs))


@pytest.mark.parametrize(
    "cls,harness,version",
    [(LifeWorldOpenClaw, "openclaw", "2026.4.15"), (LifeWorldDSH, "dsh", "0.1.0-rc.7")],
)
def test_profiles_are_pinned_native_adapters(tmp_path, cls, harness, version):
    agent = cls(logs_dir=tmp_path, model_name="example")
    assert agent.name() == harness and agent.version() == version
    assert VERSIONS[harness] == version and PROTOCOLS[harness] == "anthropic"
    assert IMPORTS[harness].endswith(":" + cls.__name__)
    assert agent.CONTROLLER_OWNED_LOGS and agent.REQUIRES_PREINSTALLED
    assert agent.supported_interfaces() == {"gui", "cli"}
    with pytest.raises(ValueError, match="pinned version"):
        cls(logs_dir=tmp_path, version="latest")
    with pytest.raises(ValueError, match="positive"):
        cls(logs_dir=tmp_path, context_window=True)


def test_dsh_uses_multimodal_adapter_durable_schedule_and_fail_closed_mcp():
    plugins = configuration("dsh")
    names = {row["name"] for row in plugins}
    assert "@deepseek-ai/dsh-llm-pi-ai" in names
    assert "@deepseek-ai/dsh-llm-deepseek" not in names
    assert {
        "@deepseek-ai/dsh-schedule",
        "@deepseek-ai/dsh-attachment-local",
        "@deepseek-ai/dsh-session-checkpoint-policy",
    } <= names
    provider = next(
        row["config"]["providers"]["local"] for row in plugins if row["id"] == "model"
    )
    assert provider["apiKeyEnv"] == "DESKTOP_MODEL_API_KEY"
    assert provider["baseURL"] == "http://guest-model:19968"
    assert provider["streamIdleTimeoutMs"] == 900000
    assert provider["retryPolicy"]["mode"] == "normal"
    assert provider["retryPolicy"]["maxRetries"] == 5
    assert provider["models"][0]["input"] == ["text", "image"]
    assert all(
        row["config"]["failOnStartupError"]
        for row in plugins
        if row["id"].startswith("mcp-")
    )


def test_openclaw_is_local_and_has_no_periodic_platform_wakeup():
    config = configuration("openclaw")
    assert config["gateway"]["bind"] == "loopback"
    assert config["agents"]["defaults"]["heartbeat"]["every"] == "0m"
    assert config["models"]["providers"]["local"]["apiKey"] == {
        "source": "env",
        "provider": "default",
        "id": "DESKTOP_MODEL_API_KEY",
    }
    assert config["plugins"]["allow"] == ["desktop-session"]
    assert config["browser"]["enabled"] is False


@pytest.mark.parametrize("harness", ["openclaw", "dsh"])
@pytest.mark.parametrize("changed", [False, True])
async def test_native_echo_before_rpc_ack_requires_exact_user_bytes(
    tmp_path, harness, changed
):
    session = PersistentRuntimeSession(
        None, harness=harness, environment=None, launch_file="/fixture"
    )
    session.input_logs_dir = tmp_path
    session.initial = "initial-input"
    releases = []

    async def retain():
        async def release():
            releases.append("released")

        return release

    async def request(method, params, **_):
        assert method == "prompt" and params["text"] == "Original user text"
        text = "Changed user text" if changed else params["text"]
        if harness == "dsh":
            native_id = "native-message"
            row = {
                "method": "dsh/event",
                "params": {
                    "method": "session.event",
                    "params": {
                        "sessionId": session.session_id,
                        "event": {
                            "type": "agent/inbox/spliced",
                            "data": {
                                "inserted": [
                                    {
                                        "id": native_id,
                                        "role": "user",
                                        "source": {"kind": "user"},
                                        "content": [{"type": "text", "text": text}],
                                    }
                                ]
                            },
                        },
                    },
                },
            }
        else:
            native_id = params["identity"]
            row = {
                "method": "openclaw/hook",
                "params": {
                    "name": "llm_input",
                    "context": {"sessionKey": session.session_id},
                    "event": {"runId": native_id, "prompt": text},
                },
            }
        await session._notification(row, retain)
        return {"native_message_id": native_id}

    session.rpc = SimpleNamespace(request=request, finish_current=AsyncMock())
    if changed:
        with pytest.raises(NativeProtocolError, match="changed submitted"):
            await session.submit("Original user text", session.initial)
        assert not session.initial_accepted.is_set()
    else:
        await session.submit("Original user text", session.initial)
        assert session.initial_accepted.is_set()
        assert len(releases) == 1


@pytest.mark.parametrize("harness", ["openclaw", "dsh"])
async def test_question_returns_windowed_answer_and_rejects_foreign_session(harness):
    # v3.6 I-21: no answer within the window -> marked unanswered; the
    # guest-side tool renders the away-from-keyboard text.
    environment = SimpleNamespace(
        _kwargs={"user_mode": "simulator"},
        ask_user_question=AsyncMock(return_value=None),
        answer_user_question=AsyncMock(side_effect=AssertionError("fabricated answer")),
    )
    session = PersistentRuntimeSession(
        None, harness=harness, environment=environment, launch_file="/fixture"
    )
    params = {
        "session_id": session.session_id,
        "tool_use_id": "native-question",
        "input": {"questions": [{"question": "Proceed?"}]},
    }
    result = await session._question("question", params)
    assert result["answers"] == {} and result["unanswered"] == ["Proceed?"]
    environment.answer_user_question.assert_not_called()
    with pytest.raises(NativeProtocolError, match="owned native session"):
        await session._question("question", params | {"session_id": "foreign"})


def reader(tmp_path, harness):
    (tmp_path / "native-host-inputs.jsonl").write_text(
        json.dumps(
            {
                "source": "initial_task",
                "session_id": "root",
                "native_message_id": "initial",
            }
        )
        + "\n"
    )
    return NativeObservationReader(tmp_path, harness)


def dsh_row(kind, data, session="root", **extra):
    return {
        "method": "dsh/event",
        "params": {
            "method": "session.event",
            "params": {"sessionId": session, "event": {"type": kind, "data": data}},
        },
        **extra,
    }


def test_dsh_evidence_separates_schedule_source_from_user_and_private_reasoning(
    tmp_path,
):
    r = reader(tmp_path, "dsh")
    row = dsh_row(
        "assistant/message",
        {
            "message": {
                "content": [
                    {"type": "reasoning", "text": "private"},
                    {"type": "text", "text": "Progress"},
                ]
            }
        },
    )
    assert r.project(row) == [("assistant_message", {"text": "Progress"})]
    row["params"]["params"]["sessionId"] = "child"
    assert r.project(row) == []
    row = dsh_row(
        "user/message",
        {
            "id": "reminder",
            "source": {"kind": "plugin", "plugin": "schedule"},
            "content": [{"type": "text", "text": "Reminder"}],
        },
    )
    r.project(
        dsh_row(
            "agent/inbox/spliced",
            {
                "inserted": [
                    {"id": "reminder", "role": "user", "source": {"kind": "plugin"}}
                ]
            },
        )
    )
    assert r.project(row) == [
        ("user_message", {"text": "Reminder", "origin": "native_session"})
    ]
    assert r.project(row) == []
    row = dsh_row(
        "user/message",
        {
            "id": "actual-user",
            "source": {"kind": "user"},
            "content": [{"type": "text", "text": "Reply"}],
        },
    )
    r.project(
        dsh_row(
            "agent/inbox/spliced",
            {
                "inserted": [
                    {"id": "actual-user", "role": "user", "source": {"kind": "user"}}
                ]
            },
        )
    )
    from harbor.agents.lifeworld.native_input_evidence import NativeInputOriginPending

    with pytest.raises(NativeInputOriginPending):
        r.project(row)
    (tmp_path / "native-input-identities.jsonl").write_text(
        json.dumps(
            {"native_message_id": "actual-user", "submitted_message_id": "initial"}
        )
        + "\n"
    )
    assert r.project(row) == [("user_message", {"text": "Reply"})]


def test_dsh_screenshot_requires_actual_bytes_and_matching_tool_start(tmp_path):
    r = reader(tmp_path, "dsh")
    r.project(
        dsh_row(
            "tool/call", {"callId": "shot", "name": "screenshot", "arguments": "{}"}
        )
    )
    block = {
        "type": "image",
        "attachment": {"attachmentId": "sha256:fixture", "mediaType": "image/png"},
    }
    row = dsh_row(
        "tool/result",
        {
            "message": {
                "content": [
                    {"type": "tool-result", "toolCallId": "shot", "content": [block]}
                ]
            }
        },
    )
    with pytest.raises(ValueError, match="native bytes"):
        r.project(row)
    row["attachments"] = {
        "sha256:fixture": {"mimeType": "image/png", "data": "aW1hZ2U="}
    }
    output = r.project(row)
    assert output[0][1]["output"] == [
        {"type": "image", "mimeType": "image/png", "data": "aW1hZ2U="}
    ]
    with pytest.raises(ValueError, match="unique timestamped"):
        r.project(row)


def test_openclaw_tool_failure_and_child_filter(tmp_path):
    r = reader(tmp_path, "openclaw")
    context = {"sessionKey": "root", "runId": "run", "toolCallId": "call"}
    row = {
        "method": "openclaw/hook",
        "params": {
            "name": "before_tool_call",
            "context": context,
            "event": {"toolName": "exec", "params": {"command": "false"}},
        },
    }
    assert r.project(row)[0][1]["name"] == "shell"
    row["params"] = {
        "name": "after_tool_call",
        "context": context,
        "event": {"result": {"isError": True, "content": []}},
    }
    assert r.project(row)[0][1]["is_error"] is True
    row["params"]["context"] = context | {"sessionKey": "child"}
    assert r.project(row) == []


@pytest.mark.parametrize("recovered_start", [False, True])
@pytest.mark.parametrize("output_first", [False, True])
@pytest.mark.parametrize("final", ["Delivered", ""])
async def test_openclaw_completion_joins_real_end_and_output_without_injecting_input(
    output_first, final, recovered_start
):
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.latest_input = "run"

    def hook(name, event):
        return {
            "method": "openclaw/hook",
            "params": {
                "name": name,
                "context": {"sessionKey": session.session_id, "runId": "run"},
                "event": event,
            },
        }

    end = hook("agent_end", {"success": True})
    output = hook(
        "llm_output", {"lastAssistant": {"content": [{"type": "text", "text": final}]}}
    )
    events = [
        hook("llm_input", {"runId": "run", "prompt": "Actual input"}),
        *([output, end] if output_first else [end, output]),
        {
            "method": "openclaw/completed",
            "params": {
                "session_id": session.session_id,
                "run_id": "run",
                "outcome": {"status": "ok"},
            },
        },
    ]
    if recovered_start:
        events.insert(
            -1,
            {
                "method": "openclaw/event",
                "params": {
                    "type": "event",
                    "event": "agent",
                    "seq": 10,
                    "payload": {
                        "runId": "run",
                        "sessionKey": session.session_id,
                        "stream": "lifecycle",
                        "data": {"phase": "start"},
                    },
                },
            },
        )
    session.rpc = SimpleNamespace(
        event=AsyncMock(side_effect=events), request=AsyncMock()
    )
    activity = []
    result = await session.execute_turn(
        None, on_activity=lambda: activity.append("active")
    )
    assert result.message == final and activity == ["active"]
    assert session.rpc.event.await_count == 4 + int(recovered_start)
    session.rpc.request.assert_not_awaited()


async def test_close_preserves_shutdown_failure_and_still_closes_transport():
    session = PersistentRuntimeSession(
        None, harness="dsh", environment=None, launch_file="/fixture"
    )
    session.rpc = SimpleNamespace(
        closed=False,
        request=AsyncMock(side_effect=RuntimeError("native shutdown failed")),
        close=AsyncMock(),
    )
    with pytest.raises(RuntimeError, match="shutdown failed"):
        await session.close()
    session.rpc.close.assert_awaited_once_with(force=False)


async def test_openclaw_repeated_cron_session_id_has_distinct_executions(tmp_path):
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.latest_input = "initial-run"
    events = []
    for occurrence in (1, 2):
        execution_id = json.dumps(["native-cron", "native-session", occurrence])
        for name, event in (
            (
                "llm_input",
                {"runId": "native-session", "prompt": f"Scheduled {occurrence}"},
            ),
            ("llm_output", {"lastAssistant": {"content": f"Reply {occurrence}"}}),
            ("agent_end", {"success": True}),
        ):
            events.append(
                {
                    "method": "openclaw/hook",
                    "params": {
                        "name": name,
                        "context": {
                            "sessionKey": session.session_id,
                            "runId": "native-session",
                        },
                        "event": event,
                        "execution_id": execution_id,
                    },
                }
            )
        events.append(
            {
                "method": "openclaw/completed",
                "params": {
                    "session_id": session.session_id,
                    "run_id": "native-session",
                    "execution_id": execution_id,
                    "outcome": {"status": "ok"},
                },
            }
        )
    # A later submitted input still joins its own original native identity.
    for name, event in (
        ("llm_input", {"runId": "host-run", "prompt": "Follow up"}),
        ("llm_output", {"lastAssistant": {"content": "Finished"}}),
        ("agent_end", {"success": True}),
    ):
        events.append(
            {
                "method": "openclaw/hook",
                "params": {
                    "name": name,
                    "context": {"sessionKey": session.session_id, "runId": "host-run"},
                    "event": event,
                },
            }
        )
    events.append(
        {
            "method": "openclaw/completed",
            "params": {
                "session_id": session.session_id,
                "run_id": "host-run",
                "outcome": {"status": "ok"},
            },
        }
    )
    session.input_logs_dir = tmp_path
    session.accepted.add("initial-run")
    session.completed_inputs.add("initial-run")
    pending = iter(events)

    async def receive():
        row = next(pending)
        await session._notification(row, AsyncMock())
        return row

    session.rpc = SimpleNamespace(
        event=receive, request=AsyncMock(), finish_owner=AsyncMock()
    )
    for expected in ("Reply 1", "Reply 2", "Finished"):
        result = await session.execute_turn(None)
        assert result.message == expected
        assert not session.has_pending_native_inputs
    assert len(session.completed_turns) == 3
    assert "native-session" not in session.completed_turns
    session.rpc.request.assert_not_awaited()
    from harbor_cua.user_interaction import visible_assistant_messages

    assert visible_assistant_messages(session) == ("Reply 1", "Reply 2", "Finished")

    observation = reader(tmp_path, "openclaw")
    projected = []
    for row in events[:8]:
        if row["method"] == "openclaw/hook":
            row["params"]["context"]["sessionKey"] = "root"
            projected.extend(observation.project(row))
    assert [value["text"] for kind, value in projected if kind == "user_message"] == [
        "Scheduled 1",
        "Scheduled 2",
    ]


@pytest.mark.parametrize("harness", ["openclaw", "dsh"])
@pytest.mark.parametrize("accepted", [True, False])
async def test_completed_terminal_from_prior_input_is_not_lost(harness, accepted):
    from harbor_cua.explicit_turn import ExplicitTurnProtocol

    s = PersistentRuntimeSession(
        None, harness=harness, environment=None, launch_file="/fixture"
    )
    s.turn_protocol = ExplicitTurnProtocol
    s.latest_input = "later"
    s.accepted = {"later", "earlier"} if accepted else {"later"}
    if harness == "openclaw":
        context = {"sessionKey": s.session_id, "runId": "earlier"}
        events = [
            {
                "method": "openclaw/hook",
                "params": {
                    "context": context,
                    "name": name,
                    "event": data,
                },
            }
            for name, data in [
                ("llm_output", {"lastAssistant": {"content": "交付完成。\n[DONE]"}}),
                ("agent_end", {"success": True}),
            ]
        ]
        events.append(
            {
                "method": "openclaw/completed",
                "params": {
                    "session_id": s.session_id,
                    "run_id": "earlier",
                    "outcome": {"status": "ok"},
                },
            }
        )
    else:
        events = [
            {
                "method": "dsh/event",
                "params": {
                    "method": "session.event",
                    "params": {
                        "sessionId": s.session_id,
                        "event": {"type": name, "data": data},
                    },
                },
            }
            for name, data in [
                ("turn/start", {"turn": 1}),
                ("user/message", {"id": "earlier"}),
                (
                    "assistant/message",
                    {"message": {"id": "answer", "content": "交付完成。\n[DONE]"}},
                ),
                ("turn/end", {"turn": 1, "reason": {"kind": "completed"}}),
            ]
        ]
    s.rpc = SimpleNamespace(event=AsyncMock(side_effect=events))
    if accepted:
        result = await s.execute_turn(None)
        assert result.message.endswith("[DONE]") and s.has_pending_native_inputs
    else:
        with pytest.raises(NativeProtocolError, match="unaccepted input"):
            await s.execute_turn(None)


async def test_openclaw_model_error_is_not_an_empty_successful_turn():
    from harbor.agents.installed.base import AgentAPIError

    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    context = {"sessionKey": session.session_id, "runId": "run"}
    events = [
        {
            "method": "openclaw/hook",
            "params": {
                "name": "agent_end",
                "context": context,
                "event": {"success": True},
            },
        },
        {
            "method": "openclaw/hook",
            "params": {
                "name": "llm_output",
                "context": context,
                "event": {
                    "lastAssistant": {
                        "stopReason": "error",
                        "errorMessage": "401 request rejected",
                        "content": [],
                    }
                },
            },
        },
    ]
    events.append(
        {
            "method": "openclaw/completed",
            "params": {
                "session_id": session.session_id,
                "run_id": "run",
                "outcome": {"status": "error", "error": "401 request rejected"},
            },
        }
    )
    session.rpc = SimpleNamespace(event=AsyncMock(side_effect=events))
    with pytest.raises(AgentAPIError, match="401 request rejected"):
        await session.execute_turn(None)


@pytest.mark.parametrize("scoped_recovery_start", [True, False])
async def test_openclaw_native_compaction_can_recover_an_abandoned_attempt(
    scoped_recovery_start,
):
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.latest_input = "run"

    def hook(name, event):
        return {
            "method": "openclaw/hook",
            "params": {
                "name": name,
                "context": {"sessionKey": session.session_id, "runId": "run"},
                "event": event,
            },
        }

    def lifecycle(data):
        return {
            "method": "openclaw/event",
            "params": {
                "payload": {
                    "runId": "run",
                    **(
                        {"sessionKey": session.session_id}
                        if scoped_recovery_start
                        else {}
                    ),
                    "stream": "lifecycle",
                    "data": data,
                }
            },
        }

    events = [
        hook("llm_input", {"runId": "run", "prompt": "Original input"}),
        lifecycle(
            {"phase": "end", "livenessState": "abandoned", "replayInvalid": True}
        ),
        hook("agent_end", {"success": True}),
        hook(
            "llm_output",
            {
                "lastAssistant": {
                    "stopReason": "error",
                    "errorMessage": "Context overflow",
                    "content": [],
                }
            },
        ),
        lifecycle({"phase": "start"}),
        hook("llm_input", {"runId": "run", "prompt": "Native compacted input"}),
        hook(
            "llm_output",
            {
                "lastAssistant": {
                    "content": [{"type": "text", "text": "Recovered natively"}]
                }
            },
        ),
        hook("agent_end", {"success": True}),
        {
            "method": "openclaw/completed",
            "params": {
                "session_id": session.session_id,
                "run_id": "run",
                "outcome": {"status": "ok"},
            },
        },
    ]
    session.rpc = SimpleNamespace(
        event=AsyncMock(side_effect=events), request=AsyncMock()
    )
    result = await session.execute_turn(None)
    assert result.message == "Recovered natively"
    session.rpc.request.assert_not_awaited()


async def test_openclaw_terminal_gateway_error_does_not_require_model_output():
    from harbor.agents.installed.base import AgentAPIError

    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    row = {
        "method": "openclaw/completed",
        "params": {
            "session_id": session.session_id,
            "run_id": "run",
            "outcome": {"status": "error", "error": "authentication failed"},
        },
    }
    session.rpc = SimpleNamespace(event=AsyncMock(return_value=row))
    with pytest.raises(AgentAPIError, match="authentication failed"):
        await session.execute_turn(None)


async def test_native_wait_releases_the_previous_turns_actual_clock_owner():
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    owner = await asyncio.create_task(asyncio.sleep(0, result=asyncio.current_task()))
    # The wait runs in a new TaskGroup child, rather than the prior turn's task.
    session.completion_owner = owner
    session.rpc = SimpleNamespace(
        finish_owner=AsyncMock(),
        event=AsyncMock(side_effect=RuntimeError("wait reached")),
    )
    with pytest.raises(RuntimeError, match="wait reached"):
        await asyncio.create_task(session.execute_turn(None))
    session.rpc.finish_owner.assert_awaited_once_with(owner)
    assert session.completion_owner is None


@pytest.mark.parametrize("source", ["user_turn", "host_continuation"])
async def test_inline_actor_response_does_not_become_another_initial_task(
    tmp_path, source
):
    from harbor_cua.native_input_provenance import (
        host_generated_input_ids,
        submitted_native_input_ids,
    )

    session = PersistentRuntimeSession(
        None, harness="dsh", environment=None, launch_file="/fixture"
    )
    session.initial = "initial"
    session.input_logs_dir = tmp_path
    session.input_origin = source
    session.submit = AsyncMock()
    session.rpc = SimpleNamespace(
        event=AsyncMock(side_effect=RuntimeError("input submitted"))
    )
    with pytest.raises(RuntimeError, match="input submitted"):
        await session.execute_turn("Actual Actor dialogue")
    record = json.loads((tmp_path / "native-host-inputs.jsonl").read_text())
    assert record["source"] == source and session.initial == "initial"
    identity = record["native_message_id"]
    assert (identity in host_generated_input_ids(tmp_path)) == (
        source == "host_continuation"
    )
    assert (identity in submitted_native_input_ids(tmp_path)) == (source == "user_turn")


def test_dsh_checkpoint_and_pruned_result_do_not_duplicate_actions(tmp_path):
    r = reader(tmp_path, "dsh")
    assert (
        r.project(
            dsh_row(
                "user/message",
                {
                    "id": "checkpoint",
                    "content": [{"type": "text", "text": "Old context"}],
                },
            )
        )
        == []
    )
    assert (
        r.project(
            dsh_row("tool/result", {"surfaceOp": "replace", "message": {"content": []}})
        )
        == []
    )


async def test_openclaw_unscoped_mcp_start_requires_matching_native_completion(
    tmp_path,
):
    from harbor.agents.lifeworld.native_input_evidence import NativeInputOriginPending

    r = reader(tmp_path, "openclaw")
    event = {
        "toolName": "cua-desktop__screenshot",
        "toolCallId": "native-shot",
        "params": {},
    }
    start = {
        "method": "openclaw/hook",
        "params": {
            "name": "before_tool_call",
            "event": event,
            "context": {"toolCallId": "native-shot"},
        },
    }
    with pytest.raises(NativeInputOriginPending):
        r.project(start)
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.input_logs_dir = tmp_path
    end = {
        "method": "openclaw/hook",
        "params": {
            "name": "after_tool_call",
            "event": event | {"result": {"content": []}},
            "context": {
                "sessionKey": "root",
                "runId": "native-run",
                "toolCallId": "native-shot",
            },
        },
    }
    await session._notification(end, None)
    assert r.project(start)[0][1]["call_id"] == "native-shot"
    assert r.project(end)[0][1]["call_id"] == "native-shot"
    start["params"]["event"] = event | {"params": {"changed": True}}
    with pytest.raises(ValueError, match="receipt differs"):
        r.project(start)


async def test_openclaw_image_metadata_requires_original_native_persistence(tmp_path):
    from harbor.agents.lifeworld.native_input_evidence import NativeInputOriginPending

    r = reader(tmp_path, "openclaw")
    context = {"sessionKey": "root", "toolCallId": "real-shot"}
    tool = {
        "toolName": "cua-desktop__screenshot",
        "toolCallId": "real-shot",
        "params": {},
    }

    def hook(name, event):
        return {
            "method": "openclaw/hook",
            "params": {"name": name, "context": context, "event": event},
        }

    r.project(hook("before_tool_call", tool))
    original = {"type": "image", "mimeType": "image/png", "data": "aW1hZ2U="}
    end = hook(
        "after_tool_call",
        tool
        | {
            "result": {
                "content": [
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "bytes": 8,
                        "omitted": True,
                    }
                ]
            }
        },
    )
    with pytest.raises(NativeInputOriginPending):
        r.project(end)
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.input_logs_dir = tmp_path
    persist = hook(
        "tool_result_persist",
        {
            "toolName": tool["toolName"],
            "toolCallId": "real-shot",
            "isSynthetic": False,
            "message": {"content": [original]},
        },
    )
    await session._notification(persist, None)
    assert r.project(end)[0][1]["output"]["content"] == [original]
    assert r.project(persist) == []
    persist["params"]["event"]["isSynthetic"] = True
    with pytest.raises(NativeProtocolError, match="synthetic"):
        await session._notification(persist, None)


def test_dsh_accepts_real_hosts_without_changing_routes_or_merging_servers():
    names = [
        "guide.shiguang.cn",
        "guide-shiguang-cn",
        "mail.yunlan.cn",
        "a" * 64,
        "应用.测试",
        "cua-desktop",
    ]

    def servers(order):
        return [
            MCPServerConfig(
                name=name,
                transport="stdio",
                command="/usr/local/bin/app-connector",
                args=["mailbox", "--host", name],
            )
            for name in order
        ]

    def routes(order):
        return {
            row["config"]["args"][-1]: row["config"]["serverName"]
            for row in configuration("dsh", servers=servers(order))
            if row["name"] == "@deepseek-ai/dsh-mcp-client"
            and row["id"] != "mcp-desktop-contact"
        }

    result = routes(names)
    assert set(result) == set(names)
    assert len(set(result.values())) == len(names)
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name) for name in result.values())
    assert result["cua-desktop"] == "cua-desktop"
    assert result == routes(reversed(names))


def test_openclaw_echo_records_native_boundary_normalization_and_rejects_body_changes():
    node = shutil.which("node")
    if node is None:
        pytest.skip("native JavaScript runtime is unavailable on this controller")
    import harbor_cua

    client = Path(harbor_cua.__file__).parent / "persistent_runtime_client.mjs"
    code = """
import { pathToFileURL } from 'node:url';
const { verifyOpenClawInputEcho: verify } = await import(pathToFileURL(process.argv[1]));
const original = '\\u3000最近饭后不适。\\n请预约消化科。\\r\\n';
const receipt = verify(original.trim(), original, text => text);
const exact = verify(original, original, text => text);
const rejected = [];
for (const changed of [original.trim().replace('消化科', '眼科'),
  original.trim().replace('。\\n请', '。请'), original.trim() + ' changed']) {
  try { verify(changed, original, text => text); rejected.push(false); }
  catch { rejected.push(true); }
}
process.stdout.write(JSON.stringify({receipt, exact, rejected}));
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", code, str(client)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    value = json.loads(result.stdout)
    assert value["receipt"]["text"] == "\u3000最近饭后不适。\n请预约消化科。\r\n"
    assert value["receipt"]["native_text"] == "最近饭后不适。\n请预约消化科。"
    assert "boundary-whitespace" in value["receipt"]["normalization"]
    assert value["exact"]["native_text"] == value["exact"]["text"]
    assert value["rejected"] == [True, True, True]


def test_openclaw_completion_uses_outer_rpc_result_including_exhausted_recovery():
    node = shutil.which("node")
    if node is None:
        pytest.skip("native JavaScript runtime is unavailable on this controller")
    import harbor_cua

    client = Path(harbor_cua.__file__).parent / "persistent_runtime_client.mjs"
    code = """
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
const { openClawRunCompletion: completion } = await import(pathToFileURL(process.argv[1]));
const owned = new Map([['run', 'original user text']]);
const observe = frame => completion(frame, 'session', owned);
for (const payload of [{runId:'run', status:'accepted'},
    {runId:'run', status:'ok', endedAt:123},
    {runId:'foreign', status:'ok', summary:'completed'}]) {
  assert.equal(observe({type:'res', ok:true, payload}), undefined);
}
const frame = {type:'res', ok:true, payload:{runId:'run', status:'ok', summary:'completed', result:{}}};
assert.equal(observe(frame).params.outcome.status, 'ok');
frame.payload.result.meta = {error:{kind:'context_overflow', message:'native retries exhausted'}};
assert.equal(observe(frame).params.outcome.status, 'error');
assert.equal(observe(frame).params.outcome.error, 'native retries exhausted');
const failed = observe({type:'res', ok:false, error:{message:'native request failed'},
  payload:{runId:'run', status:'error', summary:'failed'}});
assert.equal(failed.params.outcome.status, 'error');
assert.equal(failed.params.session_id, 'session');
assert.equal(failed.params.run_id, 'run');
const cronFailure = observe({type:'res',ok:false,payload:{runId:'run',status:'error',
  summary:'native cron job finished',error:'Channel is required (no configured channels detected).'}});
assert.equal(cronFailure.params.outcome.error, 'Channel is required (no configured channels detected).');
"""
    subprocess.run(
        [node, "--input-type=module", "-e", code, str(client)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize(
    "message,retryable",
    [
        ("gateway closed (1000): ", True),
        ("gateway closed (1006): unexpected EOF", True),
        ("gateway closed (1008): policy violation", False),
        ("gateway authentication failed", False),
    ],
)
async def test_native_startup_failure_is_owned_before_agent_input(message, retryable):
    from harbor.models.trial.outcome import WorldEngineFaultError
    from harbor_cua.native_rpc import NativeRequestRejected

    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.rpc = SimpleNamespace(
        connect=AsyncMock(),
        request=AsyncMock(
            side_effect=NativeRequestRejected(
                message, details={"code": -32000, "message": message}
            )
        ),
    )
    with pytest.raises(WorldEngineFaultError) as caught:
        await session.start()
    assert caught.value.failure.retryable is retryable
    assert caught.value.failure.code == "native_harness_startup_failed"
    assert caught.value.failure.phase == "agent_setup"
    assert session.rpc.request.await_args.args[0] == "connect"
    assert not session.accepted


async def test_gateway_rejection_after_submission_is_not_reclassified_as_startup():
    from harbor_cua.native_rpc import NativeRequestRejected

    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.rpc = SimpleNamespace(
        request=AsyncMock(side_effect=NativeRequestRejected("gateway closed (1000): "))
    )
    with pytest.raises(NativeRequestRejected):
        await session.submit("actual user input", "input")


@pytest.mark.parametrize("profile", [LifeWorldOpenClaw, LifeWorldDSH])
async def test_persistent_profiles_stage_only_the_primary_bootstrap(tmp_path, profile):
    agent = profile(
        logs_dir=tmp_path,
        model_name="fixture",
        working_directory="/home/user/Documents",
        config_directory="/home/user/.config/desktop",
    )
    agent._model_capabilities = {"supports_vision": True}
    agent._model_token_limits = {"context_window": 524288, "max_output_tokens": 131072}
    agent.model_service_config = lambda: {
        "base_url": "http://guest-model:19968",
        "api_key": "fixture-only",
        "protocol": "anthropic",
        "model": "fixture",
    }
    environment = SimpleNamespace(
        default_user="user",
        evaluator_runtime_user=lambda: "user",
        open_native_process=AsyncMock(),
        complete_native_bootstrap=AsyncMock(),
        guest_model_base_url=lambda value: value,
        exec=AsyncMock(side_effect=AssertionError("setup crossed primary barrier")),
    )
    await agent.setup(environment)
    environment.exec.assert_not_awaited()
    environment.open_native_process.assert_not_awaited()
    command = agent._native_transport.config["argv"]
    assert command[:3] == ["/usr/bin/python3", "-I", "-c"]
    assert "hashlib.sha256" in command[3]
    assert "runtime.json" in command[3] and "launch.json" in command[3]
    assert (
        "/usr/local/lib/desktop-helpers/clients/persistent_runtime_client.mjs"
        in command[3]
    )
    assert "os.execvpe" in command[3]
    assert agent._native_transport._prepared


def test_openclaw_argument_validation_rejection_is_a_native_attempt(tmp_path):
    from harbor.agents.lifeworld.extended_codecs import persistent_event

    (tmp_path / "native-host-inputs.jsonl").write_text(
        json.dumps({"source": "initial_task", "session_id": "agent:main:main"}) + "\n"
    )
    reader = SimpleNamespace(
        root=tmp_path, harness="openclaw", tool_starts=set(), completed_tools=set()
    )
    row = {
        "method": "openclaw/hook",
        "params": {
            "name": "after_tool_call",
            "context": {"sessionKey": "agent:main:main", "toolCallId": "rejected-call"},
            "event": {
                "toolName": "cua-desktop__click",
                "params": {"coordinate": "[135, 46]"},
                "error": "Validation failed for tool",
                "result": {"content": []},
            },
        },
    }
    result = persistent_event(reader, row)
    assert [r[0] for r in result] == ["tool_call", "tool_result"]
    assert result[0][1]["arguments"] == {"coordinate": "[135, 46]"}
    from harbor.agents.lifeworld.events import validate_event

    for index, (kind, data) in enumerate(result):
        validate_event(
            {
                "external_event_id": f"rejected:{index}",
                "observed_at": "2026-10-28T00:00:00+00:00",
                "kind": kind,
                "data": data,
            }
        )
    assert result[1][1]["is_error"] is True
    with pytest.raises(ValueError, match="unique timestamped call"):
        persistent_event(reader, row)


def test_gateway_startup_preserves_sdk_reconnect_before_first_input():
    import harbor_cua

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the pinned native client")
    client = Path(harbor_cua.__file__).parent / "persistent_runtime_client.mjs"
    code = r"""
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {gatewayStartupConnectError: onError} = await import(pathToFileURL(process.argv[1]));
const rejected=[];
for (const error of [Object.assign(new Error('refused'),{code:'ECONNREFUSED'}),
                    Object.assign(new Error('reset'),{code:'ECONNRESET'}),
                    new Error('gateway closed (1000): '),
                    new Error('gateway closed (1006): unexpected EOF')]) {
  onError(error, e=>rejected.push(e));
}
assert.equal(rejected.length,0,'adapter aborted the native startup reconnect');
for (const error of [new Error('gateway closed (1008): unauthorized'),
                    new Error('gateway closed (1000): authentication failed'),
                    new Error('gateway connect challenge missing nonce'),
                    new Error('invalid native configuration')]) {
  onError(error,e=>rejected.push(e));assert.equal(rejected.at(-1),error);
}
assert.equal(rejected.length,4);
"""
    subprocess.run(
        [node, "--input-type=module", "-e", code, str(client)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )


def _write_rejection_stream(root, rows):
    (root / "native-host-inputs.jsonl").write_text(
        json.dumps(
            {
                "source": "initial_task",
                "session_id": "root",
                "native_message_id": "initial",
            }
        )
        + "\n"
    )
    (root / "native-events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    (root / "native-events.timing.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "line": index,
                    "world_time": f"2026-11-02T10:00:0{index}+08:00",
                    "host_observed_at": "2026-10-28T00:00:00+00:00",
                    "source_id": f"native-rejection:{index}",
                }
            )
            + "\n"
            for index in range(1, len(rows) + 1)
        )
    )


def test_openclaw_rejection_survives_live_sync_final_sync_and_trajectory_export(
    tmp_path,
):
    args = {"coordinate": "[135, 46]"}

    def hook(name, identity, arguments, **extra):
        return {
            "method": "openclaw/hook",
            "params": {
                "name": name,
                "context": {"sessionKey": "root", "toolCallId": identity},
                "event": {
                    "toolName": "cua-desktop__click",
                    "params": arguments,
                    **extra,
                },
            },
        }

    rejected = hook(
        "after_tool_call",
        "bad-call",
        args,
        error="coordinate must be array",
        result={"content": [{"type": "text", "text": "coordinate must be array"}]},
    )
    corrected = {"coordinate": [135, 46]}
    rows = [
        rejected,
        hook("before_tool_call", "good-call", corrected),
        hook(
            "after_tool_call",
            "good-call",
            corrected,
            result={"content": [{"type": "text", "text": "Clicked"}]},
        ),
    ]
    _write_rejection_stream(tmp_path, rows)
    agent = LifeWorldOpenClaw(logs_dir=tmp_path, model_name="fixture")
    agent.sync_observations()
    agent.finalize_observations()
    agent.populate_context_post_run(SimpleNamespace())
    observations = [
        json.loads(line)
        for line in (tmp_path / "agent-observations.jsonl").read_text().splitlines()
    ]
    assert [row["kind"] for row in observations] == [
        "tool_call",
        "tool_result",
        "tool_call",
        "tool_result",
    ]
    assert observations[0]["data"] == {
        "call_id": "bad-call",
        "name": "cua-desktop__click",
        "arguments": args,
    }
    assert (
        observations[0]["observed_at"]
        == observations[1]["observed_at"]
        == "2026-11-02T10:00:01+08:00"
    )
    assert observations[1]["data"]["is_error"] is True
    assert observations[2]["data"]["arguments"] == corrected
    assert observations[3]["data"]["is_error"] is False
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert [
        c["tool_call_id"]
        for step in trajectory["steps"]
        for c in step.get("tool_calls", [])
    ] == ["bad-call", "good-call"]
    assert rows[0]["params"]["event"]["params"] == args


def test_malformed_native_observation_is_evidence_fault_not_agent_failure(tmp_path):
    from harbor.models.trial.outcome import EvidenceFaultError, TrialStatus

    row = {
        "method": "openclaw/hook",
        "params": {
            "name": "before_tool_call",
            "context": {"sessionKey": "root", "toolCallId": "bad"},
            "event": {"toolName": "shell", "params": [], "toolCallId": "bad"},
        },
    }
    _write_rejection_stream(tmp_path, [row])
    agent = LifeWorldOpenClaw(logs_dir=tmp_path, model_name="fixture")
    with pytest.raises(
        EvidenceFaultError, match="arguments are not an object"
    ) as captured:
        agent.sync_observations()
    assert captured.value.failure.status == TrialStatus.EVIDENCE_FAULTED
    assert captured.value.failure.code == "native_observation_invalid"
    assert isinstance(captured.value.__cause__, ValueError)


def test_openclaw_outer_result_observer_retains_native_final_across_disconnect():
    node = shutil.which("node")
    if node is None:
        pytest.skip("native JavaScript runtime is unavailable")
    import harbor_cua

    plugin = Path(harbor_cua.__file__).parent / "openclaw_session_plugin.mjs"
    code = """
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {NativeGatewayResults} = await import(pathToFileURL(process.argv[1]));
const results = new NativeGatewayResults('owned');
const native = new Map();
results.noteInput('run', 'owned');
native.set('agent:run', {ok:true, payload:{runId:'run', status:'accepted'}});
assert.deepEqual(await results.query({runId:'run',sessionKey:'owned',timeoutMs:0},native), {state:'pending'});
native.set('chat:run', {ok:false,payload:{runId:'run',status:'error',summary:'inner compaction attempt'}});
assert.deepEqual(await results.query({runId:'run',sessionKey:'owned',timeoutMs:0},native), {state:'pending'});
assert.throws(() => results.release({runId:'run',sessionKey:'owned'}), /pending/);
const pending = results.query({runId:'run',sessionKey:'owned'},native);
const outer = {ts:123,ok:true,payload:{runId:'run',status:'ok',summary:'completed',result:{payloads:[{text:'Actual native answer'}]}}};
assert.equal(native.set('agent:run',outer), native);
assert.deepEqual(native.get('agent:run'), outer);
native.delete('agent:run'); // The native TTL can expire while the socket is down.
const recovered = await pending;
assert.equal(recovered.state,'completed');
assert.deepEqual(recovered.entry.payload,outer.payload);
outer.payload.result.payloads[0].text = 'later mutation';
assert.equal(recovered.entry.payload.result.payloads[0].text,'Actual native answer');
assert.deepEqual(results.release({runId:'run',sessionKey:'owned'}),{released:true});
assert.deepEqual(results.release({runId:'run',sessionKey:'owned'}),{released:true});
await assert.rejects(results.query({runId:'foreign',sessionKey:'owned',timeoutMs:0},native),/outside/);
await assert.rejects(results.query({runId:'run',sessionKey:'foreign',timeoutMs:0},native),/outside/);
assert.equal(native.has('chat:run'),true); // Observer release never edits native state.
results.noteInput('failed','owned');
const waiting = results.query({runId:'failed',sessionKey:'owned'},native);
const failure = {ts:124,ok:false,payload:{runId:'failed',status:'error',summary:'native outer failure'},error:{code:'UNAVAILABLE',message:'actual error'}};
native.set('agent:failed', failure);
assert.deepEqual((await waiting).entry, failure);
"""
    subprocess.run(
        [node, "--input-type=module", "-e", code, str(plugin)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_openclaw_agent_turn_cron_owns_completion_after_native_delivery():
    node = shutil.which("node")
    if node is None:
        pytest.skip("native JavaScript runtime is unavailable")
    import harbor_cua

    plugin = Path(harbor_cua.__file__).parent / "openclaw_session_plugin.mjs"
    code = """
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {NativeGatewayResults} = await import(pathToFileURL(process.argv[1]));
const observer = new NativeGatewayResults('owned'), native = new Map();
let seq=0;
const emit = payload => observer.captureBroadcast(JSON.stringify({type:'event',event:'cron',seq:++seq,payload}));
const cronInput = runId => observer.noteInput(runId,'owned',{trigger:'cron',nativeSessionId:runId});
const executionId = cronInput('actual-native-run');
const query={runId:'actual-native-run',executionId,sessionKey:'owned',timeoutMs:0};
emit({action:'started',jobId:'job',runAtMs:100});
assert.equal((await observer.query(query,native)).state,'pending');
// Inner agent completion and unrelated jobs cannot close the owned outer run.
native.set('chat:actual-native-run',{ok:true,payload:{runId:'actual-native-run',status:'ok',summary:'inner attempt'}});
emit({action:'finished',jobId:'foreign',sessionKey:'other',sessionId:'actual-native-run',status:'ok',runAtMs:100,durationMs:20});
emit({action:'finished',jobId:'foreign',sessionKey:'owned',sessionId:'unobserved',status:'ok',runAtMs:100,durationMs:20});
assert.equal((await observer.query(query,native)).state,'pending');
const pending=observer.query({...query,timeoutMs:30000},native);
const failure={action:'finished',jobId:'job',sessionId:'actual-native-run',sessionKey:'owned',
  status:'error',error:'Channel is required (no configured channels detected).',runAtMs:100,durationMs:35};
emit(failure);
const completed=await pending;
assert.equal(completed.state,'completed');
assert.equal(completed.entry.source,'native_cron_finished');
assert.equal(completed.entry.executionId,executionId);
assert.equal(completed.entry.payload.runId,'actual-native-run');
assert.equal(completed.entry.ok,false);
assert.equal(completed.entry.payload.error,failure.error);
assert.deepEqual(completed.entry.payload.result.cron,failure);
assert.equal(completed.entry.ts,135);
failure.error='later mutation';
assert.notEqual(completed.entry.payload.error,failure.error);
// The retained receipt is independent of a lost client broadcast and native RPC cache.
native.clear();
assert.deepEqual(await observer.query(query,native),completed);
assert.deepEqual(observer.release(query),{released:true});
const first=cronInput('successful-native-run');
emit({action:'finished',jobId:'successful-job',sessionId:'successful-native-run',sessionKey:'owned',
  status:'ok',runAtMs:200,durationMs:10});
const firstQuery={runId:'successful-native-run',executionId:first,sessionKey:'owned',timeoutMs:0};
assert.equal((await observer.query(firstQuery,native)).entry.ok,true);
// A later cron invocation really reuses the pinned SDK's sessionId as runId.
// It must not inherit the first completion; an inner retry keeps its identity.
const second=cronInput('successful-native-run');
assert.notEqual(second,first);
assert.equal(cronInput('successful-native-run'),second);
const secondQuery={...firstQuery,executionId:second};
assert.equal((await observer.query(secondQuery,native)).state,'pending');
observer.release(firstQuery); // A delayed acknowledgement cannot erase run two.
assert.equal((await observer.query(secondQuery,native)).state,'pending');
emit({action:'finished',jobId:'successful-job',sessionId:'successful-native-run',sessionKey:'owned',
  status:'ok',runAtMs:300,durationMs:12});
const secondResult=(await observer.query(secondQuery,native)).entry;
assert.equal(secondResult.ok,true);
assert.equal(secondResult.payload.runId,'successful-native-run');
assert.equal(secondResult.payload.result.cron.runAtMs,300);
assert.equal(secondResult.executionId,second);
await assert.rejects(observer.query({...secondQuery,runId:'foreign'},native),/outside/);
cronInput('malformed');
assert.throws(()=>emit({action:'finished',jobId:'bad',sessionId:'malformed',sessionKey:'owned',status:'ok'}),/invalid native cron/);
assert.equal(native.size,0); // Observation must never mutate native jobs or RPC state.
observer.captureCron({sessionKey:'owned',runId:'heartbeat',phase:'start'});
observer.captureCron({sessionKey:'owned',runId:'heartbeat',phase:'completed',
  result:[{isError:true,text:'Native reply generation failed'}]});
assert.equal((await observer.query({runId:'heartbeat',sessionKey:'owned',timeoutMs:0},native)).entry.payload.error,
  'Native reply generation failed');
"""
    subprocess.run(
        [node, "--input-type=module", "-e", code, str(plugin)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_openclaw_tick_recovery_retries_only_observation_and_preserves_policy_errors():
    node = shutil.which("node")
    if node is None:
        pytest.skip("native JavaScript runtime is unavailable")
    import harbor_cua

    client = Path(harbor_cua.__file__).parent / "persistent_runtime_client.mjs"
    code = """
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {NativeGatewayRecovery} = await import(pathToFileURL(process.argv[1]));
const calls=[], audit=[], faults=[];
let recovery;
recovery = new NativeGatewayRecovery(async (method,params) => {
  calls.push({method,params:structuredClone(params)});
  if(calls.length===1) {
    assert.equal(recovery.close(4000,'tick timeout'),true);
    setTimeout(()=>recovery.hello(),2);
    throw new Error('gateway closed (4000): tick timeout');
  }
  return {state:'completed',entry:{ok:true,payload:{runId:'run',status:'ok',summary:'completed'}}};
}, {notify:event=>audit.push(event), fail:error=>faults.push(error), timeoutMs:100});
recovery.hello();
const result=await recovery.read('desktop_session.run_result',{runId:'run',sessionKey:'owned'});
assert.equal(result.state,'completed');
assert.equal(calls.length,2);
assert.deepEqual(calls[0],calls[1]);
assert.deepEqual(audit.map(x=>x.phase),['disconnected','reconnected']);
assert.equal(faults.length,0);
await assert.rejects(recovery.read('agent',{message:'must never be sent'}),/cannot submit/);
assert.equal(calls.length,2);
assert.equal(recovery.close(1008,'policy violation'),false);
assert.equal(recovery.close(1000,'normal shutdown'),false);
assert.equal(recovery.close(1006,'application failure'),false);
assert.equal(recovery.close(1006,''),true);
recovery.hello();
assert.deepEqual(audit.slice(-2).map(x=>x.phase),['disconnected','reconnected']);
const policy=new Error('native authentication refused');
recovery.abort(policy);
await assert.rejects(recovery.read('agent.wait',{runId:'run'}),error=>error===policy);

const bounded = new NativeGatewayRecovery(async()=>{throw new Error('gateway not connected');},
  {timeoutMs:10, fail:error=>faults.push(error)});
bounded.hello();
await assert.rejects(bounded.read('agent.wait',{runId:'run'}),/deadline/);
bounded.abort(new Error('fixture closed'));
const bad=new NativeGatewayRecovery(async()=>{throw policy;},{timeoutMs:100});
bad.hello();
await assert.rejects(bad.read('agent.wait',{runId:'run'}),error=>error===policy);
bad.abort(policy);
"""
    subprocess.run(
        [node, "--input-type=module", "-e", code, str(client)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_openclaw_gateway_and_workspace_plugin_registrations_share_only_owned_observations():
    node = shutil.which("node")
    if node is None:
        pytest.skip("native JavaScript runtime is unavailable")
    import harbor_cua

    plugin = Path(harbor_cua.__file__).parent / "openclaw_session_plugin.mjs"
    code = """
import assert from 'node:assert/strict';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import fs from 'node:fs/promises';
import readline from 'node:readline';
import {pathToFileURL} from 'node:url';
const {default:register} = await import(pathToFileURL(process.argv[1]));
const directory=await fs.mkdtemp(path.join(os.tmpdir(),'native-plugin-registry-'));
const socket=path.join(directory,'session.sock'), connections=new Set();
let readyReplies=0;
const server=net.createServer(peer=>{
 connections.add(peer);peer.on('close',()=>connections.delete(peer));
 const input=readline.createInterface({input:peer});
 input.on('line',line=>{const row=JSON.parse(line);if(row.method==='openclaw/ready')readyReplies++;peer.write(JSON.stringify({id:row.id,result:{}})+'\\n');});
});
await new Promise(resolve=>server.listen(socket,resolve));
process.env.DESKTOP_SESSION_ID='owned';
process.env.DESKTOP_SESSION_SOCKET=socket;
const registry=()=>{
 const hooks=new Map(), methods=new Map();
 register({pluginConfig:{instructions:'Author fixture only'},on:(name,fn)=>hooks.set(name,fn),
   registerGatewayMethod:(name,fn)=>methods.set(name,fn),registerTool:()=>{},registerChannel:()=>{}});
 return {hooks,methods};
};
try {
 const gateway=registry();
 const workspace=registry(); // Native loader has a different workspace cache key.
 await workspace.hooks.get('llm_input')({runId:'run',prompt:'actual original'},
                                     {sessionKey:'owned',runId:'run'});
 const cache=new Map([['agent:run',{ok:true,payload:{runId:'run',status:'accepted'}}]]);
 async function query(reg,runId,sessionKey='owned') {
  let answer;
  await reg.methods.get('desktop_session.run_result')({
   params:{runId,sessionKey,timeoutMs:0},context:{dedupe:cache},
   respond:(ok,payload,error)=>{answer={ok,payload,error};}});
  return answer;
 }
 const pending=await query(gateway,'run');
 assert.equal(pending.ok,true,JSON.stringify(pending));
 assert.equal(pending.payload.state,'pending');
 assert.equal((await query(gateway,'foreign')).ok,false);
 assert.equal((await query(gateway,'run','foreign')).ok,false);
 cache.set('agent:run',{ts:123,ok:true,payload:{runId:'run',status:'ok',summary:'completed'}});
 assert.equal((await query(gateway,'run')).payload.state,'completed');
 process.env.DESKTOP_SESSION_ID='other';
 const other=registry();
 assert.equal((await query(other,'run','other')).ok,false);
 while(readyReplies<3)await new Promise(resolve=>setImmediate(resolve));
 await new Promise(resolve=>setImmediate(resolve));
} finally {
 for(const peer of connections)peer.destroy();
 await new Promise(resolve=>server.close(resolve));
 await fs.rm(directory,{recursive:true,force:true});
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", code, str(plugin)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_native_gateway_event_gap_recovers_original_frames_and_keeps_boundaries():
    node = shutil.which("node")
    if node is None:
        pytest.skip("native JavaScript runtime is unavailable")
    import harbor_cua

    module = Path(harbor_cua.__file__).parent / "native_gateway_events.mjs"
    code = """
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {NativeGatewayEventJournal: Journal, NativeGatewayEventStream: Stream} = await import(pathToFileURL(process.argv[1]));
const journal = new Journal('owned');
const original = [
 {type:'event',event:'tick',seq:1,payload:{ts:10}},
 {type:'event',event:'cron',seq:2,payload:{action:'started',jobId:'actual-job'}},
 {type:'event',event:'agent',seq:3,payload:{runId:'native',stream:'lifecycle',data:{phase:'end'}}},
 {type:'event',event:'tick',seq:4,payload:{ts:20}},
];
for(const frame of original) journal.capture(JSON.stringify(frame));
const effects=[], audit=[], requests=[];
const stream = new Stream({
 read: async params => {requests.push(structuredClone(params));return journal.query({sessionKey:'owned',...params});},
 dispatch: frame => effects.push(structuredClone(frame)), audit: row => audit.push(row), acknowledgeEvery:3,
});
await stream.accept(original[0]);
await stream.accept(original[3]); // Frames 2 and 3 did not reach the socket.
assert.deepEqual(effects, original);
assert.deepEqual(requests,[{afterSeq:1,throughSeq:3,ackSeq:1,offset:0},{afterSeq:4,throughSeq:4,ackSeq:4}]);
assert.equal(audit[0].source,'native_gateway_original_broadcasts');
assert.equal(audit[0].recovered_frames,2);
assert.equal(journal.frames.size,0); // Only observed metadata was acknowledged.
// Force Unicode and one original frame to cross many private response pages.
const paged = new Journal('owned',{pageChars:17});
const long = {...original[1],payload:{jobId:'本人的原生任务😀'.repeat(40)}};
for(const frame of [original[0],long,original[2],original[3]])paged.capture(JSON.stringify(frame));
const delivered=[], paging=[];
const resumed = new Stream({read:async params=>paged.query({sessionKey:'owned',...params}),dispatch:frame=>delivered.push(frame),audit:e=>paging.push(e)});
await resumed.accept(original[0]);await resumed.accept(original[3]);
assert.deepEqual(delivered,[original[0],long,original[2],original[3]]);
assert.ok(paging[0].query_pages>2);

assert.throws(()=>journal.query({sessionKey:'foreign',afterSeq:4,throughSeq:4,ackSeq:4}),/outside/);
assert.throws(()=>journal.query({sessionKey:'owned',afterSeq:1,throughSeq:3,ackSeq:1}),/unavailable/);
assert.deepEqual(journal.query({sessionKey:'owned',afterSeq:4,throughSeq:4,ackSeq:4}),{fragments:[]}); // Lost ACK response is safely repeatable.
const small=new Journal('owned',{maxFrames:1});
small.capture(JSON.stringify(original[0]));small.capture(JSON.stringify(original[1]));
assert.throws(()=>small.query({sessionKey:'owned',afterSeq:0,throughSeq:0,ackSeq:0}),/capacity/);
const missing=new Journal('owned');
missing.capture(JSON.stringify(original[0]));missing.capture(JSON.stringify(original[3]));
assert.throws(()=>missing.query({sessionKey:'owned',afterSeq:1,throughSeq:3,ackSeq:1}),/missing original/);
for(const fragments of [[],[{seq:99,offset:0,total:1,raw:'x'}],[original[1],original[2]]]) {
 const delivered=[];
 const bad=new Stream({read:async()=>({fragments}),dispatch:f=>delivered.push(f)});
 await bad.accept(original[0]);
 await assert.rejects(bad.accept(original[3]),/omitted|identity|original frame/);
 assert.deepEqual(delivered,[original[0]]); // An incomplete range never partially changes the projection.
}
const repeated=new Stream({read:async()=>({fragments:[]}),dispatch:()=>{}});
await repeated.accept(original[0]);
await assert.rejects(repeated.accept(original[0]),/repeated/);
"""
    subprocess.run(
        [node, "--input-type=module", "-e", code, str(module)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )


async def test_close_does_not_time_out_a_committed_shutdown_lease_return(
    monkeypatch,
):
    """R135 note/OpenClaw: shutdown was acknowledged, then its output lease
    return (release-output behind a World settlement) exceeded the old shared
    20 s timer and voided a completed episode as native_session_close_timeout."""
    from harbor_cua import persistent_session

    monkeypatch.setattr(persistent_session, "SHUTDOWN_ACK_TIMEOUT_SEC", 0.05)
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )

    async def slow_release():
        await asyncio.sleep(0.2)

    session.rpc = SimpleNamespace(
        closed=False,
        observed_failure=False,
        request=AsyncMock(return_value={}),
        finish_current=AsyncMock(side_effect=slow_release),
        close=AsyncMock(),
    )
    await session.close()
    session.rpc.finish_current.assert_awaited_once()
    session.rpc.close.assert_awaited_once_with(force=False)


async def test_close_force_reaps_a_runtime_that_ignores_shutdown(monkeypatch):
    from harbor_cua import persistent_session

    monkeypatch.setattr(persistent_session, "SHUTDOWN_ACK_TIMEOUT_SEC", 0.02)
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )

    async def never_acknowledged(*_):
        await asyncio.Event().wait()

    session.rpc = SimpleNamespace(
        closed=False,
        observed_failure=False,
        request=AsyncMock(side_effect=never_acknowledged),
        finish_current=AsyncMock(),
        close=AsyncMock(),
    )
    await session.close()
    session.rpc.finish_current.assert_not_awaited()
    session.rpc.close.assert_awaited_once_with(force=True)


def _openclaw_tool_failure_events(session, *, reply, failure_origin="model_output"):
    context = {"sessionKey": session.session_id, "runId": "run"}
    return [
        {
            "method": "openclaw/completed",
            "params": {
                "session_id": session.session_id,
                "run_id": "run",
                "outcome": {
                    "status": "error",
                    "failure_origin": failure_origin,
                    "error": "⚠️ 📝 Edit: in /tmp/submit_case.py failed",
                },
            },
        },
        {
            "method": "openclaw/hook",
            "params": {"name": "agent_end", "context": context, "event": {"success": True}},
        },
        {
            "method": "openclaw/hook",
            "params": {
                "name": "llm_output",
                "context": context,
                "event": {
                    "lastAssistant": {
                        "stopReason": "stop",
                        "content": [{"type": "text", "text": reply}] if reply else [],
                    }
                },
            },
        },
    ]


async def test_openclaw_agent_tool_failure_with_reply_is_not_a_model_fault():
    """v3.6 I-9: OpenClaw marks a turn whose own tool call failed as a
    model_output error; with a delivered reply it is the agent's outcome."""
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.accepted.add("run")
    session.latest_input = "run"
    events = _openclaw_tool_failure_events(session, reply="已提交，请查看邮件。")
    session.rpc = SimpleNamespace(event=AsyncMock(side_effect=events))
    result = await session.execute_turn(None)
    assert session.final == "已提交，请查看邮件。"
    assert result is not None


async def test_openclaw_model_output_error_without_reply_is_still_a_model_fault():
    from harbor.agents.installed.base import AgentAPIError

    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    events = _openclaw_tool_failure_events(session, reply="")
    session.rpc = SimpleNamespace(event=AsyncMock(side_effect=events))
    with pytest.raises(AgentAPIError, match="OpenClaw model request failed"):
        await session.execute_turn(None)
