"""Short, on-demand Claude turns with tools owned by a world engine.

Runs in the trusted controller. No desktop, shell, filesystem, inherited MCP
configuration, skills, or question interception is exposed to this participant.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import dataclasses
from functools import lru_cache
import inspect
import subprocess
from importlib.metadata import version
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import claude_agent_sdk
from claude_agent_sdk import (
    ClaudeAgentOptions,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SdkMcpTool,
    create_sdk_mcp_server,
)

from harbor_cua.participant import ClaudeParticipantSession
from harbor_cua.claude_model import ClaudeModelSettings
from harbor_cua.owned_process import owned_cli
from harbor_cua.participant_files import (
    ParticipantFileEvidenceUnavailable,
    file_tool_content,
)
from harbor_cua.participant_observations import observation_content

# The LifeWorld principal's single outlet to the assistant (v3.6 I-18). Its
# final text is a private summary, so a turn that ran out of rounds must still
# be able to speak: the reserved reply round keeps this one tool.
REPLY_TOOL = "notify_assistant"

_MCP_REQUEST_ID: ContextVar[str | None] = ContextVar(
    "lifeworld_mcp_request_id", default=None
)


def _has_request_context_property(server_instance) -> bool:
    """Detect mcp 1.x's ``request_context`` without invoking its property getter.

    On mcp 1.x, ``Server.request_context`` is a ``@property`` backed by a
    ``ContextVar`` that raises ``LookupError`` outside an active request.
    ``hasattr()`` only swallows ``AttributeError`` and therefore crashes during
    server initialization.
    """
    try:
        inspect.getattr_static(server_instance, "request_context")
        return True
    except AttributeError:
        return False


def _bind_mcp_request_id(server_instance) -> None:
    """Capture ctx.request_id for tool handlers on mcp 2.x servers.

    mcp 1.x exposes ``Server.request_context.request_id`` directly, whereas
    mcp 2.x removed ``Server.request_context`` and passes ``ServerRequestContext``
    into the ``tools/call`` handler. Wrapping the registered ``tools/call``
    handler propagates the real JSON-RPC ``request_id`` via ContextVar on 2.x
    while remaining a no-op on 1.x.
    """
    if _has_request_context_property(server_instance):
        return
    get_handler = getattr(server_instance, "get_request_handler", None)
    add_handler = getattr(server_instance, "add_request_handler", None)
    if not callable(get_handler) or not callable(add_handler):
        return
    entry = get_handler("tools/call")
    if entry is None:
        return
    original = entry.handler

    async def wrapped(ctx, params):
        req_id = getattr(ctx, "request_id", None)
        token = _MCP_REQUEST_ID.set(None if req_id is None else str(req_id))
        try:
            return await original(ctx, params)
        finally:
            _MCP_REQUEST_ID.reset(token)

    add_handler("tools/call", entry.params_type, wrapped)


def _current_mcp_request_id(server_instance) -> str:
    if _has_request_context_property(server_instance):
        return str(server_instance.request_context.request_id)
    req_id = _MCP_REQUEST_ID.get()
    if req_id is not None:
        return req_id
    raise RuntimeError("MCP tool handler invoked without an active request_id")


@lru_cache(maxsize=4)
def _cli_version(executable: str) -> str:
    return subprocess.check_output(
        [executable, "--version"], text=True, timeout=15
    ).strip()


class EngineParticipant:
    def __init__(
        self,
        *,
        session_id,
        root,
        system,
        definitions,
        model,
        base_url,
        token,
        execute,
        model_settings,
        cli_path=None,
        max_turns=8,
        max_tool_calls=12,
        actor_id="",
    ):
        self.session_id = session_id
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.execute = execute
        self.actor_id = actor_id
        self.model_settings = ClaudeModelSettings.parse(model_settings)
        self.supports_vision = self.model_settings.supports_vision
        self.file_evidence_failure = None
        self.current_turn = None
        self.native = None
        self.entered = False
        self.resumable = False
        self.tool_calls = 0
        if type(max_turns) is not int or max_turns <= 0:
            raise ValueError("participant turn budget must be a positive integer")
        if type(max_tool_calls) is not int or max_tool_calls < 0:
            raise ValueError("participant tool budget must be a nonnegative integer")
        executable = (
            Path(cli_path)
            if cli_path
            else Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
        )
        if not executable.is_file():
            raise RuntimeError("the configured native participant CLI is missing")
        self.manifest = {
            "harness": "claude-agent-sdk",
            "sdk_version": version("claude-agent-sdk"),
            "cli_version": _cli_version(str(executable)),
            "model": model,
            "protocol": "anthropic",
            "max_turns": max_turns,
            "max_tool_calls": max_tool_calls,
            **self.model_settings.manifest(),
            "process_lifetime": "one_event",
            "reserved_reply_turns": 1,
        }

        def make_tool(row):
            async def call(arguments):
                # Reply-tool messages are speech, not information gathering:
                # they never spend the tool budget, so a user who exhausted it
                # can still answer. Model rounds still bound them.
                exempt = row["name"] == REPLY_TOOL
                if self.tool_calls >= max_tool_calls and not exempt:
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": "本轮工具调用已达到上限。请依据已有事实简短回应；要对对方说的话用发送消息的工具发出，仍缺少的信息直接说明，然后结束本轮，等待下次消息。",
                            }
                        ],
                        "is_error": True,
                    }
                if not exempt:
                    self.tool_calls += 1
                # The MCP request identity is assigned by the native harness.
                # It remains unchanged across Engine RPC delivery retries.
                request_id = _current_mcp_request_id(self.server["instance"])
                result = await execute(
                    self.current_turn, request_id, row["name"], arguments
                )
                try:
                    content = file_tool_content(
                        result,
                        participant_id=self.actor_id,
                        tool_name=row["name"],
                        supports_vision=self.supports_vision,
                    )
                except ParticipantFileEvidenceUnavailable as error:
                    self.file_evidence_failure = str(error)
                    raise
                return {"content": content, "is_error": result.get("ok") is False}

            return SdkMcpTool(
                row["name"], row["description"], row["input_schema"], call
            )

        self.server = create_sdk_mcp_server(
            name="world", tools=[make_tool(row) for row in definitions]
        )
        _bind_mcp_request_id(self.server["instance"])
        allowed = {"mcp__world__" + row["name"] for row in definitions}

        async def permission(name, inputs, context):
            if name not in allowed:
                return PermissionResultDeny(
                    message="This operation is unavailable to this participant."
                )
            return PermissionResultAllow(updated_input=inputs)

        async def deny_tool(name, inputs, context):
            return PermissionResultDeny(
                message="This reply phase has no tools; answer from existing facts."
            )

        reply_tool = "mcp__world__" + REPLY_TOOL
        self.has_reply_tool = reply_tool in allowed

        async def reply_only(name, inputs, context):
            if name != reply_tool:
                return PermissionResultDeny(
                    message="This reply phase only sends your message; answer from existing facts."
                )
            return PermissionResultAllow(updated_input=inputs)

        env = {
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_AUTH_TOKEN": token,
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CODE_OAUTH_TOKEN": "",
            "ANTHROPIC_MODEL": model,
            "CLAUDE_CONFIG_DIR": str(self.root / "config"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
        }
        for alias in ("SONNET", "OPUS", "HAIKU"):
            env[f"ANTHROPIC_DEFAULT_{alias}_MODEL"] = model
        self.options = ClaudeAgentOptions(
            session_id=session_id,
            cwd=self.root,
            cli_path=str(owned_cli(self.root, executable)),
            env=env,
            model=model,
            system_prompt=system
            + (
                f"\n\n本次仅处理当前触发的事项，最多进行 {max_turns} 轮模型响应、"
                f"{max_tool_calls} 次必要工具调用。已有信息足够时直接简短回复；"
                "不要扩展任务、反复查询、轮询或等待后续进展。必要的消息发送或"
                "授权办理成功后立即结束；尚缺信息时说明缺项，等待下次触发。"
                "要对别人说的话用发送消息的工具发出；最后一轮给出当前事项的简短"
                "小结，小结只给自己看。"
            ),
            tools=[],
            mcp_servers={"world": self.server},
            strict_mcp_config=True,
            setting_sources=[],
            permission_mode="default",
            can_use_tool=permission,
            # A native max-turns result can follow a tool response. Reserve
            # one model round to deliver text instead of losing the entire
            # event when its bounded information-gathering phase ends.
            max_turns=max(1, max_turns - 1),
        )
        self.options = self.model_settings.apply(self.options)
        # The reserved round has no tools, except that the principal keeps
        # its reply tool: one round to send, one to end with a private summary.
        self.reply_options = (
            dataclasses.replace(self.options, can_use_tool=reply_only, max_turns=2)
            if self.has_reply_tool
            else dataclasses.replace(
                self.options,
                mcp_servers={},
                can_use_tool=deny_tool,
                max_turns=1,
            )
        )
        self.has_tool_phase = bool(definitions) and max_tool_calls > 0 and max_turns > 1

    async def __aenter__(self):
        if self.entered:
            raise RuntimeError("participant context is already open")
        self.entered = True
        return self

    async def __aexit__(self, *args):
        self.entered = False

    async def turn(self, turn_id, text, *, record):
        if not self.entered:
            raise RuntimeError("participant context is not open")
        if self.current_turn is not None:
            raise RuntimeError("a participant can process only one event at a time")
        self.current_turn = turn_id
        self.tool_calls = 0
        try:
            phases = []
            if self.has_tool_phase:
                message = await self._phase(self.options, text, turn_id, record=record)
                phases.append(message)
                if message.is_error and message.subtype != "error_max_turns":
                    self._raise_result(message)
                if not message.is_error:
                    return self._result(turn_id, phases)
                # The SDK has committed every prior tool receipt. Resume the
                # exact dialogue with no MCP server or built-in tools. This is
                # the reserved final round, never a replay of the original event.
                text = (
                    (
                        "现在结束本次事项。本轮只能用给助理发消息的工具；请仅依据本次对话中"
                        "已经收到的事实和工具结果，需要对助理说的话用它发送（不需要就不发），"
                        "然后用一句话给自己写个小结。尚缺的信息明确告诉助理，等待下次消息；"
                        "不要声称未完成的操作已经完成。"
                    )
                    if self.has_reply_tool
                    else (
                        "现在结束本次事项。本轮没有工具；请仅依据本次对话中已经收到的事实和工具结果，"
                        "直接给出简短的最终文本答复。尚缺的信息明确说明，等待下次消息；"
                        "不要声称未完成的操作已经完成。"
                    )
                )
                reply_id = str(uuid5(NAMESPACE_URL, turn_id + ":reply"))
                await record(
                    "ParticipantReplyPhase",
                    {
                        "turn_id": turn_id,
                        "message_id": reply_id,
                        "max_turns": self.reply_options.max_turns,
                    },
                )
            else:
                reply_id = turn_id
            message = await self._phase(
                self.reply_options, text, reply_id, record=record
            )
            phases.append(message)
            # A reply round that sent its message but used its last round on
            # the tool lacks only the private summary; the message is committed.
            if message.is_error and not (
                self.has_reply_tool and message.subtype == "error_max_turns"
            ):
                self._raise_result(message)
            return self._result(turn_id, phases)
        finally:
            self.native = None
            self.current_turn = None

    async def _phase(self, options, text, identity, *, record):
        if self.resumable:
            options = dataclasses.replace(
                options, session_id=None, resume=self.session_id
            )
        # Document decoding/rendering is bounded but may take several seconds.
        # Keep other participants, RPC acknowledgements and cancellation live;
        # cancellation before this returns cannot start a native model request.
        content = await asyncio.to_thread(
            observation_content, text, supports_vision=self.supports_vision
        )
        # Each phase joins its native process before another can start. The
        # outer participant deadline owns both phases and their cancellation.
        async with ClaudeParticipantSession(options) as native:
            self.native = native
            await native.submit(
                content,
                identity,
            )
            async for message in native.messages():
                if self.file_evidence_failure is not None:
                    raise RuntimeError(
                        "participant_file_evidence_unavailable: "
                        + self.file_evidence_failure
                    )
                await record(type(message).__name__, dataclasses.asdict(message))
                if isinstance(message, ResultMessage):
                    if message.session_id != self.session_id:
                        raise RuntimeError(
                            "native participant changed session identity"
                        )
                    self.resumable = True
                    return message
            raise RuntimeError("native participant ended without a turn result")

    @staticmethod
    def _raise_result(message):
        raise RuntimeError(
            f"native participant turn failed: {message.subtype}: {message.result}"
        )

    def _result(self, turn_id, phases):
        def combined(values):
            result = {}
            for value in values:
                for key, item in (value or {}).items():
                    if type(item) in (int, float):
                        result[key] = result.get(key, 0) + item
                    elif isinstance(item, dict):
                        result[key] = combined([result.get(key, {}), item])
                    else:
                        result[key] = item
            return result

        return {
            "text": phases[-1].result or "",
            "session_id": self.session_id,
            "turn_id": turn_id,
            # On a budget boundary the native SDK counts the next, refused
            # round too. Report only rounds that could issue a model request.
            "num_turns": sum(
                message.num_turns - int(message.subtype == "error_max_turns")
                for message in phases
            ),
            "usage": combined([message.usage for message in phases]),
            "harness": self.manifest,
        }
