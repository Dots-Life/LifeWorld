import json
import logging
import shutil
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from harbor.environments.lifeworld.terminal_recording import (
    TimelineRepair,
    TerminalRecordingComposer,
    _desktop_timeline_filters,
    build_terminal_states,
    load_observation_terminal_mutations,
    load_terminal_mutations,
    render_ass,
    resolve_timeline_repair,
)


def _write_events(agent_dir, started_at):
    agent_dir.mkdir(parents=True)
    (agent_dir / "trajectory.json").write_text(
        json.dumps({"agent": {"name": "claude-code"}})
    )
    rows = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bash",
                        "name": "Bash",
                        "input": {"command": "printf 'hello\\n'"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "tool_use_result": {
                "stdout": "hello\n",
                "stderr": "warning\n",
                "noOutputExpected": False,
            },
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_bash",
                        "content": "protocol metadata must not be rendered",
                    }
                ]
            },
        },
    ]
    (agent_dir / "claude-code.events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    timing = [
        {
            "line": n,
            "world_time": (started_at + timedelta(seconds=dt)).isoformat(),
            "host_observed_at": (started_at + timedelta(seconds=dt)).isoformat(),
            "source_id": f"fixture:{n}",
        }
        for n, dt in ((1, 0.5), (2, 1))
    ]
    (agent_dir / "claude-code.events.timing.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in timing), encoding="utf-8"
    )
    from harbor.agents.lifeworld.events import ClaudeObservationReader

    ClaudeObservationReader(agent_dir).sync()


def test_terminal_states_use_structured_shell_output_and_host_timing(tmp_path):
    started_at = datetime(2026, 8, 21, tzinfo=UTC)
    agent_dir = tmp_path / "agent"
    _write_events(agent_dir, started_at)

    mutations = load_observation_terminal_mutations(
        agent_dir / "agent-observations.jsonl"
    )
    states = build_terminal_states(
        mutations,
        recording_started_at=started_at,
        duration_seconds=3,
        columns=40,
        rows=12,
    )

    assert [state.offset_seconds for state in states] == [0, 0.5, 1]
    assert "$ printf 'hello" in states[1].text
    assert "hello" in states[-1].text
    assert "warning" in states[-1].text
    assert "protocol metadata" not in states[-1].text
    assert states[-1].text.endswith("$ ")
    ass = render_ass(states, duration_seconds=3, width=320, height=180)
    assert "Dialogue: 0,0:00:00.50,0:00:01.00,Terminal" in ass
    assert "Terminal" in ass


def test_same_poll_still_shows_command_before_result(tmp_path):
    started_at = datetime(2026, 8, 21, tzinfo=UTC)
    agent_dir = tmp_path / "agent"
    _write_events(agent_dir, started_at)
    timing_path = agent_dir / "claude-code.events.timing.jsonl"
    rows = [json.loads(line) for line in timing_path.read_text().splitlines()]
    rows[0]["host_observed_at"] = rows[1]["host_observed_at"]
    timing_path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    mutations = load_observation_terminal_mutations(
        agent_dir / "agent-observations.jsonl"
    )
    states = build_terminal_states(
        mutations,
        recording_started_at=started_at,
        duration_seconds=3,
        columns=40,
        rows=12,
    )

    assert states[1].offset_seconds == 0.5
    assert states[2].offset_seconds == 1


def test_terminal_timeline_uses_host_receipts_when_world_clock_is_days_away(tmp_path):
    started_at = datetime(2026, 9, 25, tzinfo=UTC)
    agent_dir = tmp_path / "agent"
    _write_events(agent_dir, started_at)
    observation_path = agent_dir / "agent-observations.jsonl"
    events = [json.loads(line) for line in observation_path.read_text().splitlines()]
    for event in events:
        event["observed_at"] = "2026-09-21T09:00:00+08:00"
    observation_path.write_text("".join(json.dumps(row) + "\n" for row in events))

    states = build_terminal_states(
        load_observation_terminal_mutations(observation_path),
        recording_started_at=started_at,
        duration_seconds=3,
        columns=40,
        rows=12,
    )
    assert [state.offset_seconds for state in states] == [0, 0.5, 1]

    receipt_path = agent_dir / "agent-observation-timing.jsonl"
    receipts = receipt_path.read_text().splitlines()
    receipt_path.write_text(receipts[0] + "\n")
    with pytest.raises(ValueError, match="no controller timing receipt"):
        load_observation_terminal_mutations(observation_path)


