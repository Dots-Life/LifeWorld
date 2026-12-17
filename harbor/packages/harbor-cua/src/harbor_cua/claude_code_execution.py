"""Shared Claude execution semantics for CUA agents with or without a profile."""

from __future__ import annotations

import json
import os
import shlex
from typing import Any

from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.agents.installed.claude_code import (
    DEFAULT_MODEL_REFUSAL_PATTERNS,
    ClaudeCode,
)
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext


class CuaClaudeCodeExecution(ClaudeCode):
    """Retain CUA scoring, endpoint detection and memory without imposing tools."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if kwargs.get("refusal_patterns") is None:
            kwargs["refusal_patterns"] = os.environ.get(
                "HARBOR_MODEL_REFUSAL_PATTERNS", DEFAULT_MODEL_REFUSAL_PATTERNS
            )
        super().__init__(*args, **kwargs)

    @staticmethod
    def _claude_path_shell_prefix() -> str:
        # CUA images historically use a user-local CLI even when their default
        # agent account is root. Preserve that precedence within CUA only.
        return 'PREFIX="$HOME/.local"; export PATH="$PREFIX/bin:$PATH"; '

    def _task_memory_destination(self, claude_config_dir: str) -> str:
        return f"{claude_config_dir}/CLAUDE.md"

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        # A later user turn or benchmark phase can finish normally after an
        # earlier budget stop. This field describes the current invocation;
        # earlier events remain available in the archived phase transcripts.
        if context.metadata and "cua_terminal_reason" in context.metadata:
            metadata = dict(context.metadata)
            metadata.pop("cua_terminal_reason")
            context.metadata = metadata or None
        await super().run(instruction, environment, context)

    def _claude_output_redirect(self, path: str) -> str:
        # One append-only native stream spans every resumable user turn. The
        # per-turn log remains the shared loop's final-result and archive input.
        return f"2>&1 | tee -a /logs/agent/cua-episode.jsonl > {shlex.quote(path)}"

    async def _exec_claude_command(
        self,
        environment: BaseEnvironment,
        *,
        command: str,
        context: AgentContext,
        env: dict[str, str],
        cwd: str | None,
    ) -> None:
        # Setup and prompt-upload failures are outside this classification scope.
        # Clear any previous invocation's log before entering the catch, so a
        # failed launch/redirection cannot reuse an old max-turns result either.
        await self.exec_as_root(
            environment, command="rm -f -- " + shlex.quote(self.agent_log_path)
        )
        try:
            await super()._exec_claude_command(
                environment,
                command="set -o pipefail; " + command,
                context=context,
                env=env,
                cwd=cwd,
            )
        except NonZeroAgentExitCodeError as error:
            try:
                event = await self._final_result_event(environment)
            except Exception:  # noqa: BLE001 - preserve the primary agent failure
                raise error
            # Only the final event can authorize treating a nonzero exit as a
            # completed attempt. An earlier result must not hide a later failure.
            if event.get("terminal_reason") != "api_error" and (
                event.get("terminal_reason") in {"max_turns", "max_turn"}
                or event.get("subtype") in {"error_max_turns", "max_turns"}
            ):
                # exception_info would make existing RL collectors discard the
                # attempt. AgentContext is persisted beside the verifier reward.
                context.metadata = {
                    **(context.metadata or {}),
                    "cua_terminal_reason": "max_turns",
                }
                return
            self._raise_terminal_failure(event, error)

    def _raise_terminal_failure(
        self, event: dict[str, object], error: NonZeroAgentExitCodeError
    ) -> None:
        raise error

    async def _final_result_event(
        self, environment: BaseEnvironment
    ) -> dict[str, object]:
        agent_log_path = self.agent_log_path
        result_event_path = "/logs/agent/.harbor-last-result.json"
        extractor = f"""python3 - <<'PY'
import json
from pathlib import Path

source = Path({agent_log_path!r})
target = Path({result_event_path!r})
with source.open("rb") as stream:
    stream.seek(0, 2)
    stream.seek(max(0, stream.tell() - 1048576))
    tail = stream.read().decode("utf-8", errors="replace")
for line in reversed(tail.splitlines()):
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        continue
    if isinstance(event, dict) and event.get("type") == "result":
        target.write_text(json.dumps(event), encoding="utf-8")
        raise SystemExit(0)
raise SystemExit(3)
PY"""
        result = await environment.exec(extractor, user="root", timeout_sec=30)
        if result.return_code != 0:
            raise RuntimeError("Unable to read the Claude Code result stream")
        local_result = self.logs_dir / ".harbor-last-result.json"
        try:
            await environment.download_file(result_event_path, local_result)
            event = json.loads(local_result.read_text(encoding="utf-8"))
        finally:
            local_result.unlink(missing_ok=True)
            await environment.exec(
                f"rm -f {result_event_path}", user="root", timeout_sec=10
            )
        if not isinstance(event, dict) or event.get("type") != "result":
            raise RuntimeError("Claude Code result stream has no result event")
        return event
