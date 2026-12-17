import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch, AsyncMock
from native_model_fixture import FixtureModel
import pytest
import subprocess
from test_native_stdio_transport import LocalEnvironment
from harbor_cua.claude_sdk import CuaClaudeSDK
from harbor.models.agent.context import AgentContext
from harbor_cua.claude_code import CuaClaudeCode
from harbor_cua.user_interaction import current_user_request_id
from harbor_cua.native_final import NativeFinalTextProtocol


class Environment(LocalEnvironment):
    def __init__(self):
        self.messages = []
        self.questions = []
        self.accepted = []
        self.terminal_actions = []

    def user_simulator_enabled(self):
        return True

    async def agent_turn_terminated(self):
        return bool(self.terminal_actions)

    async def record_agent_termination(self, action):
        self.terminal_actions.append(action)

    async def resolve_user_turn(self, message):
        self.messages.append((message, current_user_request_id()))
        return "Check the previous background command, and then ask my choice."

    async def answer_user_question(self, question):
        self.questions.append((question, current_user_request_id()))
        return "Approve the selected application."

    async def pending_user_messages(self, cursor):
        return (
            []
            if cursor
            else [
                {
                    "message_id": "user-notification-1",
                    "sequence": 1,
                    "text": "Please keep the application in my personal account.",
                }
            ]
        )

    async def acknowledge_native_user_message(self, message_id, receipt):
        self.accepted.append((message_id, receipt))
        return True


@pytest.mark.asyncio
async def test_native_sdk_episode_preserves_children_and_routes_questions(tmp_path):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip(
            "requires explicit HARBOR_CUA_TEST_CLAUDE pointing to pinned native CLI"
        )
    assert subprocess.check_output([cli, "--version"], text=True).startswith("2.1.170 ")
    with tempfile.TemporaryDirectory(prefix="lw-sdk-production-") as directory:
        root = Path(directory)
        pid_file = root / "child.pid"
        model = FixtureModel(
            [
                (
                    "tool_use",
                    [
                        {
                            "type": "text",
                            "text": "I will check the application before delivering it.",
                        },
                        {
                            "type": "tool_use",
                            "id": "native-background",
                            "name": "Bash",
                            "input": {
                                "command": f"echo $$ > {pid_file}; sleep 240; echo done",
                                "run_in_background": True,
                                "description": "Start a background fixture",
                            },
                        },
                    ],
                ),
                (
                    "tool_use",
                    [
                        {"type": "text", "text": "I need one choice first."},
                        {
                            "type": "tool_use",
                            "id": "native-question",
                            "name": "AskUserQuestion",
                            "input": {
                                "questions": [
                                    {
                                        "question": "Confirm the selected application?",
                                        "header": "Confirm",
                                        "multiSelect": False,
                                        "options": [
                                            {
                                                "label": "Approve",
                                                "description": "Proceed with the selection",
                                            },
                                            {
                                                "label": "Refuse",
                                                "description": "Do not proceed",
                                            },
                                        ],
                                    }
                                ],
                            },
                        },
                    ],
                ),
                (
                    "tool_use",
                    {
                        "type": "tool_use",
                        "id": "native-check",
                        "name": "Bash",
                        "input": {
                            "command": f'pid=$(cat {pid_file}); kill -0 "$pid" && echo NATIVE_CHILD_SURVIVED; sleep 0.1; echo USER_QUESTION_FOLLOWUP',
                            "description": "Continue after the user answer and wait in a real tool",
                        },
                    },
                ),
                (
                    "end_turn",
                    {
                        "type": "text",
                        "text": "The child survived and the user confirmed.",
                    },
                ),
            ]
        )
        try:
            env = Environment()
            agent = CuaClaudeSDK(
                harness_profile_import_path="harbor.agents.lifeworld.cua_profile:PROFILE",
                logs_dir=root / "logs",
                model_name="fixture-model",
                working_directory=str(root),
                config_directory=str(root / "config"),
                extra_env={
                    "ANTHROPIC_BASE_URL": model.url,
                    "ANTHROPIC_API_KEY": "explicit-local-fixture",
                    "ANTHROPIC_AUTH_TOKEN": "explicit-local-fixture",
                },
            )
            agent.native_transport_root = str(root / "transport")
            # Exercise LifeWorld's actual routing with a local process fixture;
            # native World clock receipts have separate provider coverage.
            agent.NATIVE_TURN_PROTOCOL = NativeFinalTextProtocol
            agent._claude_path_shell_prefix = lambda: (
                f"export PATH={Path(cli).parent}:$PATH; "
            )
            with patch.object(CuaClaudeCode, "setup", new=AsyncMock()):
                await agent.setup(env)
            await agent.run("Start the background command.", env, AgentContext())
            await env.exec("true")
            events = [
                json.loads(x)
                for x in (root / "transport/stdout.jsonl").read_text().splitlines()
            ]
            results = [x for x in events if x.get("type") == "result"]
            (tmp_path / "captured-events.json").write_text(json.dumps(events, indent=2))
            (tmp_path / "captured-model-calls.json").write_text(
                json.dumps(model.calls, indent=2)
            )
            assert len(results) == 1 and len({x["session_id"] for x in results}) == 1
            assert env.messages == []
            assert len(env.questions) == 1
            assert env.terminal_actions == ["DONE"]
            assert not model.errors
            assert len(model.calls) == 4
            assert agent._native_options.output_format is None
            assert "final plain-text reply" in json.dumps(model.calls[0]["system"])
            assert "Approve the selected application." in json.dumps(
                model.calls[2]["messages"]
            )
            assert len(env.accepted) == 1
            receipt = env.accepted[0][1]
            assert receipt["status"] == "native_accepted"
            assert any(
                event.get("type") == "user"
                and event.get("uuid") == receipt["native_message_id"]
                for event in events
            )
            observed = []
            for call in model.calls:
                for msg in call.get("messages", []):
                    if not isinstance(msg.get("content"), list):
                        continue
                    for item in msg["content"]:
                        if (
                            item.get("type") == "tool_result"
                            and item.get("tool_use_id") == "native-check"
                        ):
                            observed.append(
                                "NATIVE_CHILD_SURVIVED" in str(item.get("content"))
                                and not item.get("is_error")
                            )
            assert observed and all(observed)
            report = {
                "native_session_id": results[0]["session_id"],
                "turns": len(results),
                "background_survived": True,
                "questions": len(env.questions),
                "explicit_prose_questions": len(env.messages),
                "agent_terminal_actions": env.terminal_actions,
                "native_final_text": True,
                "same_cli_pid": agent._native_transport.native_pid,
                "transport_closed": not agent._native_transport.is_ready(),
                "completion": agent._native_result["subtype"] == "success",
            }
            (tmp_path / "native-session-evidence.json").write_text(
                json.dumps(report, indent=2)
            )
            print(json.dumps(report))
        finally:
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text()), 15)
                except ProcessLookupError:
                    pass
            model.close()