def test_timeline_repair_removes_guest_clock_jumps(tmp_path):
    started_at = datetime(2026, 8, 21, tzinfo=UTC)
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    rows = [
        {"timestamp": "2026-09-01T00:00:01Z"},
        {"timestamp": "2026-09-01T00:10:02Z"},
    ]
    (agent_dir / "claude-code.events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    timing = [
        {"line": 1, "observed_at": (started_at + timedelta(seconds=1)).isoformat()},
        {"line": 2, "observed_at": (started_at + timedelta(seconds=2)).isoformat()},
    ]
    (agent_dir / "claude-code.events.timing.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in timing), encoding="utf-8"
    )

    repair = resolve_timeline_repair(
        manifest={"duration_seconds": 4},
        trajectory_path=agent_dir / "claude-code.events.jsonl",
        timing_path=agent_dir / "claude-code.events.timing.jsonl",
        recording_started_at=started_at,
        source_duration=604,
    )

    assert repair.repaired
    assert repair.timeline_duration == 4
    assert repair.discard_intervals == ((2.0, 602.0),)
    assert repair.discarded_seconds == 600
    filters = _desktop_timeline_filters(repair)
    assert "select='not(between(t\\,2.000000\\,602.000000))'" in filters
    assert "setpts=((PTS-STARTPTS)" in filters


def test_timeline_repair_ignores_small_duration_drift(tmp_path):
    repair = resolve_timeline_repair(
        manifest={"duration_seconds": 100},
        trajectory_path=tmp_path / "missing.jsonl",
        timing_path=tmp_path / "missing-timing.jsonl",
        recording_started_at=datetime(2026, 8, 21, tzinfo=UTC),
        source_duration=103,
    )

    assert repair == TimelineRepair(103, 103)


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg is unavailable",
)
def test_terminal_composer_preserves_raw_video_and_creates_wider_mp4(tmp_path):
    output_dir = tmp_path / "media" / "desktop"
    output_dir.mkdir(parents=True)
    started_at = datetime.now(UTC)
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=320x180:r=2:d=2",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(output_dir / "recording.mp4"),
        ],
        check=True,
    )
    (output_dir / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "complete",
                "started_at": started_at.isoformat().replace("+00:00", "Z"),
                "video": "recording.mp4",
            }
        ),
        encoding="utf-8",
    )
    agent_dir = tmp_path / "agent"
    _write_events(agent_dir, started_at)
    raw_bytes = (output_dir / "recording.mp4").read_bytes()

    TerminalRecordingComposer(
        output_dir=output_dir,
        agent_dir=agent_dir,
        terminal_width=320,
        columns=40,
        rows=12,
        crf=35,
        timeout_sec=60,
        logger=logging.getLogger(__name__),
    ).compose()

    manifest = json.loads((output_dir / "recording.json").read_text())
    assert manifest["schema_id"] == "lifeworld.desktop-recording"
    assert manifest["terminal_panel"]["status"] == "complete"
    assert manifest["terminal_panel"]["event_count"] == 2
    assert manifest["composite_video"] == "recording-with-terminal.mp4"
    assert manifest["composite_width"] == 640
    assert manifest["composite_height"] == 180
    assert (output_dir / "recording.mp4").read_bytes() == raw_bytes
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "json",
            str(output_dir / "recording-with-terminal.mp4"),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    stream = json.loads(result.stdout)["streams"][0]
    assert stream == {"width": 640, "height": 180}


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg is unavailable",
)
def test_sparse_five_hour_recording_preserves_duration_and_terminal_changes(tmp_path):
    output_dir = tmp_path / "desktop"
    output_dir.mkdir()
    started_at = datetime(2026, 9, 25, tzinfo=UTC)
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=320x180:r=1:d=2",
            "-vf",
            "setpts=PTS*18000",
            "-vsync",
            "vfr",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(output_dir / "recording.mp4"),
        ],
        check=True,
        timeout=10,
    )
    (output_dir / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "complete",
                "backend": "native-desktop-sampling",
                "fps": 6,
                "duration_seconds": 18000,
                "started_at": started_at.isoformat(),
            }
        )
    )
    agent_dir = tmp_path / "agent"
    _write_events(agent_dir, started_at)
    receipt_path = agent_dir / "agent-observation-timing.jsonl"
    receipts = [json.loads(line) for line in receipt_path.read_text().splitlines()]
    for row, offset in zip(receipts, [3600, 7200], strict=True):
        row["host_observed_at"] = (started_at + timedelta(seconds=offset)).isoformat()
    receipt_path.write_text("".join(json.dumps(row) + "\n" for row in receipts))

    TerminalRecordingComposer(
        output_dir=output_dir,
        agent_dir=agent_dir,
        terminal_width=320,
        columns=40,
        rows=12,
        crf=35,
        timeout_sec=30,
        logger=logging.getLogger(__name__),
    ).compose()

    manifest = json.loads((output_dir / "recording.json").read_text())
    assert manifest["terminal_panel"]["status"] == "complete"
    video = output_dir / "recording-with-terminal.mp4"
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "frame=best_effort_timestamp_time:format=duration:stream=width,height,nb_frames",
            "-of",
            "json",
            str(video),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    probe = json.loads(result.stdout)
    assert float(probe["format"]["duration"]) == pytest.approx(18000, abs=0.1)
    assert 4 <= int(probe["streams"][0]["nb_frames"]) <= 8
    offsets = [float(frame["best_effort_timestamp_time"]) for frame in probe["frames"]]
    assert 3600 in offsets
    assert 7200 in offsets
    # Decode actual pixels: hstack must emit the terminal's update even while
    # the desktop has no new frame for hours, and the MP4 must remain decodable.
    decoded = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(video),
            "-vf",
            "crop=320:180:320:0",
            "-vsync",
            "vfr",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout
    frame_size = 320 * 180 * 3
    frames = [decoded[i : i + frame_size] for i in range(0, len(decoded), frame_size)]
    assert len(frames) == len(offsets)
    assert frames[0] != frames[offsets.index(3600)]
    assert frames[offsets.index(3600)] != frames[offsets.index(7200)]


