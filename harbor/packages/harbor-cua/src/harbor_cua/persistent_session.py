"""Persistent OpenClaw/DSH sessions over their pinned guest-native protocols."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
from uuid import NAMESPACE_URL, uuid4, uuid5

from harbor.agents.installed.base import AgentAPIError
from harbor.models.trial.outcome import (
    EvaluatorFaultError,
    EvidenceFaultError,
    ModelServiceFaultError,
    deterministic_model_failure,
    upstream_model_failure,
)

from harbor_cua.native_conversation import NativeTurnResult
from harbor_cua.native_input_provenance import (
    record_initial_input,
    record_native_dialogue_input,
    record_native_question_response,
    record_native_session_input,
)
from harbor_cua.native_rpc import (
    NativeJsonRpc,
    NativeProtocolError,
    NativeRequestRejected,
)
from harbor_cua.user_interaction import (
    answer_native_questions,
    record_visible_assistant_message,
    visible_assistant_messages,
)


def text_content(content):
    if isinstance(content, str):
        return content
    return "\n".join(
        block["text"]
        for block in content or []
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    )


SHUTDOWN_ACK_TIMEOUT_SEC = 20


def _publish_image_receipt(path, data):
    """Expose one complete native receipt, without replacing another call."""
    descriptor, name = tempfile.mkstemp(prefix=".native-image-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(data + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Observers may already have the after_tool_call event. Publishing the
        # empty destination first races their JSON reader even on local disks.
        # A hard link atomically creates the complete receipt and retains the
        # original exclusive-create contract for duplicate tool identities.
        os.link(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class PersistentRuntimeSession:
    def __init__(self, transport, *, harness, environment, launch_file):
        self.HARNESS = harness
        self.environment = environment
        self.launch_file = launch_file
        self.session_id = "agent:main:main" if harness == "openclaw" else uuid4().hex
        self.inbox = None
        self.input_logs_dir = None
        self.system_instructions = None
        self.initial = None
        self.input_origin = "initial_task"
        self.inline_inputs = set()
        self.initial_accepted = asyncio.Event()
        self.identities = {}
        self.texts = {}
        self.echoes = {}
        self.accepted = set()
        self.completed_inputs = set()
        self.turn_inputs = set()
        self.completion_owner = None
        self.latest_input = None
        self.turn = None
        self.final = None
        self.turn_input = None
        self.completed_turns = set()
        self.openclaw_ends = set()
        self.openclaw_outputs = {}
        self.openclaw_errors = {}
        self.openclaw_completions = {}
        self.openclaw_lifecycle = {}
        self.openclaw_run_ids = {}
        self.rpc = NativeJsonRpc(
            transport,
            server_request=self._question,
            notification=self._notification,
            server_response=self._question_response,
        )

    async def start(self):
        await self.rpc.connect()
        try:
            result = await self.rpc.request(
                "connect",
                {
                    "harness": self.HARNESS,
                    "session_id": self.session_id,
                    "launch_file": self.launch_file,
                },
            )
        except NativeRequestRejected as error:
            from harbor.models.trial.outcome import WorldEngineFaultError

            details = error.details if isinstance(error.details, dict) else {}
            message = str(details.get("message", ""))
            err_code = details.get("code")
            low = message.lower()
            transient = self.HARNESS == "openclaw" and (
                any(
                    message.startswith(f"gateway closed ({code}):")
                    for code in (1000, 1006, 1011, 1012, 1013)
                )
                or (err_code == -32000 and ("timeout" in low or "timed out" in low))
                or "gateway request timeout for connect" in low
                or "startup deadline exceeded" in low
            )
            # This port runs before any user instruction is submitted. A
            # transport startup rejection cannot be an agent capability result.
            raise WorldEngineFaultError(
                f"{self.HARNESS} native session startup rejected: {error}",
                code="native_harness_startup_failed",
                phase="agent_setup",
                retryable=transient,
            ) from error
        if result.get("session_id") != self.session_id:
            raise NativeProtocolError("native runtime changed its session identity")
        await self.rpc.finish_current()

    def message_id(self, source_id):
        return str(uuid5(NAMESPACE_URL, self.session_id + "\0" + source_id))

    async def _question(self, method, params):
        if method == "delivery":
            return self._accept_delivery(params)
        if method != "question" or params.get("session_id") != self.session_id:
            raise NativeProtocolError("question is outside the owned native session")
        return await answer_native_questions(
            self.environment,
            session_id=self.session_id,
            tool_use_id=params["tool_use_id"],
            input_value=params["input"],
            visible_messages=visible_assistant_messages(self),
        )

    async def _question_response(self, request, response):
        if request["method"] == "question":
            record_native_question_response(self, request, response)

    def _accept_delivery(self, params):
        if (
            self.HARNESS != "openclaw"
            or params.get("session_id") != self.session_id
            or not isinstance(params.get("delivery_id"), str)
            or not params["delivery_id"]
            or not isinstance(params.get("payload"), dict)
        ):
            raise NativeProtocolError(
                "delivery is outside the owned native conversation"
            )
        try:
            if self.input_logs_dir is None:
                raise OSError("native delivery journal is unavailable")
            path = Path(self.input_logs_dir) / "native-channel-deliveries.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as stream:
                stream.write(
                    json.dumps({**params, "state": "accepted"}, ensure_ascii=False)
                    + "\n"
                )
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as error:
            raise EvidenceFaultError(
                "Native channel delivery could not be persisted", phase="native_input"
            ) from error
        text = params["payload"].get("text")
        if isinstance(text, str) and text:
            record_visible_assistant_message(self, params["delivery_id"], text)
        return {"delivery_id": params["delivery_id"], "accepted": True}

    def _raise_openclaw_failure(self, run_id, outcome):
        message = str(
            self.openclaw_errors.get(run_id)
            or outcome.get("error")
            or outcome.get("status")
        )
        if (
            outcome.get("failure_origin") != "model_output"
            and run_id not in self.openclaw_errors
            and (outcome.get("result") or {}).get("cron")
        ):
            generated = run_id in self.openclaw_ends and run_id in self.openclaw_outputs
            raise EvaluatorFaultError(
                "OpenClaw cron "
                + ("delivery" if generated else "execution")
                + " failed: "
                + message,
                code="openclaw_cron_delivery_failed"
                if generated
                else "openclaw_cron_execution_failed",
                phase="native_delivery" if generated else "agent_execution",
            )
        if (
            outcome.get("failure_origin") == "model_output"
            and run_id not in self.openclaw_errors
            and (self.openclaw_outputs.get(run_id) or "").strip()
        ):
            # OpenClaw labels a turn whose own tool call failed (for example
            # "Edit: ... failed") as a model_output error even though the
            # model answered and produced a reply. That is the agent's own
            # tool outcome, not a model-service fault (v3.6 I-9): keep the
            # turn's reply and let the trial settle on its evidence.
            return False
        raise AgentAPIError("OpenClaw model request failed: " + message)

    def _record_identity(self, native_id, submitted_id):
        if self.input_logs_dir is None:
            return
        path = self.input_logs_dir / "native-input-identities.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "session_id": self.session_id,
                        "native_message_id": native_id,
                        "submitted_message_id": submitted_id,
                    }
                )
                + "\n"
            )
            stream.flush()
            os.fsync(stream.fileno())

    async def submit(self, text, identity, *, initial_input=False):
        if identity in self.texts and self.texts[identity] != text:
            raise NativeProtocolError(
                "native input identity was reused for different text"
            )
        self.texts[identity] = text
        if self.HARNESS == "openclaw":
            self.identities[identity] = identity
        result = await self.rpc.request(
            "prompt",
            {
                "session_id": self.session_id,
                "identity": identity,
                "text": text,
                "system_instructions": self.system_instructions,
            },
            initial_input=initial_input,
        )
        native_id = result.get("native_message_id")
        if not isinstance(native_id, str) or not native_id:
            raise NativeProtocolError(
                "native runtime did not identify its queued input"
            )
        if native_id in self.identities and self.identities[native_id] != identity:
            raise NativeProtocolError("native runtime reused a queued input identity")
        self.identities[native_id] = identity
        self._record_identity(native_id, identity)
        if native_id in self.echoes:
            await self._accept(native_id)
        await self.rpc.finish_current()

    async def _echo(self, native_id, text, retain_echo):
        if not isinstance(native_id, str) or not native_id:
            raise NativeProtocolError("native input echo has no identity")
        if native_id in self.echoes:
            if self.echoes[native_id][0] != text:
                raise NativeProtocolError("native runtime changed an accepted input")
            return
        release = await retain_echo()
        self.echoes[native_id] = (text, release)
        if native_id in self.identities:
            await self._accept(native_id)

    async def _accept(self, native_id):
        if native_id in self.accepted:
            return
        identity = self.identities[native_id]
        text, release = self.echoes[native_id]
        if text != self.texts[identity]:
            raise NativeProtocolError("native runtime changed submitted user text")
        self.accepted.add(native_id)
        self.latest_input = native_id
        if identity == self.initial:
            self.initial_accepted.set()
            await release()
        elif identity in self.inline_inputs:
            await release()
        elif self.inbox is not None and identity in self.inbox.pending:
            accepted = self.inbox.observe_echo(
                identity, text, accepted_message_id=native_id, handoff=release
            )
            if accepted is False:
                await release()
        else:
            await release()
            if not getattr(self, "_terminal_result_fenced", False):
                raise NativeProtocolError("native input has no submitting owner")

    async def _notification(self, row, retain_echo):
        if row["method"] == "openclaw/hook":
            p = row["params"]
            scoped_session = p["context"].get("sessionKey")
            if (
                p["name"] == "tool_result_persist"
                and scoped_session
                and self.input_logs_dir is not None
            ):
                event = p["event"]
                if event.get("isSynthetic"):
                    raise NativeProtocolError(
                        "synthetic OpenClaw result cannot prove screenshot bytes"
                    )
                identity = event.get("toolCallId") or p["context"].get("toolCallId")
                if not identity:
                    raise NativeProtocolError(
                        "OpenClaw persistence omitted its tool identity"
                    )
                directory = self.input_logs_dir / "native-tool-images"
                directory.mkdir(exist_ok=True)
                path = directory / (
                    hashlib.sha256(identity.encode()).hexdigest() + ".json"
                )
                data = json.dumps(
                    {
                        "call_id": identity,
                        "session_id": scoped_session,
                        "name": event["toolName"],
                        "images": [
                            block
                            for block in event["message"]["content"]
                            if block.get("type") == "image"
                        ],
                    }
                )
                _publish_image_receipt(path, data)
            if (
                p["name"] == "after_tool_call"
                and scoped_session
                and self.input_logs_dir is not None
            ):
                # Native MCP starts omit ctx in this pinned OpenClaw release.
                # Its scoped completion proves the original call's ownership;
                # retain that receipt without changing the start timestamp.
                event = p["event"]
                identity = event.get("toolCallId") or p["context"].get("toolCallId")
                if not identity:
                    raise NativeProtocolError(
                        "OpenClaw tool completion omitted its call identity"
                    )
                path = self.input_logs_dir / "native-tool-identities.jsonl"
                with path.open("a") as stream:
                    stream.write(
                        json.dumps(
                            {
                                "call_id": identity,
                                "session_id": scoped_session,
                                "run_id": p["context"].get("runId"),
                                "name": event["toolName"],
                                "arguments": event["params"],
                            }
                        )
                        + "\n"
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
            if scoped_session != self.session_id:
                return
            if p["name"] == "llm_input":
                # Cron reuses its native session/run ID. Input acceptance and
                # completion must refer to the same distinct execution.
                run_id = p.get("execution_id") or p["event"]["runId"]
                replay = p.get("input_replay")
                if replay is not None:
                    if (
                        replay
                        != {"kind": "native-recovery", "native_message_id": run_id}
                        or run_id not in self.accepted
                    ):
                        raise NativeProtocolError(
                            "OpenClaw recovery has no accepted input"
                        )
                    return
                if run_id in self.identities:
                    await self._echo(
                        run_id,
                        p.get("input_echo", {}).get("text", p["event"]["prompt"]),
                        retain_echo,
                    )
                elif run_id not in self.accepted:
                    self._native_input(run_id, p["event"]["prompt"], run_id)
            return
        if row["method"] != "dsh/event":
            return
        native = row["params"]
        p = native.get("params") or {}
        if (
            native.get("method") == "session.event"
            and (p.get("event") or {}).get("type") == "assistant/chunk"
        ):
            return True
        if (
            native.get("method") != "session.event"
            or p.get("sessionId") != self.session_id
        ):
            return
        event = p["event"]
        data = event.get("data") or {}
        if event["type"] == "agent/inbox/spliced":
            for message in data.get("inserted", []):
                if message.get("role") != "user":
                    continue
                if message.get("source", {}).get("kind") == "user":
                    await self._echo(
                        message["id"], text_content(message["content"]), retain_echo
                    )
                elif message["id"] not in self.accepted:
                    self._native_input(
                        message["id"],
                        text_content(message["content"]),
                        str(event["seq"]),
                    )

    def _native_input(self, identity, text, event_id):
        if self.latest_input is None:
            raise NativeProtocolError("native continuation preceded the initial task")
        record_native_session_input(
            self,
            {"id": identity, "messageID": identity, "text": text},
            self.latest_input,
            event_id,
        )
        self.accepted.add(identity)
        self.latest_input = identity

    async def release_turn(self):
        if self.completion_owner is not None:
            await self.rpc.finish_owner(self.completion_owner)
            self.completion_owner = None

    async def execute_turn(self, text, *, on_activity=None):
        await self.release_turn()
        if text is not None:
            identity = self.message_id(str(uuid4()))
            initial_input = self.initial is None
            if initial_input:
                if self.input_origin != "initial_task":
                    raise NativeProtocolError(
                        "the native session must start with one task input"
                    )
                self.initial = identity
                record_initial_input(self, identity, text)
            else:
                if self.input_origin not in {"user_turn", "host_continuation"}:
                    raise NativeProtocolError(
                        "later native input requires its actual dialogue source"
                    )
                self.inline_inputs.add(identity)
                record_native_dialogue_input(
                    self, identity, text, source=self.input_origin
                )
            await self.submit(text, identity, initial_input=initial_input)
        if self.inbox is not None and (text is None or self.initial_accepted.is_set()):
            self.inbox.active.set()
        active = False
        while True:
            row = await self.rpc.event()
            if self.inbox is not None and self.initial_accepted.is_set():
                self.inbox.active.set()
            if row["method"] == "transport/error":
                raise NativeProtocolError(row["params"]["message"])
            if self.HARNESS == "dsh":
                native = row.get("params") or {}
                p = native.get("params") or {}
                if (
                    row["method"] != "dsh/event"
                    or p.get("sessionId") != self.session_id
                ):
                    continue
                if native.get("method") != "session.event":
                    continue
                event = p["event"]
                data = event.get("data") or {}
                turn = str(data.get("turn", self.turn))
                if event["type"] == "turn/start":
                    if turn in self.completed_turns:
                        raise NativeProtocolError("DSH reused a completed native turn")
                    self.turn, self.final, self.turn_input = turn, None, None
                    self.turn_inputs.clear()
                    active = True
                elif event["type"] == "user/message" and data["id"] in self.accepted:
                    self.turn_input = data["id"]
                    self.turn_inputs.add(data["id"])
                elif event["type"] == "assistant/message":
                    self.final = text_content(data["message"].get("content"))
                    record_visible_assistant_message(
                        self, data["message"]["id"], self.final
                    )
                elif event["type"] == "turn/end":
                    reason = data.get("reason") or {}
                    if reason.get("kind") != "completed":
                        message = "DSH native turn failed: " + json.dumps(reason)
                        if upstream_model_failure(reason):
                            # The provider failed (HTTP 5xx/429, overload);
                            # the native protocol itself is intact (I-7).
                            raise ModelServiceFaultError(
                                message,
                                code=(
                                    "native_model_output_limit"
                                    if reason.get("kind") == "max-tokens"
                                    else "native_model_request_failed"
                                ),
                                retryable=not deterministic_model_failure(message),
                            )
                        raise NativeProtocolError(message)
                    if self.turn is None or turn != self.turn:
                        raise NativeProtocolError("DSH ended an unknown turn")
                    self.completed_turns.add(turn)
                    self.completed_inputs.update(self.turn_inputs)
                    if self._is_terminal_result():
                        if self.turn_input not in self.accepted:
                            raise NativeProtocolError(
                                "DSH terminal belongs to unaccepted input"
                            )
                        return self._completed_result(turn)
                    if self.turn_input != self.latest_input:
                        continue
                    if self.inbox is not None and not await self.inbox.finish_turn(
                        has_final_text=bool(self.final and self.final.strip())
                    ):
                        continue
                    return self._completed_result(turn)
            else:
                p = row.get("params") or {}
                if row["method"] == "openclaw/completed":
                    if p.get("session_id") != self.session_id:
                        continue
                    run_id = p.get("execution_id") or p["run_id"]
                    self.openclaw_completions[run_id] = p["outcome"]
                    if p["outcome"].get("status") != "ok" and not (
                        # A model_output error may be the agent's own failed
                        # tool call; decide once the reply has arrived (below).
                        p["outcome"].get("failure_origin") == "model_output"
                        and run_id not in self.openclaw_errors
                    ):
                        self._raise_openclaw_failure(run_id, p["outcome"])
                elif row["method"] == "openclaw/event":
                    # Lifecycle broadcasts can be recovered after independent
                    # scoped IPC hooks. Only llm_input owns attempt-state reset;
                    # a late original start must not erase committed output.
                    payload = p.get("payload") or {}
                    native_id = payload.get("runId")
                    data = payload.get("data") or {}
                    sequence = payload.get("seq")
                    scoped_session = payload.get("sessionKey")
                    owned = scoped_session == self.session_id or (
                        not scoped_session
                        and (
                            native_id in self.openclaw_run_ids.values()
                            or native_id in self.accepted
                            or native_id == self.latest_input
                        )
                    )
                    if (
                        owned
                        and payload.get("stream") == "lifecycle"
                        and isinstance(native_id, str)
                        and type(sequence) is int
                        and data.get("phase") in {"start", "end", "error"}
                    ):
                        previous = self.openclaw_lifecycle.get(native_id)
                        if previous is None or sequence > previous[0]:
                            self.openclaw_lifecycle[native_id] = (sequence, data)
                    continue
                elif (
                    row["method"] != "openclaw/hook"
                    or p["context"].get("sessionKey") != self.session_id
                ):
                    continue
                else:
                    run_id = (
                        p.get("execution_id")
                        or p["context"].get("runId")
                        or p["event"].get("runId")
                    )
                if p.get("name") == "llm_input":
                    # The scoped hook is emitted for every native attempt.
                    # Recovery lifecycle events can omit sessionKey, so they
                    # cannot be the authority for resetting attempt state.
                    self.openclaw_outputs.pop(run_id, None)
                    self.openclaw_errors.pop(run_id, None)
                    self.openclaw_ends.discard(run_id)
                    self.openclaw_completions.pop(run_id, None)
                    self.openclaw_run_ids[run_id] = p["event"]["runId"]
                    self.turn, self.final = run_id, None
                    active = True
                    if on_activity is not None:
                        on_activity()
                        on_activity = None
                elif p.get("name") == "llm_output":
                    assistant = p["event"].get("lastAssistant") or {}
                    if assistant.get("stopReason") == "error":
                        self.openclaw_errors[run_id] = str(
                            assistant.get("errorMessage") or "native model error"
                        )
                    else:
                        self.openclaw_errors.pop(run_id, None)
                    self.openclaw_outputs[run_id] = (
                        text_content(
                            (p["event"].get("lastAssistant") or {}).get("content")
                        )
                        if not p.get("reply_suppressed")
                        else ""
                    )
                    record_visible_assistant_message(
                        self, run_id, self.openclaw_outputs[run_id]
                    )
                elif p.get("name") == "agent_end":
                    if not p["event"].get("success"):
                        self.openclaw_errors[run_id] = str(
                            p["event"].get("error") or "native agent error"
                        )
                    if not run_id or run_id in self.openclaw_ends:
                        raise NativeProtocolError(
                            "OpenClaw ended an unknown or repeated run"
                        )
                    self.openclaw_ends.add(run_id)
                if (
                    run_id not in self.openclaw_ends
                    or run_id not in self.openclaw_outputs
                    or run_id not in self.openclaw_completions
                ):
                    continue
                outcome = self.openclaw_completions[run_id]
                lifecycle = self.openclaw_lifecycle.get(
                    self.openclaw_run_ids.get(run_id, run_id)
                )
                meta = (outcome.get("result") or {}).get("meta") or {}
                if (
                    lifecycle is not None
                    and lifecycle[1].get("phase") == "error"
                    and meta.get("stopReason") == "toolUse"
                    and meta.get("replayInvalid") is True
                ):
                    # An outer status=ok can contain a stale toolUse assistant
                    # after the SDK removed a failed generation from history.
                    # Check the latest ordered native lifecycle only after the
                    # outer retry loop has returned; inner failures may recover.
                    self.openclaw_errors.setdefault(
                        run_id, str(lifecycle[1].get("error") or "native model error")
                    )
                if outcome.get("status") != "ok" or run_id in self.openclaw_errors:
                    # Returns False only for an agent-owned tool failure whose
                    # turn still delivered a reply; otherwise it raises.
                    self._raise_openclaw_failure(run_id, outcome)
                self.completed_turns.add(run_id)
                self.completed_inputs.add(run_id)
                self.final = self.openclaw_outputs.pop(run_id)
                if self._is_terminal_result():
                    if run_id not in self.accepted:
                        raise NativeProtocolError(
                            "OpenClaw terminal belongs to unaccepted input"
                        )
                    return self._completed_result(run_id)
                if run_id != self.latest_input:
                    continue
                if self.inbox is not None and not await self.inbox.finish_turn(
                    has_final_text=bool(self.final and self.final.strip())
                ):
                    continue
                return self._completed_result(run_id)
            if active and on_activity is not None:
                on_activity()
                on_activity = None

    def _is_terminal_result(self):
        terminal_action = getattr(
            getattr(self, "turn_protocol", None), "terminal_action", None
        )
        return (
            bool(self.final)
            and callable(terminal_action)
            and terminal_action(self.final) is not None
        )

    @property
    def has_pending_native_inputs(self):
        return bool(self.accepted - self.completed_inputs) or bool(
            self.inbox is not None and self.inbox.pending
        )

    def _completed_result(self, turn_id):
        self.completion_owner = asyncio.current_task()
        return NativeTurnResult(self.session_id, turn_id, self.final)

    async def close(self, *, force=False):
        failed = bool(getattr(self.rpc, "observed_failure", False))
        try:
            if not force and not self.rpc.closed and not failed:
                # Only the application handshake is bounded here. A runtime
                # that does not acknowledge shutdown after its completed turn
                # is reaped through the provider's force close instead.
                try:
                    async with asyncio.timeout(SHUTDOWN_ACK_TIMEOUT_SEC):
                        await self.rpc.request("shutdown", {})
                except TimeoutError:
                    logging.getLogger(__name__).warning(
                        "%s did not acknowledge shutdown within %ss; force-closing",
                        self.HARNESS,
                        SHUTDOWN_ACK_TIMEOUT_SEC,
                    )
                    force = True
                else:
                    # Returning the acknowledgement's native output lease is a
                    # committed native transaction (release-output waits for
                    # the guest clock's finish transition, which follows any
                    # in-flight World settlement). Cancellation cannot shorten
                    # it, so it is not placed under the handshake timer: R135
                    # converted such slow-but-successful releases into
                    # native_session_close_timeout. Its bound is the native
                    # client's request deadline plus the controller's
                    # cancellation deadline.
                    await self.rpc.finish_current()
        finally:
            await self.rpc.close(force=force or failed)