class UnansweredEnvironment(Environment):
    _kwargs = {"user_mode": "simulator"}

    async def ask_user_question(self, question):
        self.questions.append((question, current_user_request_id()))
        return None


@pytest.mark.asyncio
async def test_unanswered_question_uses_claude_native_away_text(tmp_path):
    """v3.6 I-21: an unanswered AskUserQuestion is settled by Claude Code itself."""
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip(
            "requires explicit HARBOR_CUA_TEST_CLAUDE pointing to pinned native CLI"
        )
    with tempfile.TemporaryDirectory(prefix="lw-sdk-afk-") as directory:
        root = Path(directory)
        model = FixtureModel(
            [
                (
                    "tool_use",
                    {
                        "type": "tool_use",
                        "id": "native-question",
                        "name": "AskUserQuestion",
                        "input": {
                            "questions": [
                                {
                                    "question": "Confirm the selected application?",
                                    "header": "Confirm",
                                    "multiSelect": False,
                                    "options": [
                                        {"label": "Approve", "description": "Proceed"},
                                        {"label": "Refuse", "description": "Stop"},
                                    ],
                                }
                            ]
                        },
                    },
                ),
                ("end_turn", {"type": "text", "text": "I will continue without it."}),
            ]
        )
        env = UnansweredEnvironment()
        agent = CuaClaudeSDK(
            harness_profile_import_path="harbor.agents.lifeworld.cua_profile:PROFILE",
            logs_dir=root / "logs",
            model_name="fixture-model",
            working_directory=str(root),
            config_directory=str(root / "config"),
            extra_env={
                "ANTHROPIC_BASE_URL": model.url,
                "ANTHROPIC_API_KEY": "explicit-local-fixture",
                "ANTHROPIC_AUTH_TOKEN": "explicit-local-fixture",
            },
        )
        agent.native_transport_root = str(root / "transport")
        agent.NATIVE_TURN_PROTOCOL = NativeFinalTextProtocol
        agent._claude_path_shell_prefix = lambda: f"export PATH={Path(cli).parent}:$PATH; "
        with patch.object(CuaClaudeCode, "setup", new=AsyncMock()):
            await agent.setup(env)
        await agent.run("Ask me first.", env, AgentContext())
        results = [
            item
            for call in model.calls
            for msg in call.get("messages", [])
            if isinstance(msg.get("content"), list)
            for item in msg["content"]
            if item.get("type") == "tool_result"
            and item.get("tool_use_id") == "native-question"
        ]
        text = json.dumps(results)
        assert len(env.questions) == 1
        # The pinned 2.1.170 has no away-from-keyboard branch; its own result
        # for an AskUserQuestion with no answers is this sentence.
        assert "The user did not answer the questions." in text
        assert "Do not invent" not in text and "has not replied" not in text
