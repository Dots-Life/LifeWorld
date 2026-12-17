from __future__ import annotations

import asyncio
import hashlib
import threading
import time
import json
import logging
import math
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harbor.agents.lifeworld.content import terminal_text
from harbor.agents.lifeworld.events import (
    EVENTS_FILENAME,
    read_observation_jsonl,
    validate_event,
)

_ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_RAW_VIDEO_NAME = "recording.mp4"
_COMPOSITE_VIDEO_NAME = "recording-with-terminal.mp4"
_SUBTITLE_NAME = "terminal.ass"
_EVENT_STREAM_NAME = "claude-code.events.jsonl"
_EVENT_TIMING_NAME = "claude-code.events.timing.jsonl"


@dataclass(frozen=True)
class TerminalMutation:
    observed_at: datetime
    order: int
    kind: str
    tool_use_id: str
    text: str


@dataclass(frozen=True)
class TerminalState:
    offset_seconds: float
    text: str


@dataclass(frozen=True)
class TimelineRepair:
    source_duration: float
    timeline_duration: float
    discard_intervals: tuple[tuple[float, float], ...] = ()

    @property
    def repaired(self) -> bool:
        return (
            bool(self.discard_intervals)
            or abs(self.source_duration - self.timeline_duration) > 1.0
        )

    @property
    def discarded_seconds(self) -> float:
        return sum(end - start for start, end in self.discard_intervals)

    @property
    def retained_seconds(self) -> float:
        return max(0.001, self.source_duration - self.discarded_seconds)