def test_recording_includes_app_mcp_calls_results_errors_but_not_gui_or_binary(
    tmp_path,
):
    started_at = datetime(2026, 9, 10, tzinfo=UTC)
    rows = []
    for index, (name, inputs, content, error) in enumerate(
        [
            (
                "mcp__neighborhub_app__read_guide",
                {"activity_id": "craft"},
                [
                    {"type": "text", "text": "带上围裙"},
                    {"type": "image", "data": "PRIVATE_BASE64"},
                ],
                False,
            ),
            (
                "mcp__neighborhub_app__reserve",
                {"activity_id": "closed"},
                "报名已关闭",
                True,
            ),
            ("mcp__cua-desktop__screenshot", {}, "GUI_SCREENSHOT", False),
        ]
    ):
        identity = f"tool-{index}"
        rows.extend(
            [
                {
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": name,
                                "id": identity,
                                "input": inputs,
                            }
                        ]
                    }
                },
                {
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": identity,
                                "content": content,
                                "is_error": error,
                            }
                        ]
                    }
                },
            ]
        )
    event_path, timing_path = tmp_path / "events.jsonl", tmp_path / "timing.jsonl"
    event_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    timing_path.write_text(
        "".join(
            json.dumps(
                {
                    "line": i + 1,
                    "observed_at": (started_at + timedelta(seconds=i + 1)).isoformat(),
                }
            )
            + "\n"
            for i in range(len(rows))
        )
    )
    mutations = load_terminal_mutations(event_path, timing_path)
    assert [item.kind for item in mutations] == [
        "tool_call",
        "tool_result",
        "tool_call",
        "tool_result",
    ]
    states = build_terminal_states(
        mutations,
        recording_started_at=started_at,
        duration_seconds=8,
        columns=100,
        rows=40,
    )
    visible = states[-1].text
    assert (
        '[App tool] mcp__neighborhub_app__read_guide: {"activity_id": "craft"}'
        in visible
    )
    assert "带上围裙" in visible
    assert "[App result]" in visible
    assert "[error] 报名已关闭" in visible
    assert "image attachment; see trajectory" in visible
    assert "PRIVATE_BASE64" not in visible
    assert "GUI_SCREENSHOT" not in visible
    assert "$ mcp__" not in visible


