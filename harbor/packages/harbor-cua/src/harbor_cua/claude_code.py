"""Profile-driven Claude Code harness for computer-use benchmarks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID

from harbor.agents.installed.base import (
    AgentAPIError,
    CliFlag,
    NonZeroAgentExitCodeError,
)
from harbor.agents.installed.claude_code import ClaudeCode
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.trajectories import FinalMetrics, Trajectory
from harbor_cua.claude_code_execution import CuaClaudeCodeExecution
from harbor_cua.user_interaction import user_interaction
from harbor_cua.harness_profile import (
    ClaudeHarnessProfile,
    HarnessToolPolicy,
    load_harness_profile,
)


@dataclass(frozen=True)
class AskUser:
    """Send a nonterminal question to the benchmark's user simulator."""

    question: str


@dataclass(frozen=True)
class RemindAgent:
    """Resume Claude with a protocol reminder without asking the simulator."""

    prompt: str


class CuaClaudeCode(CuaClaudeCodeExecution):
    """Claude Code whose benchmark policy is supplied by a pinned profile."""

    DEFAULT_HARNESS_PROFILE_IMPORT_PATH: ClassVar[str | None] = None
    CLI_FLAGS: ClassVar[list[CliFlag]] = [
        *ClaudeCode.CLI_FLAGS,
        CliFlag("mcp_config", cli="--mcp-config", type="str"),
        CliFlag("strict_mcp_config", cli="--strict-mcp-config", type="bool"),
        CliFlag("resume", cli="--resume", type="str"),
    ]
    _PINNED_FLAG_NAMES = (
        "tools",
        "allowed_tools",
        "append_system_prompt",
        "settings",
        "mcp_config",
        "strict_mcp_config",
        "resume",
    )

    def __init__(
        self,
        *args: Any,
        harness_profile_import_path: str | None = None,
        harness_profile_revision: str | None = None,
        disallowed_tools_override: Iterable[str] | str | None = None,
        extra_disallowed_tools: Iterable[str] | str = (),
        **kwargs: Any,
    ) -> None:
        import_path = (
            harness_profile_import_path or self.DEFAULT_HARNESS_PROFILE_IMPORT_PATH
        )
        if not import_path:
            raise ValueError("harness_profile_import_path is required")

        self.harness_profile: ClaudeHarnessProfile = load_harness_profile(import_path)
        known_profile_flags = {flag.kwarg for flag in self.CLI_FLAGS}
        unknown_profile_flags = sorted(
            set(self.harness_profile.cli_flag_defaults) - known_profile_flags
        )
        if unknown_profile_flags:
            raise ValueError(
                "Harness profile declares unsupported Claude CLI flag(s): "
                + ", ".join(unknown_profile_flags)
            )
        actual_revision = self.harness_profile.revision()
        if (
            harness_profile_revision is not None
            and harness_profile_revision != actual_revision
        ):
            raise ValueError(
                "harness_profile_revision does not match the selected profile"
            )
        self._requested_harness_profile_revision = harness_profile_revision

        if kwargs.pop("tool_policy", None) is not None:
            raise ValueError(
                "A CUA harness derives its tool surface from the profile; "
                "do not set tool_policy"
            )
        for name in self._PINNED_FLAG_NAMES:
            if kwargs.pop(name, None) is not None:
                raise ValueError(f"{name} cannot override a pinned CUA harness profile")

        reasoning_effort = kwargs.pop("reasoning_effort", None)
        if reasoning_effort not in {None, "low", "medium", "high", "xhigh", "max"}:
            raise ValueError(
                f"Unsupported Claude Code reasoning_effort: {reasoning_effort!r}"
            )

        configured_denied = kwargs.pop("disallowed_tools", ()) or ()
        if isinstance(configured_denied, str):
            configured_denied = (configured_denied,)
        if isinstance(disallowed_tools_override, str):
            disallowed_tools_override = (disallowed_tools_override,)
        self._disallowed_tools_override = (
            None
            if disallowed_tools_override is None
            else tuple(dict.fromkeys(disallowed_tools_override))
        )
        if isinstance(extra_disallowed_tools, str):
            extra_disallowed_tools = (extra_disallowed_tools,)
        self._extra_disallowed_tools = tuple(
            dict.fromkeys((*configured_denied, *extra_disallowed_tools))
        )

        requested_version = str(kwargs.pop("version", self.harness_profile.cli_version))
        if requested_version != self.harness_profile.cli_version:
            raise ValueError(
                "Claude Code version is fixed by the harness profile: "
                f"{requested_version} != {self.harness_profile.cli_version}"
            )

        local_skills = self.harness_profile.local_skills_dir
        if local_skills is not None and not (
            local_skills.is_dir() and any(local_skills.iterdir())
        ):
            local_skills = None
        pinned: dict[str, Any] = {
            "prompt_template_path": self.harness_profile.prompt_template_path,
            "claude_md_path": self.harness_profile.claude_md_path,
            "local_skills_dir": local_skills,
            "inherit_image_skills": self.harness_profile.inherit_image_skills,
        }
        if self.harness_profile.working_directory is not None:
            pinned["working_directory"] = self.harness_profile.working_directory
        for name, expected in pinned.items():
            if name not in kwargs:
                continue
            configured = kwargs.pop(name)
            if name.endswith(("_path", "_dir")):
                configured = Path(configured) if configured is not None else None
            if configured != expected:
                raise ValueError(f"{name} cannot override a pinned CUA harness profile")

        configured_env = dict(kwargs.pop("extra_env", {}) or {})
        for name, value in self.harness_profile.extra_env.items():
            if name in configured_env and str(configured_env[name]) != str(value):
                raise ValueError(
                    f"extra_env[{name!r}] cannot override a pinned harness value"
                )
            configured_env[name] = str(value)

        super().__init__(
            *args,
            version=requested_version,
            extra_env=configured_env,
            **pinned,
            **kwargs,
        )
        if reasoning_effort is not None:
            # Core 0.5.0 validates only low/medium/high before resolving flags.
            # The pinned CLI supports xhigh/max, so add the validated value to
            # both stores consumed by the final CLI builder.
            self._flag_kwargs["reasoning_effort"] = reasoning_effort
            self._resolved_flags["reasoning_effort"] = reasoning_effort

        self._harness_profile_import_path = import_path
        self._harness_profile_revision = actual_revision
        self._multiphase_archived_phase_count: int | None = None
        self._user_turn_sequence = 0
        self._profile_runtime_ready = False
        self.harness_profile.validate_mcp_servers(self.mcp_servers)

    async def setup(self, environment: BaseEnvironment) -> None:
        password_getter = getattr(environment, "agent_sudo_password", None)
        if callable(password_getter):
            password = password_getter()
            if not isinstance(password, str) or not password:
                raise ValueError("CUA agent sudo password must be a non-empty string")
            if "\x00" in password or "\n" in password or "\r" in password:
                raise ValueError("CUA agent sudo password contains an unsafe character")
            self._extra_env["CUA_SUDO_PASSWORD"] = password
        await super().setup(environment)
        await self.harness_profile.setup_hook(environment)
        self._profile_runtime_ready = True
        self._write_profile_artifact_manifests()

    def _effective_tool_policy(self) -> HarnessToolPolicy:
        policy = self.harness_profile.resolve_tool_policy(
            frozenset(server.name for server in self.mcp_servers)
        )
        base_disallowed = (
            policy.disallowed_tools
            if self._disallowed_tools_override is None
            else self._disallowed_tools_override
        )
        disallowed = tuple(
            dict.fromkeys((*base_disallowed, *self._extra_disallowed_tools))
        )
        denied = set(disallowed)
        return HarnessToolPolicy(
            allowed_tools=(
                tuple(tool for tool in policy.allowed_tools if tool not in denied)
                if policy.allowed_tools is not None
                else None
            ),
            disallowed_tools=disallowed,
            tools=(
                tuple(tool for tool in policy.tools if tool not in denied)
                if policy.tools is not None
                else None
            ),
            append_system_prompt=policy.append_system_prompt,
            settings=policy.settings,
        )

    def lazy_flag_defaults(self) -> dict[str, Any]:
        flags = {
            **self.harness_profile.cli_flag_defaults,
            **self._effective_tool_policy().as_flag_kwargs(),
        }
        explicit = set(self._flag_kwargs)
        for group in self._COUPLED_FLAG_GROUPS:
            if group & explicit:
                for name in group:
                    flags.pop(name, None)
        if "disallowed_tools" in explicit:
            flags.pop("disallowed_tools", None)
        return flags

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        # Direct embedders predating Harbor's setup lifecycle may call run()
        # themselves. Production Trials execute this hook in setup(), where its
        # timeout and failure classification belong.
        if not self._profile_runtime_ready:
            await self.harness_profile.setup_hook(environment)
            self._profile_runtime_ready = True
            self._write_profile_artifact_manifests()
        self._write_harness_manifest()
        if not self.harness_profile.supports_multiphase:
            await self._run_agent_conversation(
                instruction, environment, context, phase_number=1
            )
            return

        phase_count_getter = getattr(environment, "agent_phase_count", None)
        phase_count = phase_count_getter() if callable(phase_count_getter) else 1
        if isinstance(phase_count, bool) or not isinstance(phase_count, int):
            raise TypeError(f"Invalid CUA agent phase count: {phase_count!r}")
        if phase_count < 1:
            raise ValueError(f"Invalid CUA agent phase count: {phase_count}")
        if phase_count == 1:
            await self._run_agent_conversation(
                instruction, environment, context, phase_number=1
            )
            return

        advance = getattr(environment, "advance_agent_phase", None)
        finalize = getattr(environment, "finalize_agent_phases", None)
        if not callable(advance) or not callable(finalize):
            raise TypeError(
                "A multi-phase CUA task requires advance_agent_phase() and "
                "finalize_agent_phases()"
            )

        self._multiphase_archived_phase_count = 0
        current_instruction = instruction
        for phase_number in range(1, phase_count + 1):
            try:
                await self._run_agent_conversation(
                    current_instruction,
                    environment,
                    context,
                    phase_number=phase_number,
                )
            except NonZeroAgentExitCodeError:
                await self._finish_interrupted_phase(environment, advance, phase_number)
                raise
            except asyncio.CancelledError:
                await self._finish_interrupted_phase(environment, advance, phase_number)
                raise

            advance_task = asyncio.create_task(advance(stop_after_current=False))
            archive_task: asyncio.Task[None] | None = None
            try:
                next_instruction = await asyncio.shield(advance_task)
                archive_task = asyncio.create_task(
                    self._archive_phase_agent_artifacts(environment, phase_number)
                )
                await asyncio.shield(archive_task)
            except asyncio.CancelledError:
                await advance_task
                if archive_task is None:
                    archive_task = asyncio.create_task(
                        self._archive_phase_agent_artifacts(environment, phase_number)
                    )
                await archive_task
                await finalize()
                raise
            if phase_number == phase_count:
                if next_instruction is not None:
                    raise RuntimeError(
                        "CUA runtime returned an instruction after its final phase"
                    )
                break
            if next_instruction is None:
                break
            current_instruction = next_instruction

    def _decide_user_turn(
        self, message: str, *, consecutive_reminders: int
    ) -> AskUser | RemindAgent:
        """Interpret nonterminal text; the conversation loop owns all I/O."""
        return AskUser(message)

    async def _run_agent_conversation(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
        *,
        phase_number: int,
    ) -> None:
        simulator_enabled = getattr(environment, "user_simulator_enabled", None)
        if (
            not self.harness_profile.natural_user_turns
            or not callable(simulator_enabled)
            or not simulator_enabled()
        ):
            await self._run_claude_code(instruction, environment, context)
            if self.harness_profile.natural_text_termination:
                await self._record_natural_text_termination(environment)
            return

        resolver = getattr(environment, "resolve_user_turn", None)
        if not callable(resolver):
            raise TypeError(
                "A natural-turn user-simulator task requires "
                "environment.resolve_user_turn()"
            )

        current_input = instruction
        self._resolved_flags.pop("resume", None)
        turn = 0
        consecutive_reminders = 0
        try:
            while True:
                turn += 1
                if turn == 1:
                    await self._run_claude_code(current_input, environment, context)
                else:
                    template = self._prompt_template_path
                    self._prompt_template_path = None
                    try:
                        await self._run_claude_code(current_input, environment, context)
                    finally:
                        self._prompt_template_path = template

                terminated = getattr(environment, "agent_turn_terminated", None)
                if callable(terminated) and await terminated():
                    return
                event = await self._final_result_event(environment)
                if event.get("subtype") != "success":
                    return
                message = event.get("result")
                if not isinstance(message, str) or not message.strip():
                    raise RuntimeError(
                        "Claude Code ended a user-simulator turn without final text"
                    )
                message = message.strip()
                if len(message) > 16000:
                    raise RuntimeError(
                        "Claude Code user-simulator turn exceeds 16000 characters"
                    )
                session_id = event.get("session_id")
                if not isinstance(session_id, str):
                    raise TypeError(
                        "Claude Code result omitted the session ID required for resume"
                    )
                try:
                    session_id = str(UUID(session_id))
                except ValueError as error:
                    raise RuntimeError(
                        "Claude Code returned an invalid session ID for resume"
                    ) from error

                terminal_action = self._natural_text_terminal_action(message)
                if (
                    self.harness_profile.natural_text_termination
                    and terminal_action is not None
                ):
                    await self._persist_natural_text_termination(
                        environment, terminal_action
                    )
                    self._record_user_turn(
                        phase_number, turn, session_id, message, None
                    )
                    return

                decision = self._decide_user_turn(
                    message, consecutive_reminders=consecutive_reminders
                )
                if isinstance(decision, RemindAgent):
                    consecutive_reminders += 1
                    current_input = decision.prompt
                else:
                    consecutive_reminders = 0
                    with user_interaction(
                        session_id, f"phase:{phase_number}:turn:{turn}"
                    ):
                        answer = await resolver(decision.question)
                    if answer is not None and (
                        not isinstance(answer, str) or not answer.strip()
                    ):
                        raise RuntimeError(
                            "CUA user simulator returned an empty answer"
                        )
                    self._record_user_turn(
                        phase_number, turn, session_id, message, answer
                    )
                    if answer is None:
                        return
                    current_input = answer
                await self._archive_user_turn_log(environment)
                self._resolved_flags["resume"] = session_id
        finally:
            self._resolved_flags.pop("resume", None)

    async def _run_claude_code(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        """Keep attempted CUA rollouts scoreable when their turn budget expires."""

        await CuaClaudeCodeExecution.run(self, instruction, environment, context)

    def _raise_terminal_failure(
        self, event: dict[str, object], error: NonZeroAgentExitCodeError
    ) -> None:
        if event.get("terminal_reason") == "api_error":
            raise AgentAPIError(
                "Claude Code stopped due to an upstream API error: "
                f"{event.get('result')}"
            ) from error
        raise error

    async def _record_natural_text_termination(
        self, environment: BaseEnvironment
    ) -> None:
        event = await self._final_result_event(environment)
        if event.get("subtype") != "success":
            return
        message = event.get("result")
        terminal_action = self._natural_text_terminal_action(message)
        if terminal_action is not None:
            await self._persist_natural_text_termination(environment, terminal_action)

    def _natural_text_terminal_action(self, message: object) -> str | None:
        """Map the active profile's public text marker to DONE or FAIL."""
        if not isinstance(message, str):
            return None
        metadata = self.harness_profile.manifest_metadata or {}
        if (
            metadata.get("completion") == "contains_marker_[DONE]"
            and metadata.get("failure") == "contains_marker_[INFEASIBLE]"
        ):
            # Only the declared final-line marker authorizes termination.
            lines = message.rstrip().splitlines()
            final_line = lines[-1] if lines else ""
            if final_line.strip() == "[INFEASIBLE]":
                return "FAIL"
            if final_line.strip() == "[DONE]":
                return "DONE"
            return None
        lines = [line.strip() for line in message.splitlines() if line.strip()]
        if lines and lines[-1] in {"DONE", "FAIL"}:
            return lines[-1]
        return None

    @staticmethod
    async def _persist_natural_text_termination(
        environment: BaseEnvironment, action: str
    ) -> None:
        recorder = getattr(environment, "record_agent_termination", None)
        if not callable(recorder):
            raise TypeError(
                "A natural-text termination profile requires "
                "environment.record_agent_termination()"
            )
        await recorder(action)

    async def _archive_user_turn_log(self, environment: BaseEnvironment) -> None:
        self._user_turn_sequence += 1
        target = f"/logs/agent/claude-code.user-turn-{self._user_turn_sequence:03d}.txt"
        result = await environment.exec(
            f"mv /logs/agent/claude-code.txt {target}",
            user="root",
            timeout_sec=30,
        )
        if result.return_code != 0:
            raise RuntimeError("Unable to archive the Claude Code user turn")

    def _record_user_turn(
        self,
        phase_number: int,
        turn: int,
        session_id: str,
        message: str,
        answer: str | None,
    ) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        with (self.logs_dir / "user-simulator.jsonl").open(
            "a", encoding="utf-8"
        ) as stream:
            stream.write(
                json.dumps(
                    {
                        "phase": phase_number,
                        "turn": turn,
                        "session_id": session_id,
                        "agent_message": message,
                        "answer": answer,
                        "needs_response": answer is not None,
                        "recorded_at": datetime.now(UTC).isoformat(),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )

    async def _finish_interrupted_phase(
        self, environment: BaseEnvironment, advance: Any, phase_number: int
    ) -> None:
        cancellation: asyncio.CancelledError | None = None
        advance_task = asyncio.create_task(advance(stop_after_current=True))
        try:
            await asyncio.shield(advance_task)
        except asyncio.CancelledError as error:
            cancellation = error
            await advance_task

        archive_task = asyncio.create_task(
            self._archive_phase_agent_artifacts(environment, phase_number)
        )
        try:
            await asyncio.shield(archive_task)
        except asyncio.CancelledError as error:
            cancellation = error
            await archive_task
        if cancellation is not None:
            raise cancellation

    async def _archive_phase_agent_artifacts(
        self, environment: BaseEnvironment, phase_number: int
    ) -> None:
        phase_dir = f"/logs/agent/phases/phase_{phase_number:03d}"
        agent_user = getattr(environment, "default_user", None)
        restore_session_owner = ""
        if agent_user is not None and str(agent_user) not in {"0", "root"}:
            restore_session_owner = (
                f"chown {shlex.quote(str(agent_user))} /logs/agent/sessions; "
            )
        result = await environment.exec(
            "set -eu; "
            f"mkdir -p {phase_dir}; "
            "if [ -f /logs/agent/claude-code.txt ]; then "
            f"mv /logs/agent/claude-code.txt {phase_dir}/claude-code.txt; fi; "
            "if ls /logs/agent/claude-code.user-turn-*.txt >/dev/null 2>&1; then "
            f"mkdir -p {phase_dir}/user-turns; "
            f"mv /logs/agent/claude-code.user-turn-*.txt {phase_dir}/user-turns/; fi; "
            "if [ -d /logs/agent/sessions ]; then "
            f"mv /logs/agent/sessions {phase_dir}/sessions; fi; "
            "mkdir -p /logs/agent/sessions; "
            + restore_session_owner
            + "chmod 0700 /logs/agent/sessions",
            user="root",
            timeout_sec=30,
        )
        if result.return_code != 0:
            raise RuntimeError(
                f"Unable to archive CUA agent artifacts for phase {phase_number}"
            )
        expected_phase = (self._multiphase_archived_phase_count or 0) + 1
        if phase_number != expected_phase:
            raise RuntimeError(
                "CUA agent phase artifacts were not archived contiguously: "
                f"expected {expected_phase}, got {phase_number}"
            )
        self._multiphase_archived_phase_count = phase_number

    def _write_harness_manifest(self) -> None:
        policy = self._effective_tool_policy()
        prompt_hash = (
            hashlib.sha256(policy.append_system_prompt.encode()).hexdigest()
            if policy.append_system_prompt is not None
            else None
        )
        payload = {
            **dict(self.harness_profile.manifest_metadata),
            "profile_id": self.harness_profile.profile_id,
            "profile_revision": self._harness_profile_revision,
            "requested_profile_revision": self._requested_harness_profile_revision,
            "claude_code_version": self._version,
            "mcp_servers": [
                server.model_dump(mode="json") for server in self.mcp_servers
            ],
            "allowed_tools": (
                list(policy.allowed_tools) if policy.allowed_tools is not None else None
            ),
            "disallowed_tools": list(policy.disallowed_tools),
            "append_system_prompt_sha256": prompt_hash,
            "settings": policy.settings,
            "supports_multiphase": self.harness_profile.supports_multiphase,
            "natural_user_turns": self.harness_profile.natural_user_turns,
            "natural_text_termination": (self.harness_profile.natural_text_termination),
            "working_directory": self.harness_profile.working_directory,
            "reasoning_effort": self._resolved_flags.get("reasoning_effort"),
            "max_turns": self._resolved_flags.get("max_turns"),
            "disable_timeout": self._disable_claude_code_timeout_enabled(),
        }
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.logs_dir / "harness.json").write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    def _write_profile_artifact_manifests(self) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        for name, payload in self.harness_profile.artifact_manifests.items():
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or path.name != str(path):
                raise ValueError(f"Invalid harness artifact manifest name: {name!r}")
            (self.logs_dir / path).write_text(
                json.dumps(dict(payload), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

    def populate_context_post_run(self, context: AgentContext) -> None:
        phases_root = self.logs_dir / "phases"
        phase_dirs = (
            sorted(path for path in phases_root.glob("phase_*") if path.is_dir())
            if phases_root.is_dir()
            else []
        )
        if not phase_dirs:
            if self._multiphase_archived_phase_count:
                (self.logs_dir / "trajectory.json").unlink(missing_ok=True)
                (self.logs_dir / "multiphase_trajectories.json").write_text(
                    "[]\n", encoding="utf-8"
                )
                context.metadata = {
                    **(context.metadata or {}),
                    self.harness_profile.multiphase_metadata_key: {
                        "phase_count": 0,
                        "archived_phase_count": self._multiphase_archived_phase_count,
                        "trajectory_manifest": "multiphase_trajectories.json",
                        "trajectory_complete": False,
                    },
                }
                return
            super().populate_context_post_run(context)
            return

        manifest: list[dict[str, Any]] = []
        trajectories: list[tuple[int, Trajectory]] = []
        total_input = 0
        total_cached = 0
        total_output = 0
        total_cost = 0.0
        has_cost = False
        for phase_dir in phase_dirs:
            session_files = list((phase_dir / "sessions").rglob("*.jsonl"))
            session_dirs = {
                path.parent
                for path in session_files
                if "subagents" not in path.parent.parts
            }
            if len(session_dirs) != 1:
                manifest.append(
                    {
                        "phase": phase_dir.name,
                        "status": "invalid_session_count",
                        "session_count": len(session_dirs),
                    }
                )
                continue
            session_dir = next(iter(session_dirs))
            try:
                trajectory = self._convert_events_to_trajectory(session_dir)
            except Exception as error:  # noqa: BLE001 - post-run conversion is best effort
                manifest.append(
                    {
                        "phase": phase_dir.name,
                        "status": "conversion_failed",
                        "error_type": type(error).__name__,
                    }
                )
                continue
            if trajectory is None:
                manifest.append({"phase": phase_dir.name, "status": "empty_trajectory"})
                continue
            trajectory_path = phase_dir / "trajectory.json"
            trajectory_path.write_text(
                json.dumps(trajectory.to_json_dict(), indent=2, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )
            metrics = trajectory.final_metrics
            if metrics is not None:
                total_input += metrics.total_prompt_tokens or 0
                total_cached += metrics.total_cached_tokens or 0
                total_output += metrics.total_completion_tokens or 0
                if metrics.total_cost_usd is not None:
                    total_cost += metrics.total_cost_usd
                    has_cost = True
            phase_number = int(phase_dir.name.removeprefix("phase_"))
            trajectories.append((phase_number, trajectory))
            manifest.append(
                {
                    "phase": phase_dir.name,
                    "status": "ok",
                    "trajectory": str(trajectory_path.relative_to(self.logs_dir)),
                }
            )

        (self.logs_dir / "multiphase_trajectories.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        expected_phase_count = self._multiphase_archived_phase_count
        trajectory_complete = (
            expected_phase_count is not None
            and expected_phase_count > 0
            and len(phase_dirs) == expected_phase_count
            and len(trajectories) == expected_phase_count
        )
        root_trajectory_path = self.logs_dir / "trajectory.json"
        if trajectory_complete:
            first = trajectories[0][1]
            merged_steps = []
            for phase_number, trajectory in trajectories:
                for step in trajectory.steps:
                    merged_step = step.model_copy(deep=True)
                    merged_step.step_id = len(merged_steps) + 1
                    merged_step.extra = {
                        **(merged_step.extra or {}),
                        self.harness_profile.multiphase_step_metadata_key: phase_number,
                    }
                    merged_steps.append(merged_step)
            merged = Trajectory(
                schema_version=first.schema_version,
                session_id="cua-multiphase:"
                + ",".join(trajectory.session_id for _, trajectory in trajectories),
                agent=first.agent.model_copy(deep=True),
                steps=merged_steps,
                notes="Sequential CUA benchmark phases executed in one Harbor trial.",
                final_metrics=FinalMetrics(
                    total_prompt_tokens=total_input,
                    total_completion_tokens=total_output,
                    total_cached_tokens=total_cached,
                    total_cost_usd=total_cost if has_cost else None,
                    total_steps=len(merged_steps),
                ),
                extra={
                    self.harness_profile.multiphase_metadata_key: {
                        "phase_count": len(trajectories),
                        "phase_trajectory_manifest": "multiphase_trajectories.json",
                    }
                },
            )
            root_trajectory_path.write_text(
                json.dumps(merged.to_json_dict(), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        else:
            root_trajectory_path.unlink(missing_ok=True)
        context.n_input_tokens = total_input
        context.n_cache_tokens = total_cached
        context.n_output_tokens = total_output
        context.cost_usd = total_cost if has_cost else None
        context.metadata = {
            **(context.metadata or {}),
            self.harness_profile.multiphase_metadata_key: {
                "phase_count": len(phase_dirs),
                "archived_phase_count": expected_phase_count,
                "trajectory_manifest": "multiphase_trajectories.json",
                "trajectory_complete": trajectory_complete,
            },
        }


__all__ = ["CuaClaudeCode"]
