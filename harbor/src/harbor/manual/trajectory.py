"""Incremental ATIF trajectory writer for human-operated trials."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from harbor.manual.action_space import ACTION_TOOL_DEFINITIONS, ActionResult
from harbor.manual.outcome import ManualOutcome, ManualOutcomeKind
from harbor.models.trajectories.agent import Agent
from harbor.models.trajectories.content import ContentPart, ImageSource
from harbor.models.trajectories.final_metrics import FinalMetrics
from harbor.models.trajectories.observation import Observation
from harbor.models.trajectories.observation_result import ObservationResult
from harbor.models.trajectories.step import Step
from harbor.models.trajectories.tool_call import ToolCall
from harbor.models.trajectories.trajectory import Trajectory

SHELL_TOOL_DEFINITION: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "Bash",
        "description": (
            "Execute a shell command as the same unprivileged persona user and "
            "from the same working directory as the evaluated agent."
        ),
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}
MANUAL_TOOL_DEFINITIONS = [*ACTION_TOOL_DEFINITIONS, SHELL_TOOL_DEFINITION]

# The terminal ATIF step per ending. Distinct function names, because a reader
# that only understands `mark_task_complete` should see an unfamiliar name and
# stop, rather than quietly treat a lease expiry as a completed attempt.
_TERMINAL_STEPS: dict[ManualOutcomeKind, tuple[str, str]] = {
    ManualOutcomeKind.SUBMITTED: (
        "mark_task_complete",
        "Task marked complete by the human operator.",
    ),
    ManualOutcomeKind.ABANDONED: (
        "abandon_task",
        "The human operator abandoned this task without submitting a result.",
    ),
    ManualOutcomeKind.EXPIRED: (
        "session_lease_expired",
        "The operator session lease expired before a result was submitted.",
    ),
    ManualOutcomeKind.INFRA_FAULT: (
        "report_infrastructure_fault",
        "The human operator reported an infrastructure fault.",
    ),
}


class ManualTrajectoryWriter:
    """Durable append journal, with ATIF snapshots on export and completion.

    Acknowledgement follows fsync of a single ordered record. The journal owns
    recovery; trajectory.json is an export, never the active step counter.
    """

    def __init__(
        self,
        *,
        agent_dir: Path,
        session_id: str,
        instruction: str,
        interface: str,
        app_interfaces: dict[str, tuple[str, ...]] | None = None,
    ):
        self._agent_dir = agent_dir
        self._images_dir = agent_dir / "images"
        self._path = agent_dir / "trajectory.json"
        self._session_id = session_id
        self._interface = interface
        self._app_interfaces = app_interfaces or {}
        self._broken = False
        self._persisted_steps = 0
        self._snapshot_steps = -1
        self._steps = [
            Step(
                step_id=1,
                timestamp=self._now(),
                source="user",
                message=instruction,
            )
        ]
        self._complete = False
        self._outcome: ManualOutcome | None = None
        self._agent_dir.mkdir(parents=True, exist_ok=True)
        self._images_dir.mkdir(parents=True, exist_ok=True)
        self._journal_path = agent_dir / "trajectory.journal.jsonl"
        existed = self._journal_path.exists()
        if not existed and self._path.exists():
            raise RuntimeError("manual trajectory exists without its recovery journal")
        self._journal = self._journal_path.open("a+b")
        try:
            fcntl.flock(self._journal.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._journal.close()
            raise RuntimeError("manual trajectory already has a writer") from None
        try:
            if existed:
                self._recover()
            else:
                self._persist()
            self.checkpoint()
        except Exception:
            self._journal.close()
            raise

    @property
    def step_count(self) -> int:
        return self._persisted_steps

    @property
    def path(self) -> Path:
        self.checkpoint()
        return self._path

    @property
    def recording_failed(self) -> bool:
        return self._broken

    @property
    def complete(self) -> bool:
        return self._complete

    def record_action(
        self,
        *,
        action: str,
        arguments: dict[str, Any],
        result: ActionResult,
        failed: bool = False,
    ) -> str | None:
        if self._broken:
            raise RuntimeError(
                "manual recording failed; execution must not be retried automatically"
            )
        if self._complete:
            raise RuntimeError("manual trajectory is already complete")
        call_id = f"manual-{uuid4().hex}"
        content: str | list[ContentPart] = result.text
        image_path: str | None = None
        if result.image is not None:
            image_path = self._store_image(result.image)
            content = [
                ContentPart(type="text", text=result.text),
                ContentPart(
                    type="image",
                    source=ImageSource(
                        media_type=result.media_type or "image/png",
                        path=image_path,
                    ),
                ),
            ]
        self._steps.append(
            Step(
                step_id=len(self._steps) + 1,
                timestamp=self._now(),
                source="agent",
                message="",
                reasoning_content="",
                tool_calls=[
                    ToolCall(
                        tool_call_id=call_id,
                        function_name=f"mcp__cua-desktop__{action}",
                        arguments=arguments,
                    )
                ],
                observation=Observation(
                    results=[
                        ObservationResult(
                            source_call_id=call_id,
                            content=content,
                        )
                    ]
                ),
                extra={
                    "interaction_mode": "manual",
                    "interface": self._interface,
                    "app_interfaces": self._app_interfaces,
                    "failed": failed,
                    "structured_content": result.structured_content,
                },
            )
        )
        self._persist()
        return image_path

    def record_shell(
        self,
        *,
        command: str,
        working_directory: str | None,
        stdout: str | None,
        stderr: str | None,
        return_code: int,
        failed: bool = False,
        started_at: str | None = None,
    ) -> None:
        if self._broken:
            raise RuntimeError(
                "manual recording failed; execution must not be retried automatically"
            )
        if self._complete:
            raise RuntimeError("manual trajectory is already complete")
        call_id = f"manual-{uuid4().hex}"
        output_parts = []
        if stdout:
            output_parts.append(stdout)
        if stderr:
            output_parts.append(stderr)
        output = "".join(output_parts)
        if not output:
            output = f"Process exited with code {return_code}."
        self._steps.append(
            Step(
                step_id=len(self._steps) + 1,
                timestamp=self._now(),
                source="agent",
                message="",
                reasoning_content="",
                tool_calls=[
                    ToolCall(
                        tool_call_id=call_id,
                        function_name="Bash",
                        arguments={"command": command},
                    )
                ],
                observation=Observation(
                    results=[ObservationResult(source_call_id=call_id, content=output)]
                ),
                extra={
                    "interaction_mode": "manual",
                    "interface": self._interface,
                    "app_interfaces": self._app_interfaces,
                    "failed": failed,
                    "return_code": return_code,
                    "working_directory": working_directory,
                    **(
                        {"command_started_at": started_at}
                        if started_at is not None
                        else {}
                    ),
                },
            )
        )
        self._persist()

    def record_user_message(self, *, text: str, message_id: str) -> None:
        """Record one message the persona sent the operator unprompted.

        Recorded as a `user` step, not as something the operator did: the
        distinction is what lets a reader see that the world reached out rather
        than that a person invented the exchange.
        """
        if self._broken:
            raise RuntimeError(
                "manual recording failed; execution must not be retried automatically"
            )
        if self._complete:
            raise RuntimeError("manual trajectory is already complete")
        self._steps.append(
            Step(
                step_id=len(self._steps) + 1,
                timestamp=self._now(),
                source="user",
                message=text,
                extra={
                    "interaction_mode": "manual",
                    "interface": self._interface,
                    "app_interfaces": self._app_interfaces,
                    "message_id": message_id,
                },
            )
        )
        self._persist()

    def mark_complete(self, *, outcome: "ManualOutcome | None" = None) -> None:
        """Close the trajectory with the terminal action that actually happened.

        Only a submission is ``mark_task_complete``. An abandoned or expired
        session that wrote that step would be indistinguishable from a finished
        one to every downstream reader -- the viewer, the statistics pipeline,
        and anyone auditing a human baseline.
        """
        if self._broken:
            raise RuntimeError("manual recording failed; inspect the recovery journal")
        if self._complete:
            self.checkpoint()
            return
        kind = ManualOutcomeKind.SUBMITTED if outcome is None else outcome.kind
        function_name, observation = _TERMINAL_STEPS[kind]
        if outcome is not None and outcome.reason:
            observation = f"{observation} Reason: {outcome.reason}"
        call_id = f"manual-{uuid4().hex}"
        self._steps.append(
            Step(
                step_id=len(self._steps) + 1,
                timestamp=self._now(),
                source="agent",
                message="",
                reasoning_content="",
                tool_calls=[
                    ToolCall(
                        tool_call_id=call_id,
                        function_name=function_name,
                        arguments={},
                    )
                ],
                observation=Observation(
                    results=[
                        ObservationResult(
                            source_call_id=call_id,
                            content=observation,
                        )
                    ]
                ),
                extra={
                    "interaction_mode": "manual",
                    "interface": self._interface,
                    "app_interfaces": self._app_interfaces,
                    "outcome": (
                        ManualOutcome.submitted().as_dict()
                        if outcome is None
                        else outcome.as_dict()
                    ),
                },
            )
        )
        self._complete = True
        self._outcome = ManualOutcome.submitted() if outcome is None else outcome
        self._persist()

    def _persist(self) -> None:
        if self._broken:
            raise RuntimeError("manual recording failed; inspect the recovery journal")
        try:
            record = {
                "session_id": self._session_id,
                "interface": self._interface,
                "app_interfaces": self._app_interfaces,
                "step": self._steps[-1].model_dump(mode="json", exclude_none=True),
                "outcome": self._outcome.as_dict() if self._outcome else None,
            }
            payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            self._journal.write((payload + "\n").encode("utf-8"))
            self._journal.flush()
            os.fsync(self._journal.fileno())
            if not self._persisted_steps:
                self._sync_directory(self._agent_dir)
            self._persisted_steps = len(self._steps)
            if self._complete:
                self.checkpoint()
        except Exception:
            self._broken = True
            raise

    def _recover(self) -> None:
        self._journal.seek(0)
        steps = []
        valid_end = 0
        outcome = None
        for raw in self._journal:
            if not raw.endswith(b"\n"):
                # Only the incomplete final record was never acknowledged.
                self._journal.seek(valid_end)
                self._journal.truncate()
                self._journal.flush()
                os.fsync(self._journal.fileno())
                break
            record = json.loads(raw)
            if (
                record["session_id"] != self._session_id
                or record["interface"] != self._interface
                or record["app_interfaces"]
                != {k: list(v) for k, v in self._app_interfaces.items()}
            ):
                raise RuntimeError(
                    "manual recovery journal belongs to a different session or interface"
                )
            step = Step.model_validate(record["step"])
            if step.step_id != len(steps) + 1 or outcome is not None:
                raise RuntimeError("manual recovery journal has invalid step ordering")
            steps.append(step)
            outcome = record["outcome"]
            valid_end += len(raw)
        if not steps:
            raise RuntimeError("manual recovery journal has no durable initial step")
        if steps[0].message != self._steps[0].message:
            raise RuntimeError("manual recovery journal has a different instruction")
        self._steps = steps
        self._persisted_steps = len(steps)
        if outcome is not None:
            self._outcome = ManualOutcome(
                kind=ManualOutcomeKind(outcome["kind"]),
                at=datetime.fromisoformat(outcome["at"]),
                reason=outcome.get("reason"),
            )
            self._complete = True

    def checkpoint(self) -> None:
        """Export a complete ATIF snapshot without replaying any desktop input."""
        if self._snapshot_steps == self._persisted_steps:
            return
        if self._broken:
            raise RuntimeError("cannot export an unconfirmed manual trajectory")
        trajectory = Trajectory(
            session_id=self._session_id,
            agent=Agent(
                name="human",
                version="1.0",
                model_name=None,
                tool_definitions=MANUAL_TOOL_DEFINITIONS,
                extra={
                    "interaction_mode": "manual",
                    "interface": self._interface,
                    "app_interfaces": self._app_interfaces,
                },
            ),
            steps=self._steps,
            notes=(
                "Human-operated LifeWorld trial. Agent analysis/reasoning is "
                "intentionally empty."
            ),
            final_metrics=FinalMetrics(
                total_prompt_tokens=0,
                total_completion_tokens=0,
                total_cached_tokens=0,
                total_cost_usd=0.0,
                total_steps=len(self._steps),
                extra={"interaction_mode": "manual"},
            ),
            extra={
                "interaction_mode": "manual",
                "interface": self._interface,
                "app_interfaces": self._app_interfaces,
                "status": "complete" if self._complete else "active",
                # Present only once the session has ended. A consumer computing
                # a human baseline must be able to exclude non-submitted runs
                # from the trajectory alone, without joining to result.json.
                "outcome": (
                    self._outcome.as_dict() if self._outcome is not None else None
                ),
            },
        )
        payload = json.dumps(
            trajectory.to_json_dict(),
            ensure_ascii=False,
            indent=2,
        )
        temporary = self._path.with_suffix(".json.tmp")
        temporary.write_text(payload + "\n", encoding="utf-8")
        with temporary.open("rb") as output:
            os.fsync(output.fileno())
        temporary.replace(self._path)
        self._sync_directory(self._agent_dir)
        self._snapshot_steps = self._persisted_steps

    def _store_image(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        path = self._images_dir / f"{digest}.png"
        if not path.exists():
            temporary = path.with_suffix(".png.tmp")
            temporary.write_bytes(data)
            with temporary.open("rb") as output:
                os.fsync(output.fileno())
            temporary.replace(path)
            self._sync_directory(self._images_dir)
        return path.relative_to(self._agent_dir).as_posix()

    def close(self) -> None:
        """Release single-writer ownership; never replay unconfirmed actions."""
        try:
            self.checkpoint()
        finally:
            self._journal.close()

    @staticmethod
    def _sync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def recover_manual_trajectory(agent_dir: Path) -> Path:
    """Export a stopped writer's journal as ATIF, without executing any action."""
    with (agent_dir / "trajectory.journal.jsonl").open("rb") as stream:
        first = json.loads(stream.readline())
    writer = ManualTrajectoryWriter(
        agent_dir=agent_dir,
        session_id=first["session_id"],
        instruction=first["step"]["message"],
        interface=first["interface"],
        app_interfaces={
            key: tuple(value) for key, value in first["app_interfaces"].items()
        },
    )
    try:
        return writer.path
    finally:
        writer.close()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Recover a stopped manual trajectory journal as ATIF"
    )
    parser.add_argument("agent_dir", type=Path)
    arguments = parser.parse_args()
    print(recover_manual_trajectory(arguments.agent_dir))