def test_manual_recording_uses_actual_shell_observations_without_claude_files(
    tmp_path, monkeypatch
):
    from harbor.environments.lifeworld.terminal_recording import (
        load_manual_terminal_mutations,
    )
    from harbor.manual.trajectory import ManualTrajectoryWriter

    agent = tmp_path / "agent"
    writer = ManualTrajectoryWriter(
        agent_dir=agent, session_id="test", instruction="保存文件", interface="gui"
    )
    writer.record_shell(
        command="printf 'a\nb'",
        working_directory=None,
        stdout="a\nb",
        stderr="",
        return_code=0,
    )
    writer.record_shell(
        command="false",
        working_directory=None,
        stdout="",
        stderr="失败",
        return_code=1,
        failed=True,
    )
    writer.mark_complete()
    trajectory = json.loads((agent / "trajectory.json").read_text())
    mutations = load_manual_terminal_mutations(trajectory)
    assert [x.kind for x in mutations] == ["command", "result", "command", "result"]
    assert mutations[1].text == "a\nb"
    assert mutations[3].text == "[error] 失败"
    assert not (agent / "claude-code.events.jsonl").exists()
    output = tmp_path / "desktop"
    output.mkdir()
    (output / "recording.mp4").write_bytes(b"raw video")
    (output / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "started_at": "2026-09-15T00:00:00Z",
                "duration_seconds": 10,
            }
        )
    )
    composer = TerminalRecordingComposer(
        output_dir=output,
        agent_dir=agent,
        terminal_width=320,
        columns=80,
        rows=20,
        crf=35,
        timeout_sec=60,
        logger=logging.getLogger(__name__),
    )
    monkeypatch.setattr(
        composer,
        "_probe_video",
        lambda: dict(width=320, height=180, duration=10, fps=6),
    )
    monkeypatch.setattr(
        composer,
        "_run_ffmpeg",
        lambda *args: (output / "recording-with-terminal.mp4").write_bytes(b"composed"),
    )
    composer.compose()
    manifest = json.loads((output / "recording.json").read_text())
    assert manifest["terminal_panel"]["status"] == "complete"
    assert manifest["terminal_panel"]["event_count"] == 4
    assert (output / "recording.mp4").read_bytes() == b"raw video"


def test_manual_gui_only_does_not_encode_empty_terminal(tmp_path, monkeypatch):
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "trajectory.json").write_text(
        json.dumps({"agent": {"name": "human"}, "steps": []})
    )
    output = tmp_path / "desktop"
    output.mkdir()
    (output / "recording.mp4").write_bytes(b"raw")
    (output / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "started_at": "2026-09-15T00:00:00Z",
                "duration_seconds": 10,
            }
        )
    )
    composer = TerminalRecordingComposer(
        output_dir=output,
        agent_dir=agent,
        terminal_width=320,
        columns=80,
        rows=20,
        crf=35,
        timeout_sec=60,
        logger=logging.getLogger(__name__),
    )
    monkeypatch.setattr(
        composer,
        "_probe_video",
        lambda: dict(width=320, height=180, duration=10, fps=6),
    )
    monkeypatch.setattr(
        composer,
        "_run_ffmpeg",
        lambda *args: pytest.fail("GUI-only recording must not be encoded again"),
    )
    composer.compose()
    assert (
        json.loads((output / "recording.json").read_text())["terminal_panel"]["status"]
        == "not_needed"
    )


def test_manual_long_command_is_visible_from_controller_start_until_result():
    from harbor.environments.lifeworld.terminal_recording import (
        load_manual_terminal_mutations,
    )

    data = {
        "agent": {"name": "human"},
        "steps": [
            {
                "timestamp": "2026-09-15T00:01:00Z",
                "extra": {"command_started_at": "2026-09-15T00:00:02Z"},
                "tool_calls": [
                    {
                        "function_name": "Bash",
                        "tool_call_id": "c",
                        "arguments": {"command": "sleep 3600"},
                    }
                ],
                "observation": {
                    "results": [{"source_call_id": "c", "content": "finished"}]
                },
            }
        ],
    }
    mutations = load_manual_terminal_mutations(data)
    assert mutations[0].observed_at.second == 2
    assert mutations[1].observed_at.minute == 1
    data["steps"][0]["extra"]["command_started_at"] = "invalid"
    with pytest.raises(ValueError, match="start timestamp"):
        load_manual_terminal_mutations(data)


@pytest.mark.asyncio
async def test_cancelled_composition_reaps_encoder_before_return(tmp_path, monkeypatch):
    import asyncio
    import os
    import sys

    composer = TerminalRecordingComposer(
        output_dir=tmp_path,
        agent_dir=tmp_path,
        terminal_width=320,
        columns=80,
        rows=20,
        crf=30,
        timeout_sec=60,
        logger=logging.getLogger(__name__),
    )
    pidfile = tmp_path / "encoder.pid"

    def encode():
        try:
            composer._encode(
                [
                    sys.executable,
                    "-c",
                    "import os,time,pathlib;pathlib.Path("
                    + repr(str(pidfile))
                    + ").write_text(str(os.getpid()));time.sleep(60)",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except RuntimeError as error:
            assert str(error) == "terminal composition cancelled"

    monkeypatch.setattr(composer, "compose", encode)
    task = asyncio.create_task(composer.compose_async())
    async with asyncio.timeout(5):
        while not pidfile.exists():
            await asyncio.sleep(0.01)
    pid = int(pidfile.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(2):
            await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
