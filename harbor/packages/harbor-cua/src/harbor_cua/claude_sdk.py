"""Persistent native Claude SDK execution with the shared CUA conversation loop.

The SDK handles the CLI control protocol. A turn result never closes its stdin;
only completion/cancellation of the CUA episode closes the native session.
"""

from __future__ import annotations

import dataclasses
import asyncio
import hashlib
import json
import shlex
from typing import Any
from uuid import UUID, uuid4

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    UserMessage,
)
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from harbor.agents.installed.base import AgentAPIError
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor_cua.claude_code import CuaClaudeCode
from harbor_cua.stdio_transport import RemoteStdioTransport
from harbor_cua.native_setup import native_launch_argv, native_write_command
from harbor_cua.user_interaction import (
    answer_native_questions,
    visible_assistant_messages,
)
from harbor_cua.native_user_input import NativeUserInput
from harbor_cua.participant import ClaudeParticipantSession
from harbor_cua.guest_paths import session_root


class CuaClaudeSDK(CuaClaudeCode):
    """CUA profile executed by one native SDK client and one native CLI."""

    NATIVE_TURN_PROTOCOL = None

    def __init__(self, *args: Any, resume_session_id=None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        if self.harness_profile.supports_multiphase:
            raise ValueError("persistent native sessions require one CUA episode")
        if self._resolved_flags.get("fallback_model") is not None:
            raise ValueError("a pinned CUA session cannot substitute another model")
        self._resume_session_id = (
            str(UUID(resume_session_id)) if resume_session_id is not None else None
        )
        self._native_session_id = self._resume_session_id or str(uuid4())
        identity = hashlib.sha256(str(self.logs_dir).encode()).hexdigest()[:32]
        self.native_transport_root = session_root(identity)
        self._native_client: ClaudeSDKClient | None = None
        self._native_result: dict[str, Any] | None = None
        self._native_result_world_time_ns: int | None = None
        self._native_transport: RemoteStdioTransport | None = None
        self._native_turn = 0
        self._native_inbox = None
        self._native_results = []
        self._native_identity_confirmed = False

    def _write_harness_manifest(self):
        super()._write_harness_manifest()
        path = self.logs_dir / "harness.json"
        value = json.loads(path.read_text())
        value.update(
            {
                "execution": "native-sdk-stdio",
                "claude_agent_sdk_version": "0.2.157",
                "native_session_id": self._native_session_id,
            }
        )
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")

    async def setup(self, environment: BaseEnvironment) -> None:
        await super().setup(environment)
        if not self._working_directory or not self._config_directory:
            raise ValueError(
                "a persistent native session requires explicit working and config directories"
            )
        native = callable(getattr(environment, "open_native_process", None))
        commands = []
        if native:
            cli_path = "/usr/local/bin/claude"
            commands.append("test -x " + shlex.quote(cli_path))
        else:
            path = await self.exec_as_agent(
                environment, self._claude_path_shell_prefix() + "command -v claude"
            )
            cli_path = (path.stdout or "").strip()
            if not cli_path.startswith("/") or "\n" in cli_path:
                raise RuntimeError("the pinned Claude executable was not found")

        async def permission(name, input_value, context):
            if name == "AskUserQuestion":
                if not context.tool_use_id:
                    raise RuntimeError("native question has no tool-use identity")
                value = await answer_native_questions(
                    environment,
                    session_id=self._native_session_id,
                    tool_use_id=context.tool_use_id,
                    input_value=input_value,
                    visible_messages=visible_assistant_messages(self),
                )
                # v3.6 I-21: Claude Code settles the result itself from the
                # answers that arrived within the window: answered questions
                # are reported, and with none it says the user did not answer.
                value.pop("unanswered", None)
                value.pop("window_sec", None)
                return PermissionResultAllow(updated_input=value)
            if name in self._effective_tool_policy().disallowed_tools:
                return PermissionResultDeny(
                    message="This tool is unavailable in the current computer session."
                )
            return PermissionResultAllow(updated_input=input_value)

        env = self._native_environment()
        if native:
            commands.append("mkdir -p " + shlex.quote(self._config_directory))
            if self._claude_md_path is not None:
                commands.append(
                    native_write_command(
                        self._config_directory + "/CLAUDE.md",
                        self._claude_md_path.read_bytes(),
                    )
                )
            if self._local_skills_dir is not None:
                for source in sorted(self._local_skills_dir.rglob("*")):
                    if source.is_symlink():
                        raise ValueError("native skills cannot stage symbolic links")
                    if source.is_file():
                        target = (
                            self._config_directory
                            + "/skills/"
                            + source.relative_to(self._local_skills_dir).as_posix()
                        )
                        commands.append(
                            native_write_command(target, source.read_bytes())
                        )
        else:
            await self.exec_as_agent(
                environment,
                "mkdir -p " + shlex.quote(self._config_directory),
                env=env,
            )
            if self._claude_md_path is not None:
                await environment.upload_file(
                    self._claude_md_path, self._config_directory + "/CLAUDE.md"
                )
            if self._local_skills_dir is not None:
                await environment.upload_dir(
                    self._local_skills_dir, self._config_directory + "/skills"
                )
        policy = self._effective_tool_policy()
        servers = {}
        for server in self.mcp_servers:
            if server.transport == "stdio":
                servers[server.name] = {
                    "type": "stdio",
                    "command": server.command,
                    "args": server.args,
                }
            else:
                servers[server.name] = {
                    "type": "http"
                    if server.transport == "streamable-http"
                    else server.transport,
                    "url": server.url,
                }
        flags = {**self.lazy_flag_defaults(), **self._resolved_flags}
        options = ClaudeAgentOptions(
            cli_path=cli_path,
            cwd=self._working_directory,
            env=env,
            model=env.get("ANTHROPIC_MODEL"),
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                **(
                    {"append": policy.append_system_prompt}
                    if policy.append_system_prompt
                    else {}
                ),
            },
            tools=list(policy.tools)
            if policy.tools is not None
            else {"type": "preset", "preset": "claude_code"},
            allowed_tools=list(policy.allowed_tools or ()),
            disallowed_tools=list(policy.disallowed_tools),
            settings=await self._native_settings(environment, policy.settings),
            mcp_servers=servers,
            strict_mcp_config=True,
            permission_mode="default",
            can_use_tool=permission,
            max_turns=flags.get("max_turns"),
            max_budget_usd=float(flags["max_budget_usd"])
            if flags.get("max_budget_usd") is not None
            else None,
            effort=flags.get("reasoning_effort"),
            session_id=self._native_session_id
            if self._resume_session_id is None
            else None,
            resume=self._resume_session_id,
            extra_args={"replay-user-messages": None},
        )
        model_settings = getattr(self, "_native_model_settings", None)
        if model_settings is not None:
            options = model_settings.apply(options)
            env = options.env
        # The SDK's pinned builder is the single source of native CLI options.
        # Custom transport remains on the SDK's public Transport interface.
        builder = SubprocessCLITransport(
            prompt="",
            options=dataclasses.replace(
                options, can_use_tool=None, permission_prompt_tool_name="stdio"
            ),
        )
        builder._cli_path = cli_path
        self._native_transport = RemoteStdioTransport(
            environment,
            argv=native_launch_argv(builder._build_command(), commands)
            if native
            else builder._build_command(),
            env=env,
            cwd=self._working_directory,
            root=self.native_transport_root,
        )
        await self._native_transport.prepare()
        self._native_options = options

    async def _native_settings(self, environment, settings):
        return settings

    def _native_environment(self) -> dict[str, str]:
        keys = (
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
            "API_TIMEOUT_MS",
        )
        env = {key: value for key in keys if (value := self._get_env(key)) is not None}
        env.update(self._resolved_env_vars)
        env.update(
            {
                "CLAUDE_CONFIG_DIR": self._config_directory,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
            }
        )
        model = (
            getattr(self, "_visible_model", None)
            or self.model_name
            or self._get_env("ANTHROPIC_MODEL")
        )
        if not model:
            raise ValueError("native Claude model is required")
        env["ANTHROPIC_MODEL"] = model
        if env.get("ANTHROPIC_BASE_URL"):
            for alias in (
                "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                "CLAUDE_CODE_SUBAGENT_MODEL",
            ):
                env[alias] = model
        return env

    async def run(self, instruction, environment, context):
        if self._native_transport is None:
            raise RuntimeError("persistent native Claude setup was not completed")
        self._native_result = None
        self._native_results = []
        async with ClaudeParticipantSession(
            self._native_options, transport=self._native_transport
        ) as session:
            self._participant_session = session
            self._native_client = session.client
            try:
                if self.NATIVE_TURN_PROTOCOL is not None:
                    await super().run(instruction, environment, context)
                    return
                source = callable(getattr(environment, "pending_user_messages", None))
                receipt = callable(
                    getattr(environment, "acknowledge_native_user_message", None)
                )
                if source != receipt:
                    raise TypeError(
                        "a native user source requires its acceptance receipt port"
                    )
                async with asyncio.TaskGroup() as group:
                    if source:
                        self._native_inbox = NativeUserInput(
                            environment=environment,
                            session_id=self._native_session_id,
                            submit=self._submit_native,
                            path=self.logs_dir / "native-user-delivery.jsonl",
                        )
                        group.create_task(self._native_inbox.run())
                    try:
                        await super().run(instruction, environment, context)
                    finally:
                        if self._native_inbox is not None:
                            self._native_inbox.close()
            finally:
                if self.NATIVE_TURN_PROTOCOL is not None and not getattr(
                    environment, "persistent_workspace", False
                ):
                    self._native_transport.force_close_on_exit = True
                self._native_client = None

    async def _run_agent_conversation(
        self, instruction, environment, context, *, phase_number
    ):
        if self.NATIVE_TURN_PROTOCOL is None:
            return await super()._run_agent_conversation(
                instruction, environment, context, phase_number=phase_number
            )
        from harbor_cua.claude_session import ClaudeNativeSession
        from harbor_cua.native_conversation import run_native_conversation

        session = ClaudeNativeSession(self, environment)
        result = await run_native_conversation(
            session,
            environment,
            instruction,
            logs_dir=self.logs_dir,
            turn_protocol=self.NATIVE_TURN_PROTOCOL,
        )
        if self._native_result is None:
            raise RuntimeError("native Claude ended without a turn result")
        self._native_result["result"] = result.message

    async def _submit_native(self, text, identity):
        await self._participant_session.submit(text, identity)

    async def _confirm_native_identity(self, environment, identity):
        if identity != self._native_session_id:
            raise RuntimeError("native Claude changed session identity")
        if self._native_identity_confirmed:
            return
        notify = getattr(environment, "native_session_started", None)
        if callable(notify):
            await notify(
                "claude-code", identity, resumed=self._resume_session_id is not None
            )
        self._native_identity_confirmed = True

    async def _run_claude_code(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        if self._native_client is None:
            raise RuntimeError("native Claude session is not connected")
        if self._native_transport is None:
            raise RuntimeError("native Claude transport is not connected")
        self._native_turn += 1
        previous_result = self._native_result
        self._native_result = None
        identity = str(uuid4())
        echoed = False
        await self._submit_native(self.render_instruction(instruction), identity)
        await self._native_transport.initial_input_sent()
        if previous_result is not None:
            await self._native_transport.release_result(previous_result.get("uuid"))
        if self._native_inbox is not None:
            self._native_inbox.active.set()
        async for event in self._native_client.receive_messages():
            if isinstance(event, SystemMessage) and event.subtype == "init":
                await self._confirm_native_identity(
                    environment, event.data.get("session_id")
                )
            if isinstance(event, UserMessage):
                if event.uuid == identity:
                    echoed = True
                    await self._native_transport.finish_message(
                        self._native_transport.take_user_echo(event.uuid)
                    )
                elif (
                    self._native_inbox is not None
                    and event.uuid in self._native_inbox.pending
                ):
                    handle = self._native_transport.take_user_echo(event.uuid)

                    async def handoff(handle=handle, transport=self._native_transport):
                        await transport.finish_message(handle)

                    self._native_inbox.observe_echo(
                        event.uuid, event.content, handoff=handoff
                    )
            if isinstance(event, ResultMessage):
                await self._confirm_native_identity(environment, event.session_id)
                if not echoed or (event.origin or {}).get("kind", "human") != "human":
                    await self._native_transport.release_result(event.uuid)
                    continue
                self._native_result = {"type": "result", **dataclasses.asdict(event)}
                self._native_result_world_time_ns = (
                    self._native_transport.result_world_time_ns(event.uuid)
                )
                if self._native_inbox is None or await self._native_inbox.finish_turn(
                    has_final_text=isinstance(event.result, str)
                    and bool(event.result.strip())
                ):
                    break
                if event.is_error:
                    raise RuntimeError("native turn failed with unaccepted user input")
                await self._native_transport.release_result(event.uuid)
        event = self._native_result
        if event is None:
            raise RuntimeError("native Claude ended without a turn result")
        if isinstance(event.get("result"), str):
            self._check_provider_refusal(event["result"])
        if event.get("subtype") in {"error_max_turns", "max_turns"}:
            context.metadata = {
                **(context.metadata or {}),
                "cua_terminal_reason": "max_turns",
            }
        elif event.get("is_error"):
            raise AgentAPIError(
                "Native Claude failed: "
                + str(event.get("result") or event.get("subtype"))
            )

    async def _final_result_event(self, environment):
        if self._native_result is None:
            raise RuntimeError("native Claude has no result for the current turn")
        return dict(self._native_result)

    async def _archive_user_turn_log(self, environment):
        # The protected native stream stays append-only across user turns.
        # Correlated boundaries are already recorded by the shared loop.
        self._user_turn_sequence += 1
