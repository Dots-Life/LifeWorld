"""Persistent native OpenHands SDK execution with the shared CUA conversation."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import shlex
from uuid import UUID, uuid4, uuid5

from harbor.agents.installed.base import AgentAPIError
from harbor.agents.installed.openhands_sdk import OpenHandsSDK
from harbor.models.trial.outcome import (
    ClassifiedTrialError,
    EvaluatorFaultError,
    TrialFailure,
    TrialStatus,
)
from harbor_cua.native_conversation import NativeTurnResult, run_native_conversation
from harbor_cua.native_rpc import NativeJsonRpc, NativeProtocolError
from harbor_cua.native_setup import (
    install_native_source,
    native_source_check,
    native_launch_argv,
)
from harbor_cua.stdio_transport import RemoteStdioTransport
from harbor_cua.user_interaction import (
    answer_native_questions,
    record_visible_assistant_message,
    visible_assistant_messages,
)
from harbor_cua.native_input_provenance import record_initial_input
from harbor_cua.guest_paths import (
    BOOTSTRAP_ROOT,
    OPENHANDS_INSTALL_ROOT,
    PYTHON_ROOT,
    client_path,
    session_root,
)


class OpenHandsConversationSession:
    HARNESS = "openhands-sdk"

    def __init__(
        self, transport, *, parameters, environment=None, resume_session_id=None
    ):
        self.parameters = parameters
        self.environment = environment
        self.resume_session_id = (
            str(UUID(resume_session_id)) if resume_session_id is not None else None
        )
        self.session_id = self.resume_session_id or str(uuid4())
        self.inbox = None
        self.input_echoes = {}
        self.accepted_inputs = {}
        self.event_inputs = {}
        self.terminal_result = None
        self.rpc = NativeJsonRpc(
            transport, server_request=self._unsupported, notification=self._notification
        )

    async def _unsupported(self, method, _params):
        if method == "question":
            if _params.get("session_id") != self.session_id:
                raise NativeProtocolError(
                    "OpenHands question belongs to another session"
                )
            return await answer_native_questions(
                self.environment,
                session_id=self.session_id,
                tool_use_id=_params["item_id"],
                input_value={"questions": _params["questions"]},
                visible_messages=visible_assistant_messages(self),
            )
        raise NativeProtocolError("unsupported OpenHands SDK request: " + method)

    async def start(self):
        await self.rpc.connect()
        response = await self.rpc.request(
            "initialize",
            {
                **self.parameters,
                "session_id": self.session_id,
                "resume": self.resume_session_id is not None,
                "persistent_workspace": bool(
                    getattr(self.environment, "persistent_workspace", False)
                ),
                "native_question": getattr(self, "native_question_enabled", False)
                and callable(getattr(self.environment, "answer_user_question", None)),
                "system_instructions": getattr(self, "system_instructions", None),
            },
        )
        if response.get("session_id") != self.session_id:
            raise NativeProtocolError(
                "OpenHands changed the native conversation identity"
            )

    def message_id(self, source_id):
        return str(uuid5(UUID(self.session_id), source_id))

    async def _notification(self, message, retain_echo):
        if message["method"] != "event":
            return
        event = message["params"]["event"]
        if event.get("kind") == "MessageEvent" and event.get("source") == "agent":
            content = event["llm_message"]["content"]
            record_visible_assistant_message(
                self,
                event["id"],
                "\n".join(part["text"] for part in content if part["type"] == "text"),
            )
        if event.get("kind") != "MessageEvent" or event.get("source") != "user":
            return
        text = "\n".join(
            part["text"]
            for part in event["llm_message"]["content"]
            if part["type"] == "text"
        )
        sender = event.get("sender")
        if sender not in self.input_echoes and (
            self.inbox is None or sender not in self.inbox.pending
        ):
            raise NativeProtocolError("OpenHands echoed an unsubmitted native input")
        if event["id"] in self.accepted_inputs:
            raise NativeProtocolError("OpenHands echoed a native input twice")
        if sender in self.input_echoes:
            if text != self.input_echoes.pop(sender):
                raise NativeProtocolError("OpenHands changed the submitted user text")
        self.accepted_inputs[event["id"]] = sender
        if self.inbox is not None and sender in self.inbox.pending:
            release = await retain_echo()
            self.inbox.observe_echo(
                sender, text, accepted_message_id=event["id"], handoff=release
            )

    async def submit(self, text, identity):
        response = await self.rpc.request("user", {"text": text, "sender": identity})
        if not isinstance(response.get("input_id"), str):
            raise NativeProtocolError("OpenHands omitted the native input event")
        await self.rpc.finish_current()

    @property
    def has_pending_native_inputs(self):
        return bool(
            self.input_echoes
            or self.accepted_inputs
            or self.inbox is not None
            and self.inbox.pending
        )

    async def release_turn(self):
        """Release the frames of the turn this task last consumed (I-22)."""
        await self.rpc.finish_current()

    def adopt_turn(self, task):
        self.rpc.transfer_owner(task, asyncio.current_task())

    async def execute_turn(self, text, *, on_activity=None):
        if self.terminal_result is not None:
            return self.terminal_result
        waiting_for_native_event = text is None
        iteration_limit = None
        if text is not None:
            identity = str(uuid4())
            self.input_echoes[identity] = text
            record_initial_input(self, identity, text)
            response = await self.rpc.request(
                "user", {"text": text, "sender": identity}, initial_input=True
            )
            if not isinstance(response.get("input_id"), str):
                raise NativeProtocolError("OpenHands omitted the native input event")
        if self.inbox is not None:
            self.inbox.active.set()
        activity_seen = False
        while True:
            message = await self.rpc.event()
            if (
                waiting_for_native_event
                and not activity_seen
                and message["method"]
                in {"event", "conversation/completed", "conversation/failed"}
            ):
                activity_seen = True
                if callable(on_activity):
                    on_activity()
            if message["method"] == "event":
                event = message["params"]["event"]
                parent = event.get("parent_id")
                owner = self.event_inputs.get(parent)
                if parent in self.accepted_inputs:
                    owner = parent
                if event.get("id") in self.accepted_inputs:
                    owner = event["id"]
                if owner is not None and isinstance(event.get("id"), str):
                    self.event_inputs[event["id"]] = owner
                final = self._terminal_message(event, owner)
                if final is not None:
                    self.terminal_result = NativeTurnResult(
                        self.session_id, event["id"], final
                    )
                    return self.terminal_result
                if (
                    event.get("kind") == "ConversationErrorEvent"
                    and event.get("code") == "MaxIterationsReached"
                    and event.get("classification", {}).get("kind") == "agent_action"
                ):
                    iteration_limit = event["detail"]
            if message["method"] == "conversation/failed":
                params = message["params"]
                cause = params.get("cause")
                if (
                    not isinstance(cause, dict)
                    or cause.get("kind") not in {"model_api", "sdk_runtime"}
                    or not isinstance(cause.get("type"), str)
                    or not isinstance(cause.get("message"), str)
                    or not isinstance(params.get("message"), str)
                ):
                    raise NativeProtocolError(
                        "OpenHands failure omitted its structured cause"
                    )
                detail = f"OpenHands SDK failed ({cause['type']}): {params['message']}"
                if cause["kind"] == "model_api":
                    raise AgentAPIError(detail)
                raise EvaluatorFaultError(
                    detail,
                    code="openhands_sdk_runtime_failed",
                    phase="agent_execution",
                )
            if message["method"] != "conversation/completed":
                continue
            params = message["params"]
            input_ids = params.get("input_ids")
            if (
                not isinstance(input_ids, list)
                or not input_ids
                or any(not isinstance(item, str) for item in input_ids)
                or len(set(input_ids)) != len(input_ids)
                or params.get("input_id") != input_ids[0]
                or any(item not in self.accepted_inputs for item in input_ids)
            ):
                raise NativeProtocolError(
                    "OpenHands completed unaccepted native inputs"
                )
            if params["status"] != "finished":
                if params["status"] == "stuck":
                    # The pinned SDK's own loop detector stopped repeated
                    # actions/observations. This is an agent outcome, not a
                    # broken evaluator or an infrastructure retry candidate.
                    raise ClassifiedTrialError(
                        TrialFailure(
                            status=TrialStatus.AGENT_FAILED,
                            code="agent_stuck",
                            owner="agent",
                            phase="agent_execution",
                            message="OpenHands native stuck detector stopped a repeating agent loop",
                        )
                    )
                if params["status"] == "error" and iteration_limit is not None:
                    raise ClassifiedTrialError(
                        TrialFailure(
                            status=TrialStatus.AGENT_FAILED,
                            code="agent_iteration_limit",
                            owner="agent",
                            phase="agent_execution",
                            message=iteration_limit,
                        )
                    )
                raise EvaluatorFaultError(
                    "OpenHands ended with native state " + params["status"],
                    code="openhands_unexpected_native_state",
                    phase="agent_execution",
                )
            for item in input_ids:
                self.accepted_inputs.pop(item)
            if self.inbox is not None and not self.has_pending_native_inputs:
                # A later input may already be starting the next native run.
                # Its pending echo cannot invalidate this sealed completion.
                await self.inbox.finish_turn(
                    has_final_text=isinstance(params["message"], str)
                    and bool(params["message"].strip())
                )
            return NativeTurnResult(
                self.session_id,
                params["input_id"],
                params["message"],
            )

    def _terminal_message(self, event, owner):
        """Only a complete, owned main-agent reply can end the whole task.

        The SDK persists MessageEvent before notifying this adapter. Waiting
        for conversation/completed can merge a later user turn over that reply.
        Token deltas, tool events, reasoning and delegated senders are excluded.
        """
        terminal = getattr(
            getattr(self, "turn_protocol", None), "terminal_action", None
        )
        message = event.get("llm_message")
        if (
            owner is None
            or not callable(terminal)
            or event.get("kind") != "MessageEvent"
            or event.get("source") != "agent"
            or event.get("sender") is not None
            or not isinstance(event.get("llm_response_id"), str)
            or not event["llm_response_id"]
            or not isinstance(message, dict)
            or message.get("role") != "assistant"
            or message.get("tool_calls")
            or message.get("tool_call_id")
        ):
            return None
        content = message.get("content")
        if not isinstance(content, list) or any(
            not isinstance(part, dict) for part in content
        ):
            return None
        parts = [part.get("text") for part in content if part.get("type") == "text"]
        if not parts or any(not isinstance(part, str) for part in parts):
            return None
        text = "\n".join(parts)
        return text if terminal(text) is not None else None

    async def close(self, *, force=False):
        if force:
            await self.rpc.close(force=True)
        else:
            await self.rpc.close()


class CuaOpenHands(OpenHandsSDK):
    NATIVE_TURN_PROTOCOL = None
    RUNTIME_CLIENT_FILES = (
        "openhands_sdk_client.py",
        "openhands_question_tool.py",
        "openhands_terminal_patch.py",
        "openhands-terminal-patch.json",
        "openhands_model_patch.py",
        "openhands-model-patch.json",
    )

    def __init__(
        self,
        logs_dir: Path,
        *,
        working_directory=None,
        config_directory=None,
        reasoning_effort=None,
        model_capabilities=None,
        resume_session_id=None,
        **kwargs,
    ):
        super().__init__(logs_dir=logs_dir, reasoning_effort=reasoning_effort, **kwargs)
        self._working_directory, self._config_directory = (
            working_directory,
            config_directory,
        )
        self.native_transport_root = session_root(
            hashlib.sha256(str(self.logs_dir).encode()).hexdigest()[:32]
        )
        self._native_transport = None
        self._resume_session_id = (
            str(UUID(resume_session_id)) if resume_session_id is not None else None
        )
        self._model_capabilities = model_capabilities or {}

    async def setup(self, environment):
        await super().setup(environment)
        if not self._working_directory or not self._config_directory:
            raise ValueError("native OpenHands requires working and config directories")
        native = callable(getattr(environment, "open_native_process", None))
        commands = []
        checks = []
        if native:
            # All six managed assets are already pinned in the immutable image.
            # Verify them in the primary process, before importing the SDK.
            for name in self.RUNTIME_CLIENT_FILES:
                checks.append(
                    native_source_check(
                        Path(__file__).with_name(name),
                        client_path(name),
                        owner="root",
                    )
                )
            commands.append(
                self._sdk_python
                + " -c "
                + shlex.quote(
                    "import importlib.metadata; assert importlib.metadata.version('openhands-sdk')=="
                    + repr(self._version)
                )
            )
            client = client_path("openhands_sdk_client.py")
        else:
            result = await self.exec_as_agent(environment, self.get_version_command())
            if self.parse_version(result.stdout) != self._version:
                raise RuntimeError("OpenHands SDK version does not match the profile")
            client = await self._install_runtime_client(environment)
        env: dict[str, str] = {}
        for key in ["DESKTOP_MODEL_API_KEY", "DESKTOP_MODEL_BASE_URL"]:
            value = self._get_env(key)
            if not value:
                raise ValueError("OpenHands requires its model service")
            env[key] = value
        env.update(LITELLM_LOCAL_MODEL_COST_MAP="True", LITELLM_TELEMETRY="False")
        self._native_transport = RemoteStdioTransport(
            environment,
            argv=native_launch_argv([self._sdk_python, client], commands, checks=checks)
            if native
            else [self._sdk_python, client],
            env=env,
            cwd=self._working_directory,
            root=self.native_transport_root,
        )
        await self._native_transport.prepare()

    async def _install_runtime_client(self, environment):
        """Stage the current client in a UID-1000-writable run-scoped directory."""

        upload = getattr(environment, "upload_file", None)
        if not callable(upload):
            raise TypeError("OpenHands requires a native file upload port")
        root = (
            "/tmp/lifeworld-openhands-"
            + hashlib.sha256(str(self.logs_dir).encode()).hexdigest()[:32]
        )
        for name in self.RUNTIME_CLIENT_FILES:
            source = Path(__file__).with_name(name)
            if not source.is_file() or source.is_symlink():
                raise RuntimeError(f"OpenHands runtime client asset is missing: {name}")
            await upload(source, root + "/" + name)
        return root + "/openhands_sdk_client.py"

    async def install(self, environment):
        requirements = OPENHANDS_INSTALL_ROOT + "/requirements.txt"
        await install_native_source(
            environment,
            Path(__file__).with_name("openhands-requirements.txt"),
            requirements,
            owner="root",
        )
        await self.exec_as_root(
            environment,
            f"set -e; python3 -m pip install --disable-pip-version-check --target {BOOTSTRAP_ROOT} uv==0.9.16; "
            f"export UV_PYTHON_INSTALL_DIR={PYTHON_ROOT}; {BOOTSTRAP_ROOT}/bin/uv python install 3.13.7; "
            f"{BOOTSTRAP_ROOT}/bin/uv venv --python 3.13.7 /opt/openhands-sdk-venv; "
            f"{BOOTSTRAP_ROOT}/bin/uv pip install --python /opt/openhands-sdk-venv/bin/python --require-hashes -r "
            + shlex.quote(requirements)
            + "; chown -R root:root /opt/openhands-sdk-venv; chmod -R go-w /opt/openhands-sdk-venv",
            timeout_sec=1500,
        )

        for name in (
            "openhands_terminal_patch.py",
            "openhands-terminal-patch.json",
            "openhands_model_patch.py",
            "openhands-model-patch.json",
        ):
            await install_native_source(
                environment,
                Path(__file__).with_name(name),
                client_path(name),
                owner="root",
            )
        await self.exec_as_root(
            environment,
            self._sdk_python + " " + client_path("openhands_terminal_patch.py"),
        )
        await self.exec_as_root(
            environment,
            self._sdk_python + " " + client_path("openhands_model_patch.py"),
        )

    @property
    def _sdk_python(self):
        return "/opt/openhands-sdk-venv/bin/python"

    def get_version_command(self):
        return (
            self._sdk_python
            + " -c "
            + shlex.quote(
                "import importlib.metadata; print(importlib.metadata.version('openhands-sdk'))"
            )
        )

    async def run(self, instruction, environment, context):
        if self._native_transport is None:
            raise RuntimeError("OpenHands native setup was not completed")
        parameters = {
            "model": (getattr(self, "_visible_model", None) or self.model_name),
            "model_capabilities": self._model_capabilities,
            "cwd": self._working_directory,
            "config_directory": self._config_directory,
            "mcp_servers": [server.model_dump() for server in self.mcp_servers],
            "options": {
                "reasoning_effort": self._reasoning_effort,
                "temperature": self._temperature,
                "load_skills": self._load_skills,
                "skill_paths": self._skill_paths,
                "collect_token_ids": self._collect_token_ids,
                "max_iterations": self._max_iterations,
            },
        }
        self._native_result = await run_native_conversation(
            OpenHandsConversationSession(
                self._native_transport,
                parameters=parameters,
                environment=environment,
                resume_session_id=self._resume_session_id,
            ),
            environment,
            self.render_instruction(instruction),
            logs_dir=self.logs_dir,
            turn_protocol=self.NATIVE_TURN_PROTOCOL,
        )
        context.metadata = {
            **(context.metadata or {}),
            "native_harness": "openhands-sdk",
            "native_session_id": self._native_result.session_id,
        }