class TerminalRecordingComposer:
    def __init__(
        self,
        *,
        output_dir: Path,
        agent_dir: Path,
        terminal_width: int,
        columns: int,
        rows: int,
        crf: int,
        timeout_sec: int,
        logger: logging.Logger,
    ):
        self._output_dir = output_dir
        self._agent_dir = agent_dir
        self._terminal_width = terminal_width
        self._columns = columns
        self._rows = rows
        self._crf = crf
        self._timeout_sec = timeout_sec
        self._logger = logger
        self._manifest_path = output_dir / "recording.json"
        self._raw_video_path = output_dir / _RAW_VIDEO_NAME
        self._composite_video_path = output_dir / _COMPOSITE_VIDEO_NAME
        self._subtitle_path = output_dir / _SUBTITLE_NAME
        self._cancel = threading.Event()

    async def compose_async(self) -> None:
        worker = asyncio.create_task(asyncio.to_thread(self.compose))
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            self._cancel.set()
            # Join the worker after it kills/reaps ffmpeg. No encoder may
            # rewrite the recording manifest after Trial teardown completes.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
            worker.result()
            raise

    def _encode(self, argv, **kwargs):
        deadline = time.monotonic() + kwargs.pop("timeout")
        kwargs.pop("check")
        kwargs.pop("capture_output")
        with subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs
        ) as process:
            try:
                while True:
                    if self._cancel.is_set():
                        raise RuntimeError("terminal composition cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, self._timeout_sec)
                    try:
                        stdout, stderr = process.communicate(
                            timeout=min(0.2, remaining)
                        )
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if process.returncode:
                    raise subprocess.CalledProcessError(
                        process.returncode, argv, stdout, stderr
                    )
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def compose(self) -> None:
        if not self._manifest_path.is_file() or not self._raw_video_path.is_file():
            return
        manifest = self._read_manifest()
        try:
            started_at = _parse_datetime(manifest.get("started_at"))
            if started_at is None:
                raise ValueError("recording manifest has no valid started_at")
            video = self._probe_video()
            # Sparse native MP4s report the PNG demuxer's 25 Hz timebase as
            # r_frame_rate. The recorder's configured sampling rate owns the
            # output cadence; source PTS still owns every frame's real offset.
            if manifest.get("backend") == "native-desktop-sampling":
                fps = _positive_float(manifest.get("fps"))
                if fps is None or fps > 30:
                    raise ValueError("native recording omitted its sampling rate")
                video["fps"] = min(video["fps"], fps)
            trajectory = json.loads((self._agent_dir / "trajectory.json").read_text())
            actor_kind = trajectory.get("agent", {}).get("name")
            if actor_kind == "human":
                # Manual timestamps are already observed on the controller.
                # Do not require or manufacture a Claude event stream.
                mutations = load_manual_terminal_mutations(trajectory)
                duration = (
                    _positive_float(manifest.get("duration_seconds"))
                    or video["duration"]
                )
                repair = TimelineRepair(video["duration"], duration)
            else:
                mutations = load_observation_terminal_mutations(
                    self._agent_dir / EVENTS_FILENAME
                )
                duration = (
                    _positive_float(manifest.get("duration_seconds"))
                    or video["duration"]
                )
                repair = TimelineRepair(video["duration"], duration)
            if not mutations:
                # A GUI-only run is complete without an empty terminal pane or
                # an unnecessary video encode. Preserve its original recording.
                self._update_manifest(manifest, status="not_needed", event_count=0)
                return
            states = build_terminal_states(
                mutations,
                recording_started_at=started_at,
                duration_seconds=repair.timeline_duration,
                columns=self._columns,
                rows=self._rows,
            )
            self._subtitle_path.write_text(
                render_ass(
                    states,
                    duration_seconds=repair.timeline_duration,
                    width=self._terminal_width,
                    height=video["height"],
                ),
                encoding="utf-8",
            )
            self._run_ffmpeg(video, repair, states)
            self._update_manifest(
                manifest,
                status="complete",
                event_count=len(mutations),
                video=video,
                repair=repair,
            )
        except Exception as error:
            self._composite_video_path.unlink(missing_ok=True)
            self._update_manifest(
                manifest,
                status="failed",
                event_count=0,
                error=f"{type(error).__name__}: {error}",
            )
            self._logger.warning(
                "Terminal recording composition unavailable: %s", error, exc_info=True
            )

    def _read_manifest(self) -> dict[str, Any]:
        payload = json.loads(self._manifest_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("recording manifest is not an object")
        if payload.get("schema_id") != "lifeworld.desktop-recording":
            raise ValueError("recording manifest does not use the current schema")
        return payload

    def _probe_video(self) -> dict[str, Any]:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,r_frame_rate:format=duration",
                "-of",
                "json",
                self._raw_video_path.name,
            ],
            cwd=self._output_dir,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        payload = json.loads(result.stdout)
        streams = payload.get("streams") or []
        if not streams or not isinstance(streams[0], dict):
            raise ValueError("desktop recording has no video stream")
        stream = streams[0]
        width = int(stream["width"])
        height = int(stream["height"])
        duration = float((payload.get("format") or {})["duration"])
        rate = str(stream.get("r_frame_rate") or "6/1")
        numerator, _, denominator = rate.partition("/")
        fps = float(numerator) / float(denominator or 1)
        if width <= 0 or height <= 0 or duration <= 0 or fps <= 0:
            raise ValueError("desktop recording metadata is invalid")
        return {
            "width": width,
            "height": height,
            "duration": duration,
            "fps": fps,
        }

    def _run_ffmpeg(
        self,
        video: dict[str, Any],
        repair: TimelineRepair,
        states: list[TerminalState],
    ) -> None:
        temporary = self._output_dir / ".recording-with-terminal.tmp.mp4"
        temporary.unlink(missing_ok=True)
        # The terminal changes at event boundaries, not at the recorder's
        # sampling rate. A continuous color source expands hours of idle
        # footage into hundreds of thousands of identical encoded frames.
        background = self._output_dir / ".terminal-background.ppm"
        background.write_bytes(
            f"P6\n{self._terminal_width} {video['height']}\n255\n".encode()
            + bytes((11, 15, 20)) * self._terminal_width * video["height"]
        )
        timeline = self._output_dir / ".terminal-frames.concat"
        offsets = _terminal_frame_times(states, repair.timeline_duration)
        entries = []
        for index, offset in enumerate(offsets):
            entries.append(f"file '{background.name}'")
            if index + 1 < len(offsets):
                entries.append(f"duration {offsets[index + 1] - offset:.9f}")
        timeline.write_text("\n".join(entries) + "\n")
        desktop_filters = _desktop_timeline_filters(repair)
        filters = (
            f"[0:v]{desktop_filters}[desktop];"
            f"[1:v]subtitles={_SUBTITLE_NAME}:charenc=UTF-8[terminal];"
            # hstack synchronizes both inputs at the union of their actual
            # frame PTS, repeating the other panel's last frame as needed.
            "[desktop][terminal]hstack=inputs=2:shortest=0[video]"
        )
        try:
            self._encode(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nostdin",
                    "-y",
                    "-i",
                    self._raw_video_path.name,
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    timeline.name,
                    "-filter_complex_threads",
                    "2",
                    "-filter_complex",
                    filters,
                    "-map",
                    "[video]",
                    "-vsync",
                    "vfr",
                    "-enc_time_base",
                    "1:100",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    str(self._crf),
                    "-threads",
                    "4",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    "-t",
                    f"{repair.timeline_duration:.6f}",
                    temporary.name,
                ],
                cwd=self._output_dir,
                check=True,
                capture_output=True,
                text=True,
                timeout=self._timeout_sec,
            )
            temporary.replace(self._composite_video_path)
        finally:
            temporary.unlink(missing_ok=True)
            background.unlink(missing_ok=True)
            timeline.unlink(missing_ok=True)

    def _update_manifest(
        self,
        manifest: dict[str, Any],
        *,
        status: str,
        event_count: int,
        video: dict[str, Any] | None = None,
        repair: TimelineRepair | None = None,
        error: str | None = None,
    ) -> None:
        composite_bytes = (
            self._composite_video_path.stat().st_size
            if self._composite_video_path.is_file()
            else 0
        )
        manifest["schema_id"] = "lifeworld.desktop-recording"
        manifest["composite_video"] = (
            self._composite_video_path.name if composite_bytes else None
        )
        manifest["composite_bytes"] = composite_bytes
        manifest["composite_sha256"] = (
            _sha256(self._composite_video_path) if composite_bytes else None
        )
        manifest["composite_width"] = (
            video["width"] + self._terminal_width if video is not None else None
        )
        manifest["composite_height"] = video["height"] if video is not None else None
        manifest["terminal_panel"] = {
            "status": status,
            "event_count": event_count,
            "width": self._terminal_width,
            "columns": self._columns,
            "rows": self._rows,
            "timing_source": "harbor_observed_at",
            "source_duration_seconds": (
                round(repair.source_duration, 3) if repair is not None else None
            ),
            "timeline_duration_seconds": (
                round(repair.timeline_duration, 3) if repair is not None else None
            ),
            "timeline_repaired": repair.repaired if repair is not None else False,
            "timestamp_discontinuities": (
                len(repair.discard_intervals) if repair is not None else 0
            ),
            "discarded_timestamp_seconds": (
                round(repair.discarded_seconds, 3) if repair is not None else 0
            ),
            "error": error,
        }
        temporary = self._manifest_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self._manifest_path)


