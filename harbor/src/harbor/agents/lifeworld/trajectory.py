"""ATIF publication from the same observations delivered to the World."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
import os
from pathlib import Path

from harbor.models.trajectories import Trajectory
from .events import EVENTS_FILENAME, read_observation_jsonl, validate_event
from .content import observation_content
from harbor.utils.snapshots import _reopen_retired


@dataclass
class TrajectoryState:
    """One publisher's committed prefix; raw screenshots never enter this cache."""

    stamp: tuple | None = None
    offset: int = 0
    steps: list = field(default_factory=list)
    calls: dict = field(default_factory=dict)
    seen: set = field(default_factory=set)
    timings: dict = field(default_factory=dict)
    complete: bool = False
    # Runtime events observed before the first step (rare).
    runtime_events: list = field(default_factory=list)

    def reset(self):
        self.stamp = None
        self.offset = 0
        self.steps.clear()
        self.calls.clear()
        self.seen.clear()
        self.timings.clear()
        self.complete = False
        self.runtime_events.clear()


def write_trajectory(
    root: Path,
    *,
    harness: str,
    version: str,
    model: str,
    state: TrajectoryState | None = None,
):
    state = state if state is not None else TrajectoryState()
    try:
        _write_trajectory(
            root, harness=harness, version=version, model=model, state=state
        )
    except BaseException:
        state.reset()  # A failed publication must not commit an in-memory prefix.
        raise


def _stamp(path):
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _write_trajectory(root, *, harness, version, model, state):
    source = root / EVENTS_FILENAME
    if not source.exists():
        return
    timing_path = root / "agent-observation-timing.jsonl"
    stamp = (_stamp(source), _stamp(timing_path) if timing_path.exists() else None)
    if state.stamp == stamp and (root / "trajectory.json").is_file():
        return
    timings = (
        {row["external_event_id"]: row for row in read_observation_jsonl(timing_path)}
        if timing_path.exists()
        else {}
    )
    if any(
        key in state.seen and value != state.timings.get(key)
        for key, value in timings.items()
    ):
        # Timing can be published after its observation. Re-project that prefix
        # rather than leaving an already visible step with incomplete provenance.
        state.reset()
    steps, calls, complete = state.steps, state.calls, state.complete

    def read_tail():
        with source.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if size < state.offset:
                raise ValueError("native observation history was truncated")
            stream.seek(state.offset)
            return stream.read()

    raw = _reopen_retired(read_tail)
    if raw and not raw.endswith(b"\n"):
        raise ValueError("native observation history has an uncommitted record")
    import json

    for line in raw[:-1].split(b"\n") if raw else ():
        row = json.loads(line)
        event = validate_event(row)
        if event["external_event_id"] in state.seen:
            raise ValueError("native trajectory repeated an observation identity")
        state.seen.add(event["external_event_id"])
        kind = event["kind"]
        data = event["data"]
        timing = timings.get(event["external_event_id"], {})
        if timing and timing["world_time"] != event["observed_at"]:
            raise ValueError(
                "native source timing disagrees with its World observation"
            )
        provenance = {
            "time_basis": "world",
            "native_source_id": timing.get("source_id", event["external_event_id"]),
        }
        if "host_observed_at" in timing:
            provenance["host_observed_at"] = timing["host_observed_at"]
        if kind in {"assistant_message", "user_message"}:
            if kind == "user_message":
                provenance["message_origin"] = data.get("origin", "user")
            steps.append(
                {
                    "step_id": len(steps) + 1,
                    "timestamp": event["observed_at"],
                    "source": "agent" if kind == "assistant_message" else "user",
                    "message": data["text"],
                    "extra": provenance,
                }
            )
        elif kind == "tool_call":
            if data["call_id"] in calls:
                raise ValueError("native trajectory reuses a tool call ID")
            step = {
                "step_id": len(steps) + 1,
                "timestamp": event["observed_at"],
                "source": "agent",
                "message": "",
                "extra": {**provenance, "tool_use_name": data["name"]},
                "tool_calls": [
                    {
                        "tool_call_id": data["call_id"],
                        "function_name": data["name"],
                        "arguments": data["arguments"],
                    }
                ],
            }
            steps.append(step)
            calls[data["call_id"]] = step
        elif kind == "tool_result":
            if data["call_id"] not in calls:
                raise ValueError("native tool result has no matching call")
            step = calls[data["call_id"]]
            output = observation_content(data["output"], root)
            step.setdefault("observation", {"results": []})["results"].append(
                {"source_call_id": data["call_id"], "content": output}
            )
            step.setdefault("extra", {}).update(
                {
                    "tool_result_at": event["observed_at"],
                    "tool_result_is_error": data["is_error"],
                    "tool_result_time_basis": "world",
                    "tool_result_host_observed_at": timing.get("host_observed_at"),
                }
            )
        elif kind == "runtime_event":
            # Not a model turn: attach to the step it follows (or the
            # trajectory) so viewers can show it without it reading as input.
            record = {
                "event_type": data["event_type"],
                "timestamp": event["observed_at"],
                "text": data["text"],
                "native": data["native"],
                **provenance,
            }
            if steps:
                steps[-1].setdefault("extra", {}).setdefault(
                    "runtime_events", []
                ).append(record)
            else:
                state.runtime_events.append(record)
        elif kind == "run_complete":
            complete = True
            if not steps or steps[-1].get("message") != data["message"]:
                steps.append(
                    {
                        "step_id": len(steps) + 1,
                        "timestamp": event["observed_at"],
                        "source": "agent",
                        "message": data["message"],
                        "extra": provenance,
                    }
                )
    if not steps:
        return
    value = Trajectory.model_validate(
        {
            "schema_version": "ATIF-v1.6",
            "session_id": root.parent.name,
            "agent": {"name": harness, "version": version, "model_name": model},
            "steps": steps,
            "extra": {
                "run_complete": complete,
                **(
                    {"runtime_events": state.runtime_events}
                    if state.runtime_events
                    else {}
                ),
            },
        }
    )
    with tempfile.NamedTemporaryFile(
        dir=root, prefix=".trajectory-", suffix=".tmp", delete=False
    ) as temporary:
        temporary_path = Path(temporary.name)
    try:
        temporary_path.write_text(value.model_dump_json(indent=2, exclude_none=True))
        temporary_path.chmod(0o644)
        temporary_path.replace(root / "trajectory.json")
        state.offset += len(raw)
        state.complete = complete
        state.timings = timings
        state.stamp = stamp
    finally:
        temporary_path.unlink(missing_ok=True)
