"""GUI and CLI frontends for a human-operated LifeWorld trial."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import secrets
import shlex
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aiohttp import web

from harbor.environments.base import BaseEnvironment
from harbor.manual.action_space import (
    ACTION_NAMES,
    ACTION_TOOL_DEFINITIONS,
    ActionResult,
    DesktopActionSpace,
)
from harbor.manual.outcome import ManualOutcome
from harbor.trial.agent_final_message import (
    AGENT_FINAL_MESSAGE_FILENAME,
    AgentFinalMessageDeliveryError,
    deliver_agent_final_message,
)
from harbor.manual.trajectory import ManualTrajectoryWriter
from harbor.manual.web_ui import MANUAL_UI_HTML
from harbor.models.trial.config import InteractionConfig

# Long waits use the session's overall budget. JSON transport heartbeats own
# connection liveness; a second fixed shell deadline must not cut them short.
_SLEEP_SHELL_TIMEOUT_SEC = 30 * 24 * 3600
# Matches `sleep` as a command, including after a pipeline or separator, so
# `cd x && sleep 1d` is recognised. Deliberately not a substring test: a file
# called sleep.txt is not a time advance.
_SLEEP_COMMAND_RE = re.compile(r"(?:^|[;&|]\s*|\s)sleep\s", re.IGNORECASE)


class ManualSession:
    """Run one controller-owned human interaction session."""

    _COOKIE_NAME = "lifeworld_manual_session"

    def __init__(
        self,
        *,
        cua: Any,
        environment: BaseEnvironment,
        shell_user: str | int,
        agent_dir: Path,
        session_dir: Path,
        session_id: str,
        instruction: str,
        config: InteractionConfig,
        logger: logging.Logger,
        requires_final_report: bool = False,
        app_interfaces: dict[str, tuple[str, ...]] | None = None,
    ):
        # Set from the resolved Run Plan: only a trial whose Task declares
        # `agent.final_message.explicit` needs the operator's closing report,
        # and demanding one otherwise would block an unscored rehearsal.
        self._requires_final_report = bool(requires_final_report)
        # Proactive messages the persona sent, in order, plus the ids already
        # shown so a redelivered message is not displayed twice.
        self._inbox: list[dict[str, Any]] = []
        self._delivered_user_messages: set[str] = set()
        self._actions = DesktopActionSpace(cua)
        self._environment = environment
        self._shell_user = shell_user
        self._agent_dir = agent_dir
        self._session_dir = session_dir
        self._session_id = session_id
        self._instruction = instruction
        self._config = config
        self._logger = logger
        self._app_interfaces = app_interfaces or {}
        interfaces = {mode for modes in self._app_interfaces.values() for mode in modes}
        self._interface = (
            ("mixed" if len(interfaces) > 1 else next(iter(interfaces)))
            if interfaces
            else config.interface
        )
        self._writer = ManualTrajectoryWriter(
            agent_dir=agent_dir,
            session_id=session_id,
            instruction=instruction,
            interface=self._interface,
            app_interfaces=self._app_interfaces,
        )
        self._finished = asyncio.Event()
        self._operation_lock = asyncio.Lock()
        self._token = secrets.token_urlsafe(32)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        # One session has one ending. Recording it here rather than inferring it
        # from how ``run()`` returned is what lets abandon and infra-fault stop
        # being indistinguishable from a cancelled agent.
        self._outcome: ManualOutcome | None = None
        self._last_activity_at = datetime.now(UTC)
        self._action_count = 0
        self._deadline: datetime | None = None
        self._frame_task: asyncio.Task[dict[str, Any]] | None = None
        self._frame_id = 0

    @property
    def outcome(self) -> ManualOutcome | None:
        """How this session ended, or ``None`` while it is still running."""
        return self._outcome

    @property
    def instruction(self) -> str:
        return self._instruction

    @property
    def deadline(self) -> datetime | None:
        """When this session's wall-clock budget runs out, if it has one.

        Set once ``run()`` starts rather than at construction, because the budget
        is spent while the operator works, not while the trial is provisioning.
        """
        return self._deadline

    async def perform_for_operator(
        self, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Run one desktop action on behalf of a remote operator.

        The public entry point for a gateway. It is the same implementation the
        local page uses -- deliberately, so a remote operator and a local one
        cannot diverge in what the action space allows.
        """
        return await self._perform(name, arguments)

    async def repaint_for_operator(self) -> dict[str, Any]:
        """Grab a frame for a live viewer. Not an action, and not recorded.

        A real computer's screen updates continuously, so an operator watching
        one expects the picture to follow their cursor rather than to appear once
        per tool call. That makes viewing a different thing from observing:

        - No observation delay. The four-second grace period is for an agent
          taking one considered look after acting; a human needs the frame now
          and can simply look again.
        - No trajectory step. A stream at one frame per second would bury the
          operator's actual actions under thousands of screenshot steps, and a
          human trace has to stay comparable to an agent's, where every recorded
          screenshot was a deliberate observation.
        - No operation lock. Repainting must never queue behind a slow action,
          or the screen freezes exactly when the operator most wants to see it.

        What the operator *did* is still recorded in full: clicks, keys, scrolls
        and shell commands all go through the recorded path. Only the passive
        watching is untracked, which is the same asymmetry a desktop recording
        already has.

        The frame comes at the desktop's own resolution rather than the action
        space's fixed 1280x720. Normalising is right for an agent, which is scored
        against that coordinate system; for a person it discards most of the pixels
        and makes text unreadable however far the picture is scaled up. Clicks are
        unaffected -- they are still expressed in the 1280x720 space.
        """
        self._require_open()
        # Concurrent viewers share one capture. Cancellation of one HTTP request
        # must not cancel the shared frame or launch another capture beside it.
        if self._frame_task is None or self._frame_task.done():
            self._frame_task = asyncio.create_task(self._capture_frame())
            self._frame_task.add_done_callback(
                lambda task: task.exception() if not task.cancelled() else None
            )
        return await asyncio.shield(self._frame_task)

    async def _capture_frame(self) -> dict[str, Any]:
        acknowledged = self._action_count
        started = time.perf_counter()
        result = await self._actions.capture_native_frame()
        self._require_open()
        self._frame_id += 1
        return {
            "session_id": self._session_id,
            "frame_id": self._frame_id,
            "acknowledged_action_seq": acknowledged,
            "timing_ms": {"capture": (time.perf_counter() - started) * 1000},
            "result": result.text,
            "image": result.image,
            "media_type": result.media_type,
            "step_count": self._step_count(),
        }

    async def run_shell_for_operator(self, command: str) -> dict[str, Any]:
        return await self._perform_shell(command)

    async def ask_user_for_operator(
        self, message: str, request_id: str
    ) -> dict[str, str]:
        """The operator's ordinary user conversation uses the shared Actor port."""
        self._require_open()
        if (
            not isinstance(message, str)
            or not message.strip()
            or not isinstance(request_id, str)
            or not request_id
        ):
            raise ValueError("a user message needs text and request identity")
        from harbor_cua.user_interaction import user_interaction

        with user_interaction(self._session_id, "operator:" + request_id):
            reply = await self._environment.answer_user_question(message)
        self._require_open()
        self._writer.record_action(
            action="AskUserQuestion",
            arguments={"question": message},
            result=ActionResult(reply),
        )
        self._record_activity()
        return {"reply": reply, "request_id": request_id}

    @property
    def last_activity_at(self) -> datetime:
        """When the operator last did something the controller accepted."""
        return self._last_activity_at

    @property
    def action_count(self) -> int:
        """How many operator actions were accepted. A count, never content."""
        return self._action_count

    def _record_outcome(self, outcome: ManualOutcome) -> ManualOutcome:
        """Fix this session's single ending, ignoring any later claim.

        First writer wins: if a lease expires at the same moment an operator
        presses submit, one of them is already the recorded truth and the other
        must not overwrite it. Silently keeping the first is correct here --
        raising would turn a benign race into a trial-level error.
        """
        if self._outcome is None:
            self._writer.mark_complete(outcome=outcome)
            self._outcome = outcome
        self._finished.set()
        return self._outcome

    def _require_open(self) -> None:
        """Refuse operator work once this session has an ending.

        The message names the ending, because "task is already complete" told an
        operator whose lease had just expired that they had succeeded.
        """
        if self._outcome is not None:
            raise RuntimeError(
                f"this session already ended ({self._outcome.kind.value}); "
                "no further operator action is accepted"
            )
        if self._writer.recording_failed:
            raise RuntimeError(
                "操作记录失败，执行结果待确认；请勿重试有副作用的操作，请联系研发检查轨迹日志。"
            )
        if self._writer.complete:
            raise RuntimeError("this session already ended; the trajectory is closed")

    def _record_activity(self) -> None:
        """Note that the operator acted. Counts and timing only, never content."""
        self._action_count += 1
        self._last_activity_at = datetime.now(UTC)

    def _shell_timeout_for(self, command: str) -> int:
        """Let ordinary sleep use the session budget while events settle.

        Transport heartbeats keep a long wait alive. The manual session owns
        the overall deadline; a separate six-minute shell limit must not report
        failure while the same sleep continues advancing the world.
        """
        configured = int(self._config.shell_timeout_sec)
        if _SLEEP_COMMAND_RE.search(command) is None:
            return configured
        return max(
            configured, int(self._config.timeout_sec or _SLEEP_SHELL_TIMEOUT_SEC)
        )

    async def run(self) -> None:
        timeout = self._config.timeout_sec
        if timeout is not None and timeout > 0:
            self._deadline = datetime.now(UTC) + timedelta(seconds=timeout)
        try:
            async with asyncio.TaskGroup() as group:
                inbox = None
                if callable(getattr(self._environment, "pending_user_messages", None)):
                    from uuid import NAMESPACE_URL, uuid5
                    from harbor_cua.native_user_input import NativeUserInput

                    async def submit(text, identity):
                        accepted = await self.deliver_user_message(
                            {"message_id": identity, "text": text}
                        )
                        if not accepted:
                            raise RuntimeError(
                                "manual input closed before accepting a user message"
                            )
                        assert inbox is not None
                        inbox.observe_echo(identity, text)

                    inbox = NativeUserInput(
                        environment=self._environment,
                        session_id=self._session_id,
                        submit=submit,
                        path=self._agent_dir / "native-user-delivery.jsonl",
                        native_message_id_factory=lambda identity: str(
                            uuid5(NAMESPACE_URL, self._session_id + "\0" + identity)
                        ),
                    )
                    inbox.active.set()
                    group.create_task(inbox.run())
                try:
                    if self._config.interface == "cli":
                        await self._run_cli()
                    else:
                        await self._run_gui()
                finally:
                    if inbox is not None:
                        inbox.close()
        finally:
            self._writer.close()

    async def _run_cli(self) -> None:
        print(self._command_help_text())
        await self._perform("screenshot", {})
        while not self._finished.is_set():
            raw = await self._read_cli_line("manual> ")
            if raw == "":
                raise RuntimeError("manual CLI input closed before task completion")
            try:
                response = await self._execute_command_line(raw)
                if response["kind"] == "noop":
                    continue
                print(response["result"])
                if response.get("image_path"):
                    print(f"Screenshot: {self._agent_dir / response['image_path']}")
                if response["complete"]:
                    break
            except (TypeError, ValueError, RuntimeError, json.JSONDecodeError) as error:
                print(f"Error: {error}")

    async def _execute_command_line(self, raw: str) -> dict[str, Any]:
        if not isinstance(raw, str):
            raise TypeError("command must be a string")
        stripped = raw.strip()
        if not stripped:
            return {
                "kind": "noop",
                "command": "",
                "result": "",
                "complete": False,
                "step_count": self._step_count(),
            }

        command, _, raw_arguments = stripped.partition(" ")
        if command == "help":
            if raw_arguments.strip():
                raise ValueError("help does not accept arguments")
            return {
                "kind": "help",
                "command": stripped,
                "result": self._command_help_text(),
                "complete": False,
                "step_count": self._step_count(),
            }
        if command == "mark_task_complete":
            # The closing report is the argument, when one is required: the
            # operator's counterpart to an agent's terminal message.
            report = raw_arguments.strip()
            if report and not self._requires_final_report:
                raise ValueError("mark_task_complete does not accept arguments")
            outcome = await self.mark_complete(report)
            return {
                "kind": "complete",
                "command": stripped,
                "result": "Task marked complete.",
                "complete": True,
                "outcome": outcome.as_dict(),
                "step_count": self._step_count(),
            }
        if command in {"abandon_task", "report_infrastructure_fault"}:
            # The reason is the whole point of these two commands, so it is a
            # required argument rather than an optional flag.
            reason = raw_arguments.strip()
            if not reason:
                raise ValueError(f"{command} requires a reason argument")
            outcome = await (
                self.abandon(reason)
                if command == "abandon_task"
                else self.report_infra_fault(reason)
            )
            return {
                "kind": "complete",
                "command": stripped,
                "result": f"Session ended: {outcome.kind.value}.",
                "complete": True,
                "outcome": outcome.as_dict(),
                "step_count": self._step_count(),
            }
        if command not in ACTION_NAMES:
            raise ValueError(
                f"Unknown action: {command}. Type help for the action list."
            )

        arguments = json.loads(raw_arguments) if raw_arguments.strip() else {}
        response = await self._perform(command, arguments)
        return {
            **response,
            "kind": "action",
            "command": stripped,
            "complete": False,
        }

    @staticmethod
    def _command_help_text() -> str:
        return "\n".join(
            (
                "Manual LifeWorld action syntax: <action> <JSON object>",
                "Actions: " + ", ".join(ACTION_NAMES),
                "Submit:  mark_task_complete",
                "Give up: abandon_task <reason>",
                "Blocked: report_infrastructure_fault <detail>",
                'Example: click {"coordinate":[640,360],"button":"left"}',
                'Example: type {"text":"hello"}',
            )
        )

    @staticmethod
    async def _read_cli_line(prompt: str) -> str:
        """Read stdin without leaving a blocked worker thread after cancellation."""
        print(prompt, end="", flush=True)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        descriptor = sys.stdin.fileno()

        def ready() -> None:
            if future.done():
                return
            try:
                future.set_result(sys.stdin.readline())
            except Exception as error:  # noqa: BLE001
                future.set_exception(error)

        try:
            loop.add_reader(descriptor, ready)
        except (AttributeError, NotImplementedError) as error:
            raise RuntimeError(
                "manual CLI requires an event loop with asynchronous stdin support"
            ) from error
        try:
            return await future
        finally:
            loop.remove_reader(descriptor)

    async def _run_gui(self) -> None:
        app = web.Application(client_max_size=128 * 1024)
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/api/state", self._handle_state)
        app.router.add_post("/api/action", self._handle_action)
        app.router.add_post("/api/shell", self._handle_shell)
        app.router.add_post("/api/user-message", self._handle_user_message)
        app.router.add_post("/api/screenshot", self._handle_screenshot)
        app.router.add_post("/api/finish", self._handle_finish)
        app.router.add_post("/api/abandon", self._handle_abandon)
        app.router.add_post("/api/infra-fault", self._handle_infra_fault)
        app.router.add_post("/api/heartbeat", self._handle_heartbeat)
        app.on_response_prepare.append(self._secure_headers)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner,
            host=self._config.bind_host,
            port=self._config.port,
        )
        await self._site.start()
        port = self._bound_port()
        operator_url = self._operator_url(port)
        ssh_tunnel_command = self._ssh_tunnel_command(port)
        local_operator_url = (
            self._local_operator_url(port) if ssh_tunnel_command is not None else None
        )
        self._write_session_file(
            operator_url,
            port,
            ssh_tunnel_command=ssh_tunnel_command,
            local_operator_url=local_operator_url,
        )
        self._logger.info("Manual LifeWorld session: %s", operator_url)
        print(f"Manual LifeWorld session: {operator_url}")
        if ssh_tunnel_command is not None and local_operator_url is not None:
            print("SSH tunnel (run on your local computer and keep it open):")
            print(f"  {ssh_tunnel_command}")
            print("Local operator URL (open after the tunnel connects):")
            print(f"  {local_operator_url}")
        try:
            await self._finished.wait()
        finally:
            if self._runner is not None:
                await self._runner.cleanup()
                self._runner = None
                self._site = None

    async def _perform(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in ACTION_NAMES:
            raise ValueError(f"unknown desktop action: {name}")
        if not isinstance(arguments, dict):
            raise TypeError("action arguments must be a JSON object")
        queued = time.perf_counter()
        async with self._operation_lock:
            self._require_open()
            started = time.perf_counter()
            queue_ms = (started - queued) * 1000
            delay_ms = 0.0
            action_started = time.perf_counter()
            try:
                result = await self._actions.execute(name, arguments)
            except Exception as error:
                failed = ActionResult(f"{type(error).__name__}: {error}")
                self._writer.record_action(
                    action=name,
                    arguments=arguments,
                    result=failed,
                    failed=True,
                )
                raise
            action_ms = (time.perf_counter() - action_started) * 1000
            persist_started = time.perf_counter()
            image_path = self._writer.record_action(
                action=name,
                arguments=arguments,
                result=result,
            )
            self._record_activity()
            persist_ms = (time.perf_counter() - persist_started) * 1000
            self._logger.info(
                "manual action latency name=%s delay_ms=%.1f cua_ms=%.1f "
                "persist_ms=%.1f total_ms=%.1f",
                name,
                delay_ms,
                action_ms,
                persist_ms,
                (time.perf_counter() - started) * 1000,
            )
            return {
                "session_id": self._session_id,
                "acknowledged_action_seq": self._action_count,
                "timing_ms": {
                    "queue": queue_ms,
                    "execution": action_ms,
                    "persistence": persist_ms,
                    "delay": delay_ms,
                },
                "result": result.text,
                "image": result.image,
                "media_type": result.media_type,
                "image_path": image_path,
                "structured_content": result.structured_content,
                "step_count": self._step_count(),
            }

    async def deliver_user_message(
        self, message: dict[str, Any], environment: Any = None
    ) -> bool:
        """Show the operator one message the persona sent unprompted.

        Acceptance follows the durable native console record. It means this
        console accepted the input, not that the operator read or understood it.
        """
        del environment
        text = str(message.get("text", "")).strip()
        message_id = str(message.get("message_id") or "")
        if not text or not message_id:
            raise ValueError("a live user message requires text and message_id")
        if message_id in self._delivered_user_messages:
            return True
        if self._outcome is not None or self._writer.complete:
            return False
        # This block contains no await, so it is atomic on the session loop.
        # Delivery must not wait behind a long shell command's operation lock.
        self._inbox.append(
            {
                "message_id": message_id,
                "text": text,
                "at": datetime.now(UTC).isoformat(),
            }
        )
        self._writer.record_user_message(text=text, message_id=message_id)
        self._delivered_user_messages.add(message_id)
        self._logger.info("delivered proactive user message %s to operator", message_id)
        return True

    def inbox(self) -> list[dict[str, Any]]:
        """Everything the persona has said to the operator, oldest first."""
        return [dict(row) for row in self._inbox]

    async def mark_complete(self, report: str = "") -> ManualOutcome:
        """The operator claims the task is done. The only scoreable ending.

        The closing report is the operator's counterpart to an agent's terminal
        message: the one channel a verifier reads for what was accomplished. A
        task whose evaluation grounds a judge on that text cannot be scored
        without it, so a run that declares the capability must deliver one.
        """
        async with self._operation_lock:
            if self._requires_final_report:
                text = report.strip()
                if not text:
                    raise ValueError(
                        "提交前请填写完成说明：最终状态、实际花费，以及还需要用户知道的事"
                    )
                try:
                    deliver_agent_final_message(
                        self._agent_dir / AGENT_FINAL_MESSAGE_FILENAME, text
                    )
                except AgentFinalMessageDeliveryError as error:
                    raise ValueError(str(error)) from error
            return self._record_outcome(ManualOutcome.submitted())

    async def abandon(self, reason: str) -> ManualOutcome:
        """The operator hands the task back without claiming a result."""
        outcome = ManualOutcome.abandoned(reason)
        async with self._operation_lock:
            self._logger.info(
                "manual session abandoned by the operator: %s", outcome.reason
            )
            return self._record_outcome(outcome)

    async def report_infra_fault(self, detail: str) -> ManualOutcome:
        """The operator reports that the environment, not the task, blocked them."""
        outcome = ManualOutcome.infra_fault(detail)
        async with self._operation_lock:
            self._logger.warning(
                "manual session reported an infrastructure fault: %s", outcome.reason
            )
            return self._record_outcome(outcome)

    def expire(self, reason: str | None = None) -> ManualOutcome:
        """End the session because its lease ran out.

        Synchronous and lock-free on purpose: this is called from a lease
        watchdog which must be able to stop a session that is currently blocked
        inside a long desktop action holding the operation lock. Waiting for
        that lock is exactly how a stuck session outlives its lease.
        """
        return self._record_outcome(ManualOutcome.expired(reason))

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        if self._authorized(request):
            return web.Response(text=MANUAL_UI_HTML, content_type="text/html")
        token = request.query.get("token")
        if token and hmac.compare_digest(token, self._token):
            response = web.HTTPFound("/")
            response.set_cookie(
                self._COOKIE_NAME,
                self._token,
                httponly=True,
                secure=self._config.cookie_secure,
                samesite="Strict",
                max_age=24 * 60 * 60,
            )
            raise response
        raise web.HTTPUnauthorized(text="Invalid or missing manual session token")

    async def _handle_state(self, request: web.Request) -> web.Response:
        self._require_authorized(request)
        return web.json_response(
            {
                "session_id": self._session_id,
                "instruction": self._instruction,
                "actions": list(ACTION_NAMES),
                "tool_definitions": ACTION_TOOL_DEFINITIONS,
                "command_help": self._command_help_text(),
                "inbox": self.inbox(),
                "shell_working_directory": self._config.shell_working_directory,
                "shell_user": str(self._shell_user),
                "complete": self._writer.complete,
                "step_count": self._step_count(),
            }
        )

    async def _handle_action(self, request: web.Request) -> web.Response:
        self._require_authorized(request)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise TypeError("request body must be a JSON object")
            name = payload.get("name")
            arguments = payload.get("arguments", {})
            if not isinstance(name, str):
                raise TypeError("name must be a string")
            result = await self._perform(name, arguments)
            result.pop("image", None)
            return web.json_response(result)
        except (TypeError, ValueError, RuntimeError, json.JSONDecodeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _handle_shell(self, request: web.Request) -> web.Response:
        self._require_authorized(request)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise TypeError("request body must be a JSON object")
            command = payload.get("command")
            if not isinstance(command, str):
                raise TypeError("command must be a string")
            result = await self._perform_shell(command)
            return web.json_response(result)
        except (TypeError, ValueError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _handle_user_message(self, request: web.Request) -> web.Response:
        self._require_authorized(request)
        try:
            payload = await request.json()
            if not isinstance(payload, dict) or set(payload) != {
                "message",
                "request_id",
            }:
                raise ValueError("user message requires message and request_id")
            return web.json_response(
                await self.ask_user_for_operator(
                    payload["message"], payload["request_id"]
                )
            )
        except (TypeError, ValueError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _perform_shell(self, command: str) -> dict[str, Any]:
        if not command.strip():
            raise ValueError("shell command must not be empty")
        if len(command) > 65536:
            raise ValueError("shell command is too long")
        queued = time.perf_counter()
        async with self._operation_lock:
            self._require_open()
            started = time.perf_counter()
            started_at = datetime.now(UTC).isoformat()
            try:
                result = await self._environment.exec(
                    command,
                    cwd=self._config.shell_working_directory,
                    timeout_sec=self._shell_timeout_for(command),
                    user=self._shell_user,
                )
            except Exception as error:
                text = f"{type(error).__name__}: {error}"
                self._writer.record_shell(
                    command=command,
                    started_at=started_at,
                    working_directory=self._config.shell_working_directory,
                    stdout="",
                    stderr=text,
                    return_code=-1,
                    failed=True,
                )
                raise RuntimeError(text) from error
            execution_ms = (time.perf_counter() - started) * 1000
            stdout = result.stdout or ""
            stderr = result.stderr or ""
            limit = 200_000
            if len(stdout) > limit:
                stdout = stdout[:limit] + "\n[stdout truncated by manual console]\n"
            if len(stderr) > limit:
                stderr = stderr[:limit] + "\n[stderr truncated by manual console]\n"
            persist_started = time.perf_counter()
            self._writer.record_shell(
                command=command,
                started_at=started_at,
                working_directory=self._config.shell_working_directory,
                stdout=stdout,
                stderr=stderr,
                return_code=result.return_code,
                failed=result.return_code != 0,
            )
            self._record_activity()
            return {
                "session_id": self._session_id,
                "acknowledged_action_seq": self._action_count,
                "timing_ms": {
                    "queue": (started - queued) * 1000,
                    "execution": execution_ms,
                    "persistence": (time.perf_counter() - persist_started) * 1000,
                },
                "stdout": stdout,
                "stderr": stderr,
                "return_code": result.return_code,
                "working_directory": self._config.shell_working_directory,
                "step_count": self._step_count(),
            }

    async def _handle_screenshot(self, request: web.Request) -> web.Response:
        self._require_authorized(request)
        try:
            result = await self.repaint_for_operator()
            return web.Response(
                body=result["image"],
                content_type=result["media_type"] or "image/png",
                headers={
                    "X-Trajectory-Steps": str(result["step_count"]),
                    "X-Frame-Id": str(result["frame_id"]),
                    "X-Action-Sequence": str(result["acknowledged_action_seq"]),
                    "Cache-Control": "no-store",
                },
            )
        except (TypeError, ValueError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _handle_finish(self, request: web.Request) -> web.Response:
        self._require_authorized(request)
        try:
            # A rehearsal that nothing will score needs no report, so the body is
            # optional here and `mark_complete` decides whether one is required.
            report = await self._read_optional_text(request, field="report")
            outcome = await self.mark_complete(report)
        except (TypeError, ValueError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        return web.json_response(
            {
                "complete": True,
                "outcome": outcome.as_dict(),
                "step_count": self._step_count(),
            }
        )

    async def _handle_abandon(self, request: web.Request) -> web.Response:
        self._require_authorized(request)
        try:
            reason = await self._read_reason(request, field="reason")
            outcome = await self.abandon(reason)
        except (TypeError, ValueError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        return web.json_response(
            {
                "complete": True,
                "outcome": outcome.as_dict(),
                "step_count": self._step_count(),
            }
        )

    async def _handle_infra_fault(self, request: web.Request) -> web.Response:
        self._require_authorized(request)
        try:
            detail = await self._read_reason(request, field="detail")
            outcome = await self.report_infra_fault(detail)
        except (TypeError, ValueError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        return web.json_response(
            {
                "complete": True,
                "outcome": outcome.as_dict(),
                "step_count": self._step_count(),
            }
        )

    async def _handle_heartbeat(self, request: web.Request) -> web.Response:
        """Report liveness. Deliberately does not touch the world.

        The operator's page polls this so a control plane can tell "still
        working" from "walked away" without inferring it from desktop actions --
        an operator reading a long document is active but takes no actions.
        """
        self._require_authorized(request)
        return web.json_response(
            {
                "session_id": self._session_id,
                "complete": self._outcome is not None,
                "outcome": (
                    self._outcome.as_dict() if self._outcome is not None else None
                ),
                "action_count": self._action_count,
                "last_activity_at": self._last_activity_at.isoformat().replace(
                    "+00:00", "Z"
                ),
                "step_count": self._step_count(),
            }
        )

    @staticmethod
    async def _read_optional_text(request: web.Request, *, field: str) -> str:
        """Read one optional text field, tolerating an absent body entirely."""
        if not request.can_read_body:
            return ""
        try:
            payload = await request.json()
        except ValueError:
            return ""
        if not isinstance(payload, dict):
            raise TypeError("request body must be a JSON object")
        value = payload.get(field)
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        return value

    @staticmethod
    async def _read_reason(request: web.Request, *, field: str) -> str:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise TypeError("request body must be a JSON object")
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be a non-empty string")
        return value

    def _authorized(self, request: web.Request) -> bool:
        token = request.cookies.get(self._COOKIE_NAME)
        return bool(token and hmac.compare_digest(token, self._token))

    def _require_authorized(self, request: web.Request) -> None:
        if not self._authorized(request):
            raise web.HTTPUnauthorized(text="Manual session authentication required")

    async def _secure_headers(
        self,
        _request: web.Request,
        response: web.StreamResponse,
    ) -> None:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; style-src 'unsafe-inline'; "
            "script-src 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'"
        )

    def _bound_port(self) -> int:
        server = getattr(self._site, "_server", None)
        if server is None:
            raise RuntimeError("manual GUI server has no bound socket")
        sockets = getattr(server, "sockets", None)
        if not sockets:
            raise RuntimeError("manual GUI server has no bound socket")
        return int(sockets[0].getsockname()[1])

    def _operator_url(self, port: int) -> str:
        if self._config.public_url:
            base = self._config.public_url.format(port=port).rstrip("/")
        else:
            host = (
                "127.0.0.1"
                if self._config.bind_host in {"0.0.0.0", "::"}
                else self._config.bind_host
            )
            base = f"http://{host}:{port}"
        return f"{base}/?token={self._token}"

    def _ssh_tunnel_command(self, port: int) -> str | None:
        if self._config.ssh_target is None:
            return None
        return (
            "ssh -N -o ExitOnForwardFailure=yes "
            f"-L {port}:127.0.0.1:{port} {shlex.quote(self._config.ssh_target)}"
        )

    def _local_operator_url(self, port: int) -> str:
        return f"http://localhost:{port}/?token={self._token}"

    def _write_session_file(
        self,
        operator_url: str,
        port: int,
        *,
        ssh_tunnel_command: str | None,
        local_operator_url: str | None,
    ) -> None:
        self._session_dir.mkdir(parents=True, exist_ok=True)
        path = self._session_dir / "session.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "session_id": self._session_id,
                    "interface": self._interface,
                    "app_interfaces": self._app_interfaces,
                    "console_interface": "gui",
                    "bind_host": self._config.bind_host,
                    "port": port,
                    "operator_url": operator_url,
                    "ssh_tunnel_command": ssh_tunnel_command,
                    "local_operator_url": local_operator_url,
                    "trajectory": str(self._writer.path),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        temporary.chmod(0o600)
        temporary.replace(path)

    def _step_count(self) -> int:
        return self._writer.step_count