def resolve_timeline_repair(
    *,
    manifest: dict[str, Any],
    trajectory_path: Path,
    timing_path: Path,
    recording_started_at: datetime,
    source_duration: float,
) -> TimelineRepair:
    expected_duration = _positive_float(manifest.get("duration_seconds"))
    if expected_duration is None:
        return TimelineRepair(source_duration, source_duration)
    tolerance = max(60.0, expected_duration * 0.1)
    if source_duration <= expected_duration + tolerance:
        return TimelineRepair(source_duration, source_duration)
    intervals = _load_timestamp_discontinuities(
        trajectory_path,
        timing_path,
        recording_started_at=recording_started_at,
        source_duration=source_duration,
    )
    return TimelineRepair(
        source_duration=source_duration,
        timeline_duration=expected_duration,
        discard_intervals=tuple(intervals),
    )


def _load_timestamp_discontinuities(
    trajectory_path: Path,
    timing_path: Path,
    *,
    recording_started_at: datetime,
    source_duration: float,
) -> list[tuple[float, float]]:
    if not trajectory_path.is_file() or not timing_path.is_file():
        return []
    observed_times = _load_observed_times(timing_path)
    points: list[tuple[datetime, datetime]] = []
    with trajectory_path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            observed_at = observed_times.get(line_number)
            if observed_at is None:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            guest_at = _parse_datetime(row.get("timestamp"))
            if guest_at is not None:
                points.append((observed_at, guest_at))
    if len(points) < 2:
        return []

    started_at = recording_started_at.astimezone(UTC)
    first_observed, first_guest = points[0]
    first_host_offset = max(0.0, (first_observed - started_at).total_seconds())
    guest_started_at = first_guest.timestamp() - first_host_offset
    intervals: list[tuple[float, float]] = []
    previous_observed, previous_guest = points[0]
    for observed_at, guest_at in points[1:]:
        host_delta = max(0.0, (observed_at - previous_observed).total_seconds())
        guest_delta = max(0.0, (guest_at - previous_guest).total_seconds())
        if guest_delta - host_delta > 5.0:
            previous_source_offset = previous_guest.timestamp() - guest_started_at
            current_source_offset = guest_at.timestamp() - guest_started_at
            start = max(
                0.0,
                min(source_duration, previous_source_offset + host_delta),
            )
            end = max(0.0, min(source_duration, current_source_offset))
            if end - start > 0.05:
                intervals.append((start, end))
        previous_observed = observed_at
        previous_guest = guest_at
    return _merge_intervals(intervals)


