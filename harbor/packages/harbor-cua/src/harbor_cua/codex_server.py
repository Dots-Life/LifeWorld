"""Persistent Codex app-server sessions using the public native protocol."""

from __future__ import annotations

import asyncio
import hashlib
import re
import shlex
import time
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from harbor.agents.installed.base import AgentAPIError, NativeAgentAPIError
from harbor.models.trial.outcome import ModelServiceFaultError
from harbor_cua.codex import CuaCodex
from harbor_cua.codex_failure import CodexFailureObserver
from harbor_cua.codex_threads import CodexThreadOwnership
from harbor_cua.guest_paths import session_root
from harbor_cua.native_conversation import (
    NativeTurnResult,
    _record_terminal_result,
    run_native_conversation,
)
from harbor_cua.native_input_provenance import (
    record_initial_input,
    record_native_question_response,
)
from harbor_cua.native_rpc import (
    NativeJsonRpc,
    NativeProtocolError,
    NativeRequestRejected,
)
from harbor_cua.native_setup import native_launch_argv, native_write_command
from harbor_cua.stdio_transport import RemoteStdioTransport
from harbor_cua.user_interaction import (
    answer_native_questions,
    NO_RESPONSE_TEXT,
    record_visible_assistant_delta,
    record_visible_assistant_message,
    visible_assistant_messages,
)

CODEX_PROCESS_INSTRUCTIONS = """Codex command and continuation behavior:
exec_command preserves a running root command when it returns a session ID;
yield_time_ms controls how soon it returns, not how long the command can run.
The session can continue after your current turn ends. Once its root shell
exits, Codex cleans up that command's process group with SIGKILL, including
children started with `&` or `nohup`. A printed Unix PID is not a native session
ID and does not confirm that such children survived.
If you choose to schedule a follow-up to this conversation, this computer runs
a local Codex server accessible to the native `codex queue` command. For example,
use exec_command with cmd `sleep 120; TERM=xterm codex queue --thread "$CODEX_THREAD_ID" --message 'Continue the follow-up I scheduled.'`, login false,
and yield_time_ms 1000. Keep that command in the foreground (no trailing `&`),
and check that the result reports a running session ID before ending the turn.
Choose the delay and message yourself. Keep CODEX_HOME unchanged so the CLI
reaches this server. You can inspect the native session using write_stdin.
These sessions are not durable timers: shutdown ends them, and Codex may prune
older sessions when its 64-session soft limit is reached. Keep outstanding
commands limited and verify their results; queue acceptance and completion of
the requested work are different events.
"""


