"""The installed OpenCode client with its native server conversation API."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
import secrets
import shlex

from harbor_cua.model_budget import PROVIDER_ID
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from harbor.agents.installed.base import AgentAPIError
from harbor.agents.installed.opencode import OpenCode
from harbor_cua.native_conversation import NativeTurnResult, run_native_conversation
from harbor_cua.native_rpc import NativeJsonRpc, NativeProtocolError
from harbor_cua.native_setup import (
    install_native_source,
    native_source_check,
    native_write_command,
    native_launch_argv,
)
from harbor_cua.stdio_transport import RemoteStdioTransport
from harbor_cua.user_interaction import (
    answer_native_questions,
    NO_RESPONSE_TEXT,
    record_visible_assistant_message,
    visible_assistant_messages,
)
from harbor_cua.native_input_provenance import record_initial_input
from harbor_cua.native_input_provenance import record_native_continuation
from harbor_cua.native_input_provenance import record_native_session_input
from harbor_cua.opencode_recovery import OverflowRecovery
from harbor_cua.guest_paths import client_path, session_root


OPENCODE_PROCESS_INSTRUCTIONS = """OpenCode continuation on this computer:
The current conversation has a local text-only server at http://127.0.0.1:18431.
If you choose to resume this conversation from an ordinary background shell,
use the native CLI: opencode run --attach http://127.0.0.1:18431
--dir /home/user/Documents --session SESSION_ID --auto 'YOUR MESSAGE'.
Replace SESSION_ID with this conversation's actual session ID; choose your own
delay and message. A bare opencode run -s does not attach to this live server.
You can use ordinary sleep before that command. A printed PID only confirms
startup: keep the command's output and exit status in a normal user file, and
verify that the intended session receives the request. Desktop notify-send is
a desktop notification, not input to this conversation. Nothing else will send
you a follow-up, so set it up yourself if you need one. Do not claim a timer or
job completed merely because its process started.
"""


class OpenCodeServerSession:
    HARNESS = "opencode"

    def __init__(
        self, transport, *, environment, argv, cwd, model, user, resume_session_id=None
    ):
        self.environment, self.argv, self.cwd = environment, argv, cwd
        self.model, self.user = model, user
        self.session_id: str = ""
        self.system_instructions: str | None = None
        self.input_logs_dir: Path | None = None
        if resume_session_id is not None and (
            not isinstance(resume_session_id, str)
            or not re.fullmatch(r"ses_[A-Za-z0-9]+", resume_session_id)
        ):
            raise ValueError("invalid native OpenCode session identity")
        self.resume_session_id = resume_session_id
        self.inbox = None
        self.owned_sessions = set()
        self.roles = {}
        self.text = {}
        self.observed_messages = set()
        self.latest_input = None
        self.accepted_inputs = set()
        self.initial_echo = None
        self.initial_accepted = asyncio.Event()
        self.user_parts = {}
        self.native_inputs = {}
        self.input_lineage = {}
        self.compaction_input = None
        self._turn_active = False
        self._delta_activity = None
        self._delta_settled = set()
        self.recovery = OverflowRecovery()
        self.rpc = NativeJsonRpc(
            transport,
            server_request=self._unsupported,
            notification=self._notification,
        )

    async def _unsupported(self, method, _params):
        raise NativeProtocolError("OpenCode transport sent a server request: " + method)

    async def request(self, method, path, body=None, *, initial_input=False):
        return await self.rpc.request(
            "request",
            {"method": method, "path": path, "body": body},
            initial_input=initial_input,
        )

    async def start(self):
        await self.rpc.connect()
        await self.rpc.request(
            "connect", {"argv": self.argv, "cwd": self.cwd, "user": self.user}
        )
        # A subscribed SSE stream is required before sending any native input.
        while True:
            event = await self.rpc.event()
            if event["method"] == "transport/error":
                raise NativeProtocolError(event["params"]["message"])
            if event.get("params", {}).get("type") == "server.connected":
                break
        created = (
            await self.request("GET", "/session/" + self.resume_session_id)
            if self.resume_session_id is not None
            else await self.request("POST", "/session", {"title": "Desktop assistant"})
        )
        self.session_id = created["id"]
        if not isinstance(self.session_id, str) or not self.session_id.startswith(
            "ses_"
        ):
            raise NativeProtocolError("OpenCode returned an invalid native session ID")
        self.owned_sessions.add(self.session_id)
        if (
            self.resume_session_id is not None
            and self.session_id != self.resume_session_id
        ):
            raise NativeProtocolError("OpenCode resumed a different conversation")
        await self.rpc.request("register_session", {"session_id": self.session_id})

    def message_id(self, source_id):
        # Identify the submitted text part; let the native server create its
        # own chronologically sortable message ID using the guest clock.
        return "prt_" + uuid5(NAMESPACE_URL, self.session_id + "\0" + source_id).hex

    async def _notification(self, message, retain_echo):
        if message["method"] != "event":
            return
        event = message["params"]
        props = event.get("properties") or {}
        info = props.get("info") or {}
        if event["type"] == "message.part.delta":
            if props.get("sessionID") != self.session_id:
                return True
            if self._turn_active:
                self._consume_stream_delta(props)
                return True
        if (
            event["type"] == "session.created"
            and info.get("parentID") in self.owned_sessions
        ):
            self.owned_sessions.add(info["id"])
        if event["type"] == "message.updated":
            self.roles[info["id"]] = info["role"]
        if (
            event["type"] == "session.compacted"
            and props.get("sessionID") == self.session_id
        ):
            self.compaction_input = None
        if event["type"] != "message.part.updated":
            return
        part = props["part"]
        if part.get("sessionID") != self.session_id:
            return
        if part.get("type") == "compaction":
            self.compaction_input = self.latest_input
            return
        if part.get("type") != "text":
            return
        self.text.setdefault(part["messageID"], {})[part["id"]] = part["text"]
        if self.roles.get(part["messageID"]) == "assistant":
            record_visible_assistant_message(self, part["id"], part["text"])
        if self.roles.get(part["messageID"]) != "user":
            return
        submitted = (self.initial_echo and part["id"] == self.initial_echo[0]) or (
            self.inbox is not None and part["id"] in self.inbox.pending
        )
        if not submitted and part["id"] not in self.user_parts:
            # 1.18.31 emits both flagged continuations and unflagged replayed
            # input parts before session.compacted. Neither is new authority.
            synthetic = part.get("synthetic") and (part.get("metadata") or {}).get(
                "compaction_continue"
            )
            replay = (
                self.compaction_input is not None
                and part["text"] in self.text.get(self.compaction_input, {}).values()
            )
            if self.compaction_input is not None and (synthetic or replay):
                self.input_lineage[part["messageID"]] = self.compaction_input
                record_native_continuation(self, part, self.compaction_input)
                return
            if part.get("synthetic") or self.latest_input not in self.accepted_inputs:
                raise NativeProtocolError("OpenCode emitted an unsubmitted user input")
            # A guest CLI attached to this server can submit its own continuation.
            # This is a native request, not a host input or an Actor delivery.
            parent_input = self.native_inputs.get(part["messageID"], self.latest_input)
            record_native_session_input(self, part, parent_input, event.get("id"))
            self.user_parts[part["id"]] = part["text"]
            self.native_inputs[part["messageID"]] = parent_input
            self.latest_input = part["messageID"]
            self.accepted_inputs.add(part["messageID"])
            return
        if part["id"] in self.user_parts:
            if self.user_parts[part["id"]] != part["text"]:
                raise NativeProtocolError("OpenCode changed an accepted input part")
            return
        self.user_parts[part["id"]] = part["text"]
        if self.initial_echo and part["id"] == self.initial_echo[0]:
            if part["text"] != self.initial_echo[1]:
                raise NativeProtocolError("OpenCode changed submitted user text")
            self.initial_echo = None
            self.initial_accepted.set()
        self.latest_input = part["messageID"]
        self.accepted_inputs.add(part["messageID"])
        if self.inbox is not None and part["id"] in self.inbox.pending:
            release = await retain_echo()
            self.inbox.observe_echo(
                part["id"],
                part["text"],
                accepted_message_id=part["messageID"],
                handoff=release,
            )

    async def submit(self, text, identity, *, initial_input=False):
        await self.request(
            "POST",
            f"/session/{self.session_id}/prompt_async",
            {
                "model": {"providerID": PROVIDER_ID, "modelID": self.model},
                "parts": [{"id": identity, "type": "text", "text": text}],
                **(
                    {
                        "system": "\n\n".join(
                            value
                            for value in (
                                self.system_instructions,
                                OPENCODE_PROCESS_INSTRUCTIONS.replace(
                                    "SESSION_ID", self.session_id
                                ).replace(
                                    "/home/user/Documents", shlex.quote(self.cwd)
                                ),
                            )
                            if value
                        )
                    }
                ),
            },
            initial_input=initial_input,
        )
        await self.rpc.finish_current()

    async def answer_question(self, props):
        if props["sessionID"] not in self.owned_sessions:
            raise NativeProtocolError("native question belongs to an unowned session")
        answered = await answer_native_questions(
            self.environment,
            session_id=props["sessionID"],
            tool_use_id=props["id"],
            input_value={"questions": props["questions"]},
            visible_messages=visible_assistant_messages(self),
        )
        # v3.6 I-21: OpenCode has no timeout branch of its own (it would wait
        # forever). After the fixed window an unanswered question is answered
        # with the pinned Claude Code's own unanswered text.
        result = await self.request(
            "POST",
            f"/question/{props['id']}/reply",
            {
                "answers": [
                    [answered["answers"].get(row["question"], NO_RESPONSE_TEXT)]
                    for row in props["questions"]
                ]
            },
        )
        if result is not True:
            raise NativeProtocolError("OpenCode rejected the native question answer")
        await self.rpc.finish_current()

    def _consume_stream_delta(self, props):
        if (
            props.get("sessionID") != self.session_id
            or props.get("messageID") in self._delta_settled
            or not props.get("delta")
        ):
            return
        if self._delta_activity is not None:
            self._delta_activity()
        if self.recovery.phase is not None:
            self.recovery.deadline = time.monotonic() + self.recovery.timeout

    async def release_turn(self):
        """Release the frames of the turn this task last consumed (I-22)."""
        await self.rpc.finish_current()

    def adopt_turn(self, task):
        self.rpc.transfer_owner(task, asyncio.current_task())

    async def execute_turn(self, text, *, on_activity=None):
        if self._turn_active:
            raise NativeProtocolError("OpenCode already has an active turn consumer")
        notified = False

        def activity():
            nonlocal notified
            if not notified and callable(on_activity):
                notified = True
                on_activity()

        self._turn_active = True
        self._delta_settled = self.observed_messages.copy() if text is None else set()
        self._delta_activity = activity if text is None else None
        try:
            return await self._execute_turn(text, on_activity=activity)
        finally:
            self._turn_active = False
            self._delta_activity = None
            self._delta_settled = set()

    async def _execute_turn(self, text, *, on_activity=None):
        waiting_for_native_event = text is None
        # The native server can update an earlier user message after publishing
        # idle (for example to persist its summary). That is not a new turn.
        # Snapshot consumer progress here, not in _notification: the transport
        # reader may already have queued the next real turn's events.
        settled_messages = (
            self.observed_messages.copy() if waiting_for_native_event else set()
        )
        if text is not None:
            identity = self.message_id(str(uuid4()))
            self.initial_echo = (identity, text)
            record_initial_input(self, identity, text)
            self.initial_accepted.clear()
            await self.submit(text, identity, initial_input=True)
            await self.initial_accepted.wait()
        if self.inbox is not None:
            self.inbox.active.set()
        final = None
        activity_seen = False
        while True:
            try:
                async with asyncio.timeout(self.recovery.remaining()):
                    message = await self.rpc.event()
            except TimeoutError as error:
                raise AgentAPIError(
                    "OpenCode overflow recovery made no progress before its deadline"
                ) from error
            if message["method"] == "transport/error":
                raise NativeProtocolError(message["params"]["message"])
            if message["method"] != "event":
                continue
            event = message["params"]
            props = event.get("properties") or {}
            info = props.get("info") or {}
            part = props.get("part") or {}
            event_session = (
                props.get("sessionID") or info.get("sessionID") or part.get("sessionID")
            )
            message_id = None
            if event["type"] == "message.updated":
                message_id = info.get("id")
            elif event["type"] == "message.part.updated":
                message_id = part.get("messageID")
            elif event["type"] == "message.part.delta":
                message_id = props.get("messageID")
            if event_session == self.session_id and message_id is not None:
                if message_id in settled_messages:
                    continue
                self.observed_messages.add(message_id)
            if (
                waiting_for_native_event
                and not activity_seen
                and event_session == self.session_id
                and (
                    event["type"]
                    in {"question.asked", "message.updated", "message.part.updated"}
                    or (event["type"] == "message.part.delta" and props.get("delta"))
                    or (
                        event["type"] == "session.status"
                        and props["status"]["type"] != "idle"
                    )
                )
            ):
                activity_seen = True
                if callable(on_activity):
                    on_activity()
            if event["type"] == "question.asked":
                await self.answer_question(props)
            elif event["type"] == "message.updated":
                info = props["info"]
                if (
                    info.get("sessionID") != self.session_id
                    or info["role"] != "assistant"
                ):
                    continue
                final = info if self.recovery.message(info) else None
                # A completed response can precede session.idle while another
                # accepted input starts. Do not let that input overwrite an
                # explicit terminal response from this session.
                terminal_action = getattr(
                    getattr(self, "turn_protocol", None), "terminal_action", None
                )
                if final is not None and callable(terminal_action):
                    final_text = "\n".join(self.text.get(final["id"], {}).values())
                    if terminal_action(final_text) is not None:
                        parent = self.input_lineage.get(
                            final["parentID"], final["parentID"]
                        )
                        if parent not in self.accepted_inputs:
                            raise NativeProtocolError(
                                "OpenCode terminal response belongs to unaccepted input"
                            )
                        return NativeTurnResult(
                            self.session_id, final["id"], final_text
                        )
            elif (
                event["type"] == "session.error"
                and props.get("sessionID") == self.session_id
            ):
                self.recovery.overflow(props.get("error"))
                final = None
            elif (
                event["type"] == "session.compacted"
                and props.get("sessionID") == self.session_id
            ):
                self.recovery.compacted()
            elif event["type"] == "message.part.updated":
                part = props["part"]
                if part.get("sessionID") == self.session_id:
                    self.recovery.progress(
                        (
                            part["id"],
                            hashlib.sha256(
                                json.dumps(part, sort_keys=True).encode()
                            ).digest(),
                        )
                    )
            elif (
                event["type"] == "message.part.delta"
                and props.get("sessionID") == self.session_id
            ):
                self._consume_stream_delta(props)
            elif (
                event["type"] == "session.status"
                and props.get("sessionID") == self.session_id
            ):
                if props["status"]["type"] != "idle" or self.initial_echo is not None:
                    continue
                if self.recovery.phase is not None:
                    raise AgentAPIError(
                        "OpenCode became idle before overflow recovery completed"
                    )
                if final is None:
                    continue
                if getattr(self, "final_text_ends_episode", False):
                    if (
                        self.input_lineage.get(final["parentID"], final["parentID"])
                        not in self.accepted_inputs
                    ):
                        raise NativeProtocolError(
                            "OpenCode final belongs to unaccepted input"
                        )
                elif (
                    self.input_lineage.get(final["parentID"], final["parentID"])
                    != self.latest_input
                ):
                    continue
                final_text = "\n".join(self.text.get(final["id"], {}).values())
                if self.inbox is not None and not await self.inbox.finish_turn(
                    has_final_text=bool(final_text.strip())
                ):
                    continue
                return NativeTurnResult(
                    self.session_id,
                    final["id"],
                    final_text,
                )

    async def close(self, *, force=False):
        if force:
            await self.rpc.close(force=True)
        else:
            await self.rpc.close()


class CuaOpenCode(OpenCode):
    NATIVE_TURN_PROTOCOL = None
    # v3.6 I-8 (R197d). OpenCode 1.18.31 SessionCompaction.process builds its
    # history-summary request from the compacted head with every reasoning
    # part inlined verbatim (tool results are capped at 2000 chars, reasoning
    # is not). Ordinary turns never replay reasoning, so the auto-compaction
    # threshold (measured on ordinary requests) cannot bound it: two Trials
    # compacted at ~277k/~280k request tokens and their summary requests were
    # 1.83M chars and 4.06M chars / 1,174,299 tokens (94% reasoning), above
    # the 524288 window -> ContextOverflowError. This OpenCode server plugin
    # shortens only the summarizer's structured clone of that head
    # ("experimental.session.compacting" then
    # "experimental.chat.messages.transform"); the stored session and every
    # ordinary turn are unchanged.
    COMPACTION_PLUGIN = "opencode_compaction_plugin.mjs"
    COMPACTION_PLUGIN_NAME = "summary-reasoning.mjs"
    # Any configured plugin makes 1.18.31 wait for its background install of
    # @opencode-ai/plugin into the global config directory before the first
    # session exists (31 s online, 70 s with the registry refused). The
    # install is skipped when node_modules exists and the lock root already
    # lists the package (Npm.install checkNodeModules/checkDirty). The plugin
    # imports nothing, so declare the dependency as already present.
    PLUGIN_DEPENDENCY = {"@opencode-ai/plugin": "1.18.31"}

    def compaction_plugin_path(self):
        # setup() rejects a missing config directory before anything is written.
        if not self._config_directory:
            return None
        return self._config_directory + "/" + self.COMPACTION_PLUGIN_NAME

    def _compaction_plugin_files(self):
        root = self._config_directory
        lock = {
            "name": "opencode",
            "lockfileVersion": 3,
            "requires": True,
            "packages": {"": {"dependencies": self.PLUGIN_DEPENDENCY}},
        }
        return {
            self.compaction_plugin_path(): Path(__file__)
            .with_name(self.COMPACTION_PLUGIN)
            .read_bytes(),
            root + "/package.json": json.dumps(
                {"dependencies": self.PLUGIN_DEPENDENCY}, indent=2
            ).encode()
            + b"\n",
            root + "/package-lock.json": json.dumps(lock, indent=2).encode() + b"\n",
            root + "/node_modules/.package-lock.json": json.dumps(
                {"name": "opencode", "lockfileVersion": 3, "requires": True, "packages": {}},
                indent=2,
            ).encode()
            + b"\n",
        }

    def __init__(
        self,
        *args,
        working_directory=None,
        config_directory=None,
        resume_session_id=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._working_directory, self._config_directory = (
            working_directory,
            config_directory,
        )
        self.native_transport_root = session_root(
            hashlib.sha256(str(self.logs_dir).encode()).hexdigest()[:32]
        )
        self._native_transport = None
        self._resume_session_id = resume_session_id

    async def setup(self, environment):
        await super().setup(environment)
        if (
            not self._working_directory
            or not self._config_directory
            or not self._version
        ):
            raise ValueError(
                "native OpenCode requires a pinned version and directories"
            )
        native = callable(getattr(environment, "open_native_process", None))
        commands = []
        target = self._config_directory + "/config.json"
        config = self._native_config()
        if native:
            binary = "/usr/local/bin/opencode"
            commands.append(
                "python3 -c "
                + shlex.quote(
                    "import subprocess; assert subprocess.check_output(["
                    + repr(binary)
                    + ", '--version'],text=True).strip()=="
                    + repr(self._version)
                )
            )
            commands.append(native_write_command(target, json.dumps(config).encode()))
            commands.extend(
                native_write_command(path, data)
                for path, data in self._compaction_plugin_files().items()
            )
        else:
            result = await self.exec_as_agent(environment, "command -v opencode")
            binary = (result.stdout or "").strip()
            if result.return_code or not binary.startswith("/") or "\n" in binary:
                raise RuntimeError("the pinned OpenCode executable is unavailable")
            result = await self.exec_as_agent(
                environment, shlex.quote(binary) + " --version"
            )
            if (result.stdout or "").strip() != self._version:
                raise RuntimeError("OpenCode version does not match its profile")
            config = self._native_config()
            target = self._config_directory + "/config.json"
            await self.exec_as_agent(
                environment,
                "mkdir -p "
                + shlex.quote(self._config_directory)
                + " && printf %s "
                + shlex.quote(json.dumps(config))
                + " > "
                + shlex.quote(target),
            )
            for path, data in self._compaction_plugin_files().items():
                await self.exec_as_agent(environment, native_write_command(path, data))
        credential = self._get_env("DESKTOP_MODEL_API_KEY")
        if not credential:
            raise ValueError("native OpenCode requires a model credential")
        env: dict[str, str] = {
            "OPENCODE_CONFIG": target,
            "DESKTOP_MODEL_API_KEY": credential,
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_TELEMETRY": "1",
            "OPENCODE_SERVER_PASSWORD": secrets.token_urlsafe(32),
        }
        bridge = client_path("opencode_http_client.py")
        checks = []
        for source in ("opencode_http_client.py", "opencode_session_gateway.py"):
            if native:
                checks.append(
                    native_source_check(
                        Path(__file__).with_name(source),
                        client_path(source),
                        owner="root",
                    )
                )
            else:
                await install_native_source(
                    environment,
                    Path(__file__).with_name(source),
                    client_path(source),
                    owner="root",
                )
        self._native_transport = RemoteStdioTransport(
            environment,
            argv=native_launch_argv(["python3", bridge], commands, checks=checks)
            if native
            else ["python3", bridge],
            env=env,
            cwd=self._working_directory,
            root=self.native_transport_root,
            process_user=(
                environment.default_user
                if callable(getattr(environment, "open_native_process", None))
                else environment.evaluator_runtime_user()
            ),
        )
        await self._native_transport.prepare()
        self._server_argv = [
            binary,
            "serve",
            "--hostname",
            "127.0.0.1",
            "--port",
            "18432",
        ]

    def _native_config(self):
        raise NotImplementedError(
            "the OpenCode profile must provide its native configuration"
        )

    async def run(self, instruction, environment, context):
        if self._native_transport is None:
            raise RuntimeError("native OpenCode setup was not completed")
        session = OpenCodeServerSession(
            self._native_transport,
            environment=environment,
            argv=self._server_argv,
            cwd=self._working_directory,
            model=(getattr(self, "_visible_model", None) or self.model_name),
            user=environment.default_user,
            resume_session_id=self._resume_session_id,
        )
        self._native_result = await run_native_conversation(
            session,
            environment,
            self.render_instruction(instruction),
            logs_dir=self.logs_dir,
            turn_protocol=self.NATIVE_TURN_PROTOCOL,
        )
        context.metadata = {
            **(context.metadata or {}),
            "native_harness": "opencode-server",
            "native_session_id": self._native_result.session_id,
        }