def _merge_intervals(
    intervals: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _desktop_timeline_filters(repair: TimelineRepair) -> str:
    filters = []
    if repair.discard_intervals:
        discarded = "+".join(
            f"between(t\\,{start:.6f}\\,{end:.6f})"
            for start, end in repair.discard_intervals
        )
        filters.append(f"select='not({discarded})'")
    scale = repair.timeline_duration / repair.retained_seconds
    removed = "".join(
        f"-min(max(T-{start:.6f}\\,0)\\,{end - start:.6f})/TB"
        for start, end in repair.discard_intervals
    )
    filters.append(f"setpts=((PTS-STARTPTS){removed})*{scale:.12f}")
    return ",".join(filters)


def _terminal_frame_times(
    states: list[TerminalState], duration_seconds: float
) -> list[float]:
    # ASS has centisecond precision and the image demuxer a 25 Hz timebase.
    # Emit on the first image tick at/after the ASS boundary, so a state cannot
    # be painted just before its subtitle becomes active (at most 30 ms later).
    # The last sample holds the final screen through the end of the recording.
    final_tick = max(0, math.ceil(duration_seconds * 25) - 1)
    ticks = {0, final_tick}
    ticks.update(
        math.ceil(round(state.offset_seconds * 100) / 4)
        for state in states
        if 0 <= state.offset_seconds < duration_seconds
    )
    return [tick / 25 for tick in sorted(ticks) if tick <= final_tick]


def _positive_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _recorded_tool(name: Any) -> bool:
    # Desktop interactions already appear in the left video. App MCP calls do
    # not touch a visible terminal, so label their actual protocol separately.
    return name == "Bash" or (
        isinstance(name, str)
        and name.startswith("mcp__")
        and not name.startswith("mcp__cua-desktop__")
    )


def _tool_output(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item["text"]
            if isinstance(item.get("text"), str)
            else f"[{item.get('type', 'content')} attachment; see trajectory]"
            for item in content
            if isinstance(item, dict)
        )
    return ""


def load_manual_terminal_mutations(
    trajectory: dict[str, Any],
) -> list[TerminalMutation]:
    if trajectory.get("agent", {}).get("name") != "human":
        raise ValueError("manual terminal source must be a human trajectory")
    mutations = []
    for step in trajectory["steps"]:
        for call in step.get("tool_calls") or []:
            name = call["function_name"]
            if not _recorded_tool(name):
                continue
            at = _parse_datetime(step.get("timestamp"))
            if at is None:
                raise ValueError("manual operation has no controller timestamp")
            command_at = at
            extra = step.get("extra", {})
            if "command_started_at" in extra:
                command_at = _parse_datetime(extra["command_started_at"])
                if command_at is None or command_at > at:
                    raise ValueError("manual command start timestamp is invalid")
            identity = call["tool_call_id"]
            arguments = call["arguments"]
            text = (
                arguments["command"]
                if name == "Bash"
                else f"{name}: {json.dumps(arguments, ensure_ascii=False)}"
            )
            mutations.append(
                TerminalMutation(
                    command_at,
                    len(mutations),
                    "command" if name == "Bash" else "tool_call",
                    identity,
                    text,
                )
            )
            for result in (step.get("observation") or {}).get("results", []):
                if result.get("source_call_id") != identity:
                    continue
                output = _tool_output(result)
                if step.get("extra", {}).get("failed"):
                    output = "[error] " + output
                mutations.append(
                    TerminalMutation(
                        at,
                        len(mutations),
                        "result" if name == "Bash" else "tool_result",
                        identity,
                        output,
                    )
                )
    return mutations


def load_observation_terminal_mutations(path: Path) -> list[TerminalMutation]:
    calls = {}
    mutations = []
    events = [validate_event(row) for row in read_observation_jsonl(path)]
    events = [
        event for event in events if event["kind"] in {"tool_call", "tool_result"}
    ]
    if not events:
        return []
    timing_path = path.with_name("agent-observation-timing.jsonl")
    observed_times = {}
    for row in read_observation_jsonl(timing_path):
        identity = row["external_event_id"]
        at = _parse_datetime(row["host_observed_at"])
        if at is None or identity in observed_times:
            raise ValueError("native observation has invalid controller timing")
        observed_times[identity] = at
    for event in events:
        data = event["data"]
        if event["external_event_id"] not in observed_times:
            raise ValueError("native observation has no controller timing receipt")
        # Observation timestamps are World time. Desktop frames are recorded
        # on the host timeline, which may be days away and does not fast-forward.
        at = observed_times[event["external_event_id"]]
        if event["kind"] == "tool_call":
            identity, name = data["call_id"], data["name"]
            calls[identity] = name
            shell = name in {"shell", "Bash"}
            text = (
                data["arguments"].get("command", "")
                if shell
                else name + ": " + json.dumps(data["arguments"], ensure_ascii=False)
            )
            mutations.append(
                TerminalMutation(
                    at,
                    len(mutations),
                    "command" if shell else "tool_call",
                    identity,
                    str(text),
                )
            )
        elif event["kind"] == "tool_result":
            identity = data["call_id"]
            if identity not in calls:
                raise ValueError("terminal result has no matching call")
            text = terminal_text(data["output"])
            if data["is_error"]:
                text = "[error] " + text
            mutations.append(
                TerminalMutation(
                    at,
                    len(mutations),
                    "result" if calls[identity] in {"shell", "Bash"} else "tool_result",
                    identity,
                    text,
                )
            )
    return mutations


def load_terminal_mutations(
    trajectory_path: Path, timing_path: Path
) -> list[TerminalMutation]:
    if not trajectory_path.is_file():
        raise FileNotFoundError(f"{trajectory_path.name} is unavailable")
    if not timing_path.is_file():
        raise FileNotFoundError(f"{timing_path.name} is unavailable")
    observed_times = _load_observed_times(timing_path)
    mutations: list[TerminalMutation] = []
    pending_tools: dict[str, str] = {}
    with trajectory_path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            observed_at = observed_times.get(line_number)
            if observed_at is None:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            message = row.get("message")
            if not isinstance(message, dict):
                continue
            blocks = message.get("content")
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    tool_use_id = block.get("id")
                    tool_name = block.get("name")
                    if isinstance(tool_use_id, str) and isinstance(tool_name, str):
                        pending_tools[tool_use_id] = tool_name
                    if not _recorded_tool(tool_name) or not isinstance(
                        tool_use_id, str
                    ):
                        continue
                    inputs = block.get("input")
                    command = (
                        (inputs.get("command") if isinstance(inputs, dict) else None)
                        if tool_name == "Bash"
                        else (
                            f"{tool_name}: "
                            + json.dumps(inputs, ensure_ascii=False, sort_keys=True)
                        )
                    )
                    if isinstance(command, str) and command.strip():
                        mutations.append(
                            TerminalMutation(
                                observed_at=observed_at,
                                order=len(mutations),
                                kind="command" if tool_name == "Bash" else "tool_call",
                                tool_use_id=tool_use_id,
                                text=command,
                            )
                        )
                elif block.get("type") == "tool_result":
                    tool_use_id = block.get("tool_use_id")
                    if not isinstance(tool_use_id, str) or not _recorded_tool(
                        pending_tools.get(tool_use_id)
                    ):
                        continue
                    tool_name = pending_tools[tool_use_id]
                    output = (
                        _shell_output(row, block)
                        if tool_name == "Bash"
                        else _tool_output(block)
                    )
                    if block.get("is_error"):
                        output = "[error] " + output
                    if tool_name != "Bash":
                        output = f"{tool_name} ({tool_use_id})\n{output}"
                    mutations.append(
                        TerminalMutation(
                            observed_at=observed_at,
                            order=len(mutations),
                            kind="result" if tool_name == "Bash" else "tool_result",
                            tool_use_id=tool_use_id,
                            text=output,
                        )
                    )
    return mutations


def build_terminal_states(
    mutations: list[TerminalMutation],
    *,
    recording_started_at: datetime,
    duration_seconds: float,
    columns: int,
    rows: int,
) -> list[TerminalState]:
    started_at = recording_started_at.astimezone(UTC)
    ordered = sorted(mutations, key=lambda item: (item.observed_at, item.order))
    effective_offsets: list[float] = []
    for mutation in ordered:
        offset = (mutation.observed_at.astimezone(UTC) - started_at).total_seconds()
        effective_offsets.append(min(duration_seconds, max(0.0, offset)))
    result_offsets = {
        mutation.tool_use_id: effective_offsets[index]
        for index, mutation in enumerate(ordered)
        if mutation.kind in {"result", "tool_result"}
    }
    for index, mutation in enumerate(ordered):
        if mutation.kind not in {"command", "tool_call"}:
            continue
        result_offset = result_offsets.get(mutation.tool_use_id)
        if result_offset is not None and result_offset <= effective_offsets[index]:
            floor = effective_offsets[index - 1] if index else 0.0
            effective_offsets[index] = max(floor, result_offset - 0.5)

    buffer = ["$ "]
    states = [TerminalState(offset_seconds=0.0, text="$ ")]
    for mutation, offset in zip(ordered, effective_offsets, strict=True):
        if mutation.kind in {"command", "tool_call"}:
            command_lines = _terminal_lines(mutation.text, columns)
            if buffer and buffer[-1] == "$ ":
                buffer.pop()
            if command_lines:
                prefix = "$ " if mutation.kind == "command" else "[App tool] "
                buffer.append(f"{prefix}{command_lines[0]}")
                buffer.extend(f"> {line}" for line in command_lines[1:])
        else:
            output_lines = _terminal_lines(mutation.text, columns)
            if mutation.kind == "tool_result":
                buffer.append("[App result]")
            buffer.extend(output_lines)
            buffer.append("$ ")
        text = "\n".join(buffer[-rows:])
        state = TerminalState(offset_seconds=offset, text=text)
        if states[-1].offset_seconds == offset:
            states[-1] = state
        else:
            states.append(state)
    return states


def render_ass(
    states: list[TerminalState], *, duration_seconds: float, width: int, height: int
) -> str:
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Header,WenQuanYi Zen Hei Mono,22,&H00F4F7FA,&H00F4F7FA,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,0,0,7,24,24,18,1
Style: Terminal,WenQuanYi Zen Hei Mono,18,&H00DCE4EC,&H00DCE4EC,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,24,24,58,1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
Dialogue: 0,{_ass_time(0)},{_ass_time(duration_seconds)},Header,,0,0,0,,Terminal / App tools
"""
    dialogues = []
    for index, state in enumerate(states):
        end = (
            states[index + 1].offset_seconds
            if index + 1 < len(states)
            else duration_seconds
        )
        if end <= state.offset_seconds:
            continue
        dialogues.append(
            "Dialogue: 0,"
            f"{_ass_time(state.offset_seconds)},{_ass_time(end)},"
            f"Terminal,,0,0,0,,{_ass_text(state.text)}"
        )
    return header + "\n".join(dialogues) + "\n"


def _load_observed_times(path: Path) -> dict[int, datetime]:
    observed: dict[int, datetime] = {}
    with path.open(encoding="utf-8") as source:
        for line in source:
            try:
                row = json.loads(line)
                line_number = int(row["line"])
                timestamp = _parse_datetime(row.get("observed_at"))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if timestamp is not None and line_number > 0:
                observed[line_number] = timestamp
    return observed


def _shell_output(row: dict[str, Any], block: dict[str, Any]) -> str:
    structured = row.get("tool_use_result")
    if structured is None:
        structured = row.get("toolUseResult")
    if isinstance(structured, dict):
        stdout = structured.get("stdout")
        stderr = structured.get("stderr")
        parts = [part for part in (stdout, stderr) if isinstance(part, str) and part]
        if parts:
            return "\n".join(parts)
        return ""
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item["text"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


def _terminal_lines(text: str, columns: int) -> list[str]:
    cleaned = _sanitize_terminal_text(text)
    lines: list[str] = []
    for line in cleaned.splitlines() or [""]:
        lines.extend(_wrap_line(line, columns))
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _sanitize_terminal_text(text: str) -> str:
    text = _ANSI_ESCAPE_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    output = []
    for character in text.expandtabs(4):
        if character == "\n" or not unicodedata.category(character).startswith("C"):
            output.append(character)
    return "".join(output)


def _wrap_line(line: str, columns: int) -> list[str]:
    if not line:
        return [""]
    lines: list[str] = []
    current: list[str] = []
    width = 0
    for character in line:
        character_width = _character_width(character)
        if current and width + character_width > columns:
            lines.append("".join(current))
            current = []
            width = 0
        current.append(character)
        width += character_width
    lines.append("".join(current))
    return lines


def _character_width(character: str) -> int:
    if unicodedata.combining(character):
        return 0
    return 2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1


def _ass_text(text: str) -> str:
    safe = text.replace("{", "｛").replace("}", "｝")
    safe = safe.replace("\\", "\\\u2060")
    return safe.replace("\n", r"\N")


def _ass_time(seconds: float) -> str:
    centiseconds = max(0, round(seconds * 100))
    hours, remainder = divmod(centiseconds, 360000)
    minutes, remainder = divmod(remainder, 6000)
    whole_seconds, fraction = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{whole_seconds:02d}.{fraction:02d}"


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