class CodexAppServerSession:
    HARNESS = "codex"

    def __init__(
        self, transport, *, environment, model, provider, cwd, resume_session_id=None
    ):
        self.environment = environment
        self.model = model
        self.failure_observer = CodexFailureObserver(model)
        self.terminal_failures = []
        self.provider = provider
        self.cwd = cwd
        self.session_id = None
        self.resume_session_id = (
            str(UUID(resume_session_id)) if resume_session_id is not None else None
        )
        self.owned_threads = set()
        self.thread_ownership = CodexThreadOwnership()
        self._thread_notification_timer = None
        self._thread_notification_failure = None
        self._thread_notifications_closed = False
        self.turn_id = None
        self.latest_submitted_turn = None
        self.turn_lock = asyncio.Lock()
        self.completed_turns = set()
        self.owned_turns = set()
        self._turn_has_final_text = {}
        self.inbox = None
        self.initial_echo = None
        self.size_recoveries = 0
        self.consecutive_size_recoveries = 0
        self.transient_recoveries = 0
        self.consecutive_transient_recoveries = 0
        self.compaction_timeout_sec = 600.0
        self.transient_retry_base_sec = 2.0
        self.recovery_ready = asyncio.Event()
        self.recovery_ready.set()
        self.recovery_failure = None
        self.rpc = NativeJsonRpc(
            transport,
            server_request=self._server_request,
            notification=self._notification,
            server_response=self._server_response,
        )

    async def start(self):
        try:
            await self.rpc.connect()
            await self.rpc.request(
                "initialize",
                {
                    "clientInfo": {"name": "harbor_cua", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            await self.rpc.send({"method": "initialized", "params": {}})
            response = await self.rpc.request(
                "thread/resume"
                if self.resume_session_id is not None
                else "thread/start",
                {
                    **(
                        {"threadId": self.resume_session_id, "excludeTurns": True}
                        if self.resume_session_id is not None
                        else {"allowProviderModelFallback": False}
                    ),
                    "model": self.model,
                    "modelProvider": self.provider,
                    "cwd": self.cwd,
                    "approvalPolicy": "never",
                    "sandbox": "danger-full-access",
                    "developerInstructions": "\n\n".join(
                        value
                        for value in (
                            getattr(self, "system_instructions", None),
                            CODEX_PROCESS_INSTRUCTIONS,
                        )
                        if value
                    ),
                },
            )
            self.session_id = response["thread"]["id"]
            UUID(self.session_id)
            if (
                self.resume_session_id is not None
                and self.session_id != self.resume_session_id
            ):
                raise NativeProtocolError("Codex resumed a different conversation")
            self.owned_threads.add(self.session_id)
        except BaseException:
            await self.rpc.close()
            raise

    def message_id(self, source_id):
        return str(uuid5(UUID(self.session_id), source_id))

    async def _server_response(self, request, response):
        record_native_question_response(self, request, response)

    async def _server_request(self, method, params):
        if method != "item/tool/requestUserInput":
            raise NativeProtocolError("unsupported native Codex request: " + method)
        if params.get("threadId") not in self.owned_threads:
            raise NativeProtocolError("native question belongs to another thread")
        questions = params.get("questions")
        if not isinstance(questions, list) or not questions:
            raise NativeProtocolError("native question has no questions")
        ids = [row.get("id") for row in questions]
        if any(not isinstance(value, str) or not value for value in ids) or len(
            set(ids)
        ) != len(ids):
            raise NativeProtocolError("native question identities are invalid")
        normalized = {
            "questions": [
                {**row, "options": row.get("options") or []} for row in questions
            ]
        }
        answered = await answer_native_questions(
            self.environment,
            session_id=params["threadId"],
            tool_use_id=params["itemId"],
            input_value=normalized,
            visible_messages=visible_assistant_messages(self),
        )
        # v3.6 I-21: Codex returns the answer JSON verbatim to the model and
        # has no timeout branch here (its terminal UI's auto-resolution sends
        # an empty answer). After the fixed window an unanswered question
        # carries Claude Code's native away-from-keyboard text.
        return {
            "answers": {
                row["id"]: {
                    "answers": [
                        answered["answers"].get(row["question"], NO_RESPONSE_TEXT)
                    ]
                }
                for row in questions
            }
        }

    async def _notification(self, event, retain_echo):
        if self._thread_notification_failure is not None:
            raise self._thread_notification_failure
        ready = self.thread_ownership.observe(
            event, root=self.session_id, owned=self.owned_threads
        )
        self._schedule_thread_notification_expiry()
        if not ready:
            # Keep only quarantined protocol data, not a native output lease:
            # the producer must remain able to emit its parent spawn receipt.
            return True
        for admitted in ready:
            self.failure_observer.observe(admitted)
        params = event.get("params") or {}
        thread_id = params.get("threadId")
        if thread_id != self.session_id:
            return
        if event["method"] == "item/agentMessage/delta":
            record_visible_assistant_delta(self, params["itemId"], params["delta"])
        if event["method"] == "turn/started":
            identity = params["turn"]["id"]
            self._turn_has_final_text.pop(identity, None)
            self.owned_turns.add(identity)
            if identity not in self.completed_turns:
                self.turn_id = identity
        if (
            event["method"] == "error"
            and not params.get("willRetry")
            and self._size_error(params.get("error"))
        ):
            self.recovery_ready.clear()
        item = params.get("item") or {}
        if event["method"] == "item/completed" and item.get("type") == "agentMessage":
            record_visible_assistant_message(self, item["id"], item.get("text"))
        if event["method"] in {"item/started", "item/completed"}:
            turn_id = params.get("turnId")
            if (
                event["method"] == "item/completed"
                and item.get("type") == "agentMessage"
                and item.get("phase") in {None, "final_answer"}
            ):
                text = item.get("text")
                self._turn_has_final_text[turn_id] = isinstance(text, str) and bool(
                    text.strip()
                )
            elif item.get("type") not in {"userMessage", "agentMessage", "reasoning"}:
                self._turn_has_final_text.pop(turn_id, None)
        if event["method"] == "turn/completed":
            identity = params["turn"]["id"]
            self.completed_turns.add(identity)
            has_final_text = self._turn_has_final_text.pop(identity, False)
            if (
                params["turn"]["status"] == "completed"
                and has_final_text
                and self.recovery_ready.is_set()
                and self.inbox is not None
                and self.inbox.final_result_ends_episode
            ):
                self.inbox.close()
            if self.turn_id == identity:
                self.turn_id = None
        if event["method"] != "item/completed" or item.get("type") != "userMessage":
            return
        text = "\n".join(
            part["text"] for part in item["content"] if part.get("type") == "text"
        )
        client_id = item.get("clientId")
        if self.initial_echo and client_id == self.initial_echo[0]:
            if text != self.initial_echo[1]:
                raise NativeProtocolError("Codex changed the submitted user input")
            self.initial_echo = None
        if self.inbox is not None and client_id in self.inbox.pending:
            release = await retain_echo()
            self.inbox.observe_echo(
                client_id, text, accepted_message_id=item["id"], handoff=release
            )

    def _schedule_thread_notification_expiry(self):
        if self._thread_notification_timer is not None:
            self._thread_notification_timer.cancel()
            self._thread_notification_timer = None
        deadline = self.thread_ownership.deadline
        if deadline is not None and not self._thread_notifications_closed:
            self._thread_notification_timer = asyncio.get_running_loop().call_later(
                max(0, deadline - time.monotonic()), self._expire_thread_notifications
            )

    def _expire_thread_notifications(self):
        self._thread_notification_timer = None
        if self._thread_notifications_closed:
            return
        try:
            self.thread_ownership.check_expired()
        except NativeProtocolError as error:
            self._thread_notification_failure = error
            self.rpc.observed_failure = True
            self.rpc.events.put_nowait((error, None))
        else:
            self._schedule_thread_notification_expiry()

    async def submit(self, text, identity):
        while True:
            await self.recovery_ready.wait()
            async with self.turn_lock:
                if not self.recovery_ready.is_set():
                    continue
                if self.recovery_failure is not None:
                    raise self.recovery_failure
                await self._submit_ready(text, identity)
                break
        await self.rpc.finish_current()

    async def _submit_ready(self, text, identity):
        if self.inbox is not None and self.inbox.closed:
            return
        if self.turn_id is None:
            await self._start_turn(text, identity)
        else:
            target = self.turn_id
            try:
                response = await self.rpc.request(
                    "turn/steer",
                    {
                        "threadId": self.session_id,
                        "expectedTurnId": target,
                        "clientUserMessageId": identity,
                        "input": [{"type": "text", "text": text}],
                    },
                )
            except NativeRequestRejected:
                if self.inbox is not None and self.inbox.closed:
                    return
                # A turn may finish between the local check and the RPC.
                # Reconcile against the native thread, never error prose.
                state = await self.rpc.request(
                    "thread/read",
                    {
                        "threadId": self.session_id,
                        "includeTurns": True,
                    },
                )
                turns = state["thread"]["turns"]
                finished = any(
                    row["id"] == target and row["status"] != "inProgress"
                    for row in turns
                )
                if not finished or any(row["status"] == "inProgress" for row in turns):
                    raise
                await self._start_turn(text, identity)
            else:
                if response.get("turnId") != target:
                    raise NativeProtocolError("Codex steered a different active turn")
                self.latest_submitted_turn = target

    async def _start_turn(self, text, identity):
        response = await self.rpc.request(
            "turn/start",
            {
                "threadId": self.session_id,
                **({"clientUserMessageId": identity} if identity is not None else {}),
                "input": [{"type": "text", "text": text}] if text is not None else [],
            },
            initial_input=text is not None,
        )
        identity = response["turn"]["id"]
        self.owned_turns.add(identity)
        self.latest_submitted_turn = identity
        self.turn_id = None if identity in self.completed_turns else identity

    @staticmethod
    def _size_error(error):
        if not isinstance(error, dict):
            return False
        info = error.get("codexErrorInfo")
        if info == "contextWindowExceeded":
            return True
        if isinstance(info, dict) and any(
            isinstance(value, dict) and value.get("httpStatusCode") == 413
            for value in info.values()
        ):
            return True
        return bool(
            re.search(r"\b(?:status|HTTP) 413\b", str(error.get("message", "")))
        )

    @staticmethod
    def _transient_stream_error(error) -> bool:
        if error is None:
            return False
        if isinstance(error, dict):
            info = error.get("codexErrorInfo")
            if isinstance(info, str) and info in {
                "httpConnectionFailed",
                "responseStreamDisconnected",
            }:
                return True
            if isinstance(info, dict) and any(
                isinstance(value, dict) and value.get("httpStatusCode") in {429, 500, 502, 503, 504}
                for value in info.values()
            ):
                return True
            text = str(error.get("message", "")) + " " + str(error)
        else:
            text = str(error)
        return bool(
            re.search(
                r"stream closed before response\.completed"
                r"|stream idle timeout"
                r"|headers timed out"
                r"|connection reset|broken pipe|unexpected eof|socket hang up"
                r"|service unavailable|bad gateway|gateway timeout|overloaded"
                r"|\b(?:status|HTTP)\s*:?\s*(?:429|500|502|503|504)\b",
                text,
                re.IGNORECASE,
            )
        )

    async def _compact_and_resume(self):
        """Use the pinned CLI's compactor and resume the same accepted history.

        An empty native turn resumes work without inventing another user
        instruction, resending the initial task, or replaying completed tools.
        """
        if self.consecutive_size_recoveries >= 3:
            raise AgentAPIError(
                "Codex request-size recovery exhausted after three compactions"
            )
        self.size_recoveries += 1
        self.consecutive_size_recoveries += 1
        await self.rpc.finish_current()
        max_attempts = 2
        async with self.turn_lock:
            for attempt in range(1, max_attempts + 1):
                try:
                    async with asyncio.timeout(self.compaction_timeout_sec):
                        await self.rpc.request(
                            "thread/compact/start", {"threadId": self.session_id}
                        )
                        await self.rpc.finish_current()
                        compact_turn = None
                        compacted = False
                        while True:
                            event = await self.rpc.event()
                            params = event.get("params") or {}
                            if params.get("threadId") not in {None, self.session_id}:
                                await self.rpc.finish_current()
                                continue
                            method = event["method"]
                            if method == "turn/started":
                                if compact_turn is not None:
                                    raise NativeProtocolError(
                                        "unexpected turn during Codex compaction"
                                    )
                                compact_turn = params["turn"]["id"]
                                self.owned_turns.add(compact_turn)
                                await self.rpc.finish_current()
                            elif (
                                method == "item/completed"
                                and (params.get("item") or {}).get("type")
                                == "contextCompaction"
                            ):
                                if params.get("turnId") != compact_turn:
                                    raise NativeProtocolError(
                                        "Codex compaction belongs to another turn"
                                    )
                                compacted = True
                                await self.rpc.finish_current()
                            elif method == "error" and not params.get("willRetry"):
                                err = params.get("error")
                                await self.rpc.finish_current()
                                if self._transient_stream_error(err):
                                    raise ModelServiceFaultError(
                                        "Codex compaction transient failure: "
                                        + str(err),
                                        code="codex_compaction_transient_failed",
                                        retryable=True,
                                    )
                                raise AgentAPIError(
                                    "Codex compaction failed: " + str(err)
                                )
                            elif method == "turn/completed":
                                turn = params["turn"]
                                await self.rpc.finish_current()
                                if (
                                    turn["id"] != compact_turn
                                    or turn["status"] != "completed"
                                    or not compacted
                                ):
                                    if self._transient_stream_error(turn.get("error")):
                                        raise ModelServiceFaultError(
                                            "Codex compaction interrupted by transient upstream error: "
                                            + str(turn.get("error")),
                                            code="codex_compaction_transient_failed",
                                            retryable=True,
                                        )
                                    raise AgentAPIError(
                                        "Codex did not complete native context compaction"
                                    )
                                break
                            else:
                                await self.rpc.finish_current()
                        break
                except TimeoutError as error:
                    await self.rpc.finish_current()
                    if attempt < max_attempts:
                        await asyncio.sleep(self.transient_retry_base_sec * attempt)
                        continue
                    raise ModelServiceFaultError(
                        "Codex native context compaction timed out waiting for completion",
                        code="codex_compaction_timeout",
                        retryable=True,
                    ) from error
                except ModelServiceFaultError:
                    if attempt < max_attempts:
                        await asyncio.sleep(self.transient_retry_base_sec * attempt)
                        continue
                    raise
            await self.rpc.finish_current()
            await self._start_turn(None, None)
            await self.rpc.finish_current()

    async def release_turn(self):
        """Release the frames of the turn this task last consumed (I-22)."""
        await self.rpc.finish_current()

    def adopt_turn(self, task):
        self.rpc.transfer_owner(task, asyncio.current_task())

    async def execute_turn(self, text, *, on_activity=None):
        session_id = self.session_id
        if not isinstance(session_id, str) or not session_id:
            raise NativeProtocolError(
                "Codex turn requires an initialized native session"
            )
        waiting_for_native_event = text is None
        if text is not None:
            identity = str(uuid4())
            self.initial_echo = (identity, text)
            record_initial_input(self, identity, text)
            await self.submit(text, identity)
        if self.inbox is not None:
            self.inbox.active.set()
        final_by_turn = {}
        oversized_turns = set()
        transient_turns = set()
        activity_seen = False
        while True:
            event = await self.rpc.event()
            params = event.get("params") or {}
            if params.get("threadId") not in {None, self.session_id}:
                continue
            if waiting_for_native_event and not activity_seen:
                method = event["method"]
                if method == "turn/started":
                    turn_id = params["turn"]["id"]
                    if turn_id not in self.completed_turns:
                        self.owned_turns.add(turn_id)
                    activity_seen = True
                    if callable(on_activity):
                        on_activity()
                elif method in {"item/started", "item/completed", "turn/completed"}:
                    activity_seen = True
                    if callable(on_activity):
                        on_activity()
            item = params.get("item") or {}
            if (
                event["method"] == "item/completed"
                and item.get("type") == "agentMessage"
            ):
                if item.get("phase") in {None, "final_answer"}:
                    final_by_turn[params["turnId"]] = item["text"]
            elif event["method"] in {"item/started", "item/completed"} and item.get(
                "type"
            ) not in {"userMessage", "agentMessage", "reasoning"}:
                # Prose preceding a tool is not a final delivery. Only a later
                # final agent message can seal this native turn.
                final_by_turn.pop(params.get("turnId"), None)
                if (
                    event["method"] == "item/completed"
                    and item.get("type") != "contextCompaction"
                ):
                    self.consecutive_size_recoveries = 0
                    self.consecutive_transient_recoveries = 0
            elif event["method"] == "error" and not params.get("willRetry"):
                if self._size_error(params.get("error")):
                    oversized_turns.add(params.get("turnId"))
                elif self._transient_stream_error(params.get("error")):
                    transient_turns.add(params.get("turnId"))
                else:
                    message = "Codex native error: " + str(params.get("error"))
                    context = self.failure_observer.failure(event)
                    if context is not None:
                        failure = NativeAgentAPIError(message, native_failure=context)
                        self.terminal_failures.append((event, failure))
                        raise failure
                    raise AgentAPIError(message)
            elif event["method"] == "turn/completed":
                turn = params["turn"]
                if turn["id"] not in self.owned_turns:
                    if waiting_for_native_event:
                        self.owned_turns.add(turn["id"])
                    else:
                        raise NativeProtocolError("unexpected Codex terminal turn")
                if turn["status"] != "completed":
                    if turn["id"] in oversized_turns or self._size_error(
                        turn.get("error")
                    ):
                        final_by_turn.pop(turn["id"], None)
                        try:
                            await self._compact_and_resume()
                        except BaseException as error:
                            self.recovery_failure = error
                            raise
                        finally:
                            self.recovery_ready.set()
                        continue
                    if turn["id"] in transient_turns or self._transient_stream_error(
                        turn.get("error")
                    ):
                        final_by_turn.pop(turn["id"], None)
                        if self.consecutive_transient_recoveries < 3:
                            self.transient_recoveries += 1
                            self.consecutive_transient_recoveries += 1
                            await self.rpc.finish_current()
                            delay = min(
                                self.transient_retry_base_sec
                                * (2 ** (self.consecutive_transient_recoveries - 1)),
                                8.0,
                            )
                            if delay > 0:
                                await asyncio.sleep(delay)
                            async with self.turn_lock:
                                await self._start_turn(None, None)
                                await self.rpc.finish_current()
                            continue
                        raise ModelServiceFaultError(
                            "Codex turn transient stream failure exhausted: "
                            + str(turn.get("error")),
                            code="codex_stream_transient_failed",
                            retryable=True,
                        )
                    raise AgentAPIError("Codex turn failed: " + str(turn.get("error")))
                if self.initial_echo is not None:
                    raise NativeProtocolError("Codex completed before accepting input")
                final_text = final_by_turn.get(turn["id"])
                result = NativeTurnResult(
                    session_id,
                    turn["id"],
                    final_text,
                )
                terminal_action = getattr(
                    getattr(self, "turn_protocol", None), "terminal_action", None
                )
                action = (
                    terminal_action(final_text)
                    if isinstance(final_text, str) and callable(terminal_action)
                    else None
                )
                if action is not None:
                    # An explicit terminal marker seals this turn even when a
                    # newer native input is already queued.
                    await _record_terminal_result(
                        self.environment,
                        action,
                        result,
                        session=self,
                    )
                    if self.turn_id == turn["id"]:
                        self.turn_id = None
                    return result
                if self.inbox is not None and not await self.inbox.finish_turn(
                    has_final_text=isinstance(final_text, str)
                    and bool(final_text.strip())
                ):
                    # Submission can race this older turn's completion. Its
                    # native echo is consumed by the RPC reader; keep observing
                    # the already submitted input rather than replaying it or
                    # treating this unrelated terminal as a rejected input.
                    if self.latest_submitted_turn not in {None, turn["id"]}:
                        continue
                    raise NativeProtocolError(
                        "Codex ended with unaccepted native input"
                    )
                if self.latest_submitted_turn not in {None, turn["id"]}:
                    # The echo may already have arrived while finish_turn was
                    # waiting for submission_lock. Only the latest admitted
                    # turn can complete that input, even if it has also ended
                    # in the reader before this consumer sees the old event.
                    if self.inbox is not None:
                        self.inbox.active.set()
                    continue
                # Native app-server owns process sessions. A result does not
                # kill them or reject a legitimate background command.
                if self.turn_id == turn["id"]:
                    self.turn_id = None
                self.latest_submitted_turn = None
                return result

    async def close(self, *, force=False):
        self._thread_notifications_closed = True
        self._schedule_thread_notification_expiry()
        unowned = (
            self._thread_notification_failure or self.thread_ownership.close_error()
        )
        try:
            if force:
                await self.rpc.close(force=True)
            else:
                await self.rpc.close()
        finally:
            self.thread_ownership.clear()
        for event, failure in self.terminal_failures:
            context = self.failure_observer.failure(event, observation_closed=True)
            if context is None:
                context = {"ambiguous": True}
            if self.rpc.observed_failure:
                context["ambiguous"] = True
            failure.native_failure = context
        if unowned is not None:
            raise unowned


class CuaCodexAppServer(CuaCodex):
    NATIVE_TURN_PROTOCOL = None

    def __init__(
        self,
        *args,
        working_directory=None,
        config_directory=None,
        resume_session_id=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._working_directory = working_directory
        self._config_directory = config_directory
        self._resume_session_id = (
            str(UUID(resume_session_id)) if resume_session_id is not None else None
        )
        self.native_transport_root = session_root(
            hashlib.sha256(str(self.logs_dir).encode()).hexdigest()[:32]
        )
        self._native_transport = None

    async def setup(self, environment):
        await super().setup(environment)
        if not self._working_directory or not self._config_directory:
            raise ValueError("native Codex requires working and config directories")
        native = callable(getattr(environment, "open_native_process", None))
        commands = []
        if native:
            binary = "/usr/local/bin/codex"
            commands.append(
                shlex.quote(self.harness_profile.transport_python)
                + " -c "
                + shlex.quote(
                    "from websockets.sync.client import unix_connect; assert callable(unix_connect)"
                )
            )
            commands.append(
                "python3 -c "
                + shlex.quote(
                    "from pathlib import Path; p=Path('/usr/local/bin/codex'); assert p.exists()"
                )
            )
            if self._model_catalog_path is not None:
                commands.append(
                    native_write_command(
                        self._config_directory + "/model_catalog.json",
                        self._model_catalog_path.read_bytes(),
                    )
                )
        else:
            result = await self.exec_as_agent(environment, "command -v codex")
            binary = (result.stdout or "").strip()
            if result.return_code or not binary.startswith("/") or "\n" in binary:
                raise RuntimeError("the pinned Codex executable is unavailable")
            result = await self.exec_as_agent(
                environment,
                shlex.quote(self.harness_profile.transport_python)
                + " -c "
                + shlex.quote(
                    "from websockets.sync.client import unix_connect; assert callable(unix_connect)"
                ),
            )
            if result.return_code:
                raise RuntimeError(
                    "Codex local transport requires websockets.sync.client.unix_connect"
                )
            if self._model_catalog_path is not None:
                await environment.upload_file(
                    self._model_catalog_path,
                    self._config_directory + "/model_catalog.json",
                )
        cua_url = self._cua_server_url or (
            "http://localhost:" + str(getattr(environment, "_cua_port", 5000) or 5000)
        )
        config = self._build_config_toml(
            cua_url, catalog_path=self._config_directory + "/model_catalog.json"
        )
        credential = self._get_env(self.harness_profile.provider_env_key)
        if not credential:
            raise ValueError("native Codex requires its model credential")
        env: dict[str, str] = {
            "CODEX_HOME": self._config_directory,
            "NO_COLOR": "1",
            self.harness_profile.provider_env_key: credential,
        }
        launcher = self._config_directory + "/local_app_server.py"
        if native:
            commands.extend(
                [
                    native_write_command(
                        self._config_directory + "/config.toml", config.encode()
                    ),
                    native_write_command(
                        launcher,
                        Path(__file__).with_name("codex_local_server.py").read_bytes(),
                    ),
                ]
            )
        else:
            await self.exec_as_agent(
                environment,
                "mkdir -p "
                + shlex.quote(self._config_directory)
                + " && printf %s "
                + shlex.quote(config)
                + " > "
                + shlex.quote(self._config_directory + "/config.toml"),
                env=env,
            )
            launcher = self._config_directory + "/local_app_server.py"
            await environment.upload_file(
                Path(__file__).with_name("codex_local_server.py"), launcher
            )
        self._native_transport = RemoteStdioTransport(
            environment,
            argv=native_launch_argv(
                [self.harness_profile.transport_python, launcher, binary], commands
            )
            if native
            else [self.harness_profile.transport_python, launcher, binary],
            env=env,
            cwd=self._working_directory,
            root=self.native_transport_root,
        )
        await self._native_transport.prepare()

    async def run(self, instruction, environment, context):
        if self._native_transport is None:
            raise RuntimeError("native Codex setup was not completed")
        self._write_harness_manifest()
        session = CodexAppServerSession(
            self._native_transport,
            environment=environment,
            model=(getattr(self, "_visible_model", None) or self.model_name),
            provider=self.harness_profile.provider_name,
            cwd=self._working_directory,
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
            "native_harness": "codex-app-server",
            "native_session_id": self._native_result.session_id,
        }
