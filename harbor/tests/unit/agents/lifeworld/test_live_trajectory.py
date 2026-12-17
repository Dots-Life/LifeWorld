import json
from pathlib import Path

import pytest

from harbor.agents.lifeworld.adapters import (
    LifeWorldCodex,
    LifeWorldOpenCode,
    LifeWorldOpenHands,
)
from harbor.agents.lifeworld.configuration import VERSIONS
from harbor.agents.lifeworld.events import ObservationWriter
from harbor.agents.lifeworld.trajectory import write_trajectory
from harbor.agents.lifeworld.trajectory import TrajectoryState
from harbor.environments.lifeworld.terminal_recording import (
    load_observation_terminal_mutations,
)

AT = "2026-09-20T10:00:00Z"


def test_incremental_projection_skips_unchanged_history_and_matches_full_export(
    tmp_path, monkeypatch
):
    state = TrajectoryState()
    writer = ObservationWriter(tmp_path, harness="claude-code")
    options = dict(harness="claude-code", version="2.1.170", model="fixture")
    append(writer, "first", "assistant_message", {"text": "First"})
    write_trajectory(tmp_path, state=state, **options)
    target = tmp_path / "trajectory.json"
    unchanged = target.stat().st_mtime_ns
    read = Path.open

    def fail_history_read(path, *args, **kwargs):
        if path.name == "agent-observations.jsonl":
            raise AssertionError("unchanged history was opened")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_history_read)
        write_trajectory(tmp_path, state=state, **options)
    assert target.stat().st_mtime_ns == unchanged
    append(writer, "second", "assistant_message", {"text": "Second"})
    write_trajectory(tmp_path, state=state, **options)
    incremental = target.read_bytes()
    write_trajectory(tmp_path, **options)
    assert target.read_bytes() == incremental
    assert len(state.steps) == 2 and state.offset > 0


def append(writer, identity, kind, data):
    writer.append(event_id=identity, kind=kind, data=data, observed_at=AT)


@pytest.mark.parametrize(
    "adapter", [LifeWorldCodex, LifeWorldOpenCode, LifeWorldOpenHands]
)
def test_live_sync_publishes_visible_atif_and_images_without_finalizing(
    tmp_path, adapter
):
    agent = adapter(logs_dir=tmp_path, model_name="fixture")
    writer = agent._reader.writer
    append(writer, "message", "assistant_message", {"text": "Opening the document"})
    agent.sync_observations()
    target = tmp_path / "trajectory.json"
    assert json.loads(target.read_text())["extra"] == {"run_complete": False}
    unchanged = target.stat().st_mtime_ns
    agent.sync_observations()
    assert target.stat().st_mtime_ns == unchanged
    append(
        writer,
        "call",
        "tool_call",
        {"call_id": "one", "name": "screenshot", "arguments": {}},
    )
    agent.sync_observations()
    pending = json.loads(target.read_text())["steps"][-1]
    assert pending["tool_calls"][0]["function_name"] == "screenshot"
    assert "observation" not in pending
    append(
        writer,
        "result",
        "tool_result",
        {
            "call_id": "one",
            "is_error": True,
            "output": {
                "content": [{"type": "image", "mimeType": "image/png", "data": "YWJj"}]
            },
        },
    )
    agent.sync_observations()
    trajectory = json.loads(target.read_text())
    step = trajectory["steps"][-1]
    assert step["extra"]["tool_result_is_error"] is True
    image = tmp_path / step["observation"]["results"][0]["content"][0]["source"]["path"]
    assert image.read_bytes() == b"abc"
    original_image = image.stat().st_mtime_ns
    append(writer, "final", "run_complete", {"message": "Done"})
    agent.sync_observations()
    trajectory = json.loads(target.read_text())
    assert trajectory["extra"] == {"run_complete": True}
    assert trajectory["steps"][-1]["message"] == "Done"
    assert image.stat().st_mtime_ns == original_image
    assert not (tmp_path.parent / "result.json").exists()


def test_native_live_sync_waits_for_full_line_and_controller_receipt(tmp_path):
    agent = LifeWorldCodex(logs_dir=tmp_path, model_name="fixture")
    raw = (
        json.dumps(
            {
                "method": "item/completed",
                "params": {"item": {"type": "agentMessage", "text": "Working"}},
            }
        )
        + "\n"
    )
    events = tmp_path / "native-events.jsonl"
    events.write_text(raw[:-1])
    agent.sync_observations()
    assert not (tmp_path / "trajectory.json").exists()
    events.write_text(raw)
    agent.sync_observations()
    assert not (tmp_path / "trajectory.json").exists()
    (tmp_path / "native-events.timing.jsonl").write_text(
        json.dumps(
            {
                "line": 1,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "fixture-source",
            }
        )
        + "\n"
    )
    agent.sync_observations()
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert trajectory["steps"][0]["timestamp"] == AT
    assert trajectory["steps"][0]["message"] == "Working"
    assert trajectory["extra"]["run_complete"] is False


@pytest.mark.parametrize("fail_replace", [False, True])
def test_atif_publication_is_atomic_and_cleans_temporary_files(
    tmp_path, monkeypatch, fail_replace
):
    writer = ObservationWriter(tmp_path, harness="codex")
    append(writer, "first", "assistant_message", {"text": "First"})
    options = dict(harness="codex", version="0.153.4", model="fixture")
    write_trajectory(tmp_path, **options)
    target = tmp_path / "trajectory.json"
    before = target.read_bytes()
    append(writer, "second", "assistant_message", {"text": "Second"})
    replace = Path.replace

    def inspect_replace(source, destination):
        assert target.read_bytes() == before
        assert json.loads(source.read_text())["steps"][-1]["message"] == "Second"
        if fail_replace:
            raise OSError("publication failed")
        return replace(source, destination)

    monkeypatch.setattr(Path, "replace", inspect_replace)
    if fail_replace:
        with pytest.raises(OSError, match="publication failed"):
            write_trajectory(tmp_path, **options)
        assert target.read_bytes() == before
    else:
        write_trajectory(tmp_path, **options)
        assert json.loads(target.read_text())["steps"][-1]["message"] == "Second"
    assert not list(tmp_path.glob(".trajectory-*.tmp"))


@pytest.mark.parametrize(
    "separator", ["\u0085", "\u2028", "\u2029"], ids=["NEL", "LS", "PS"]
)
def test_openhands_document_output_preserves_unicode_record_content(
    tmp_path, separator
):
    output = "第一页" + separator + "第二页"
    events = [
        {
            "kind": "ActionEvent",
            "tool_name": "terminal",
            "tool_call_id": "read-document",
            "action": {"kind": "TerminalAction", "command": "cat document.txt"},
        },
        {
            "kind": "ObservationEvent",
            "tool_name": "terminal",
            "tool_call_id": "read-document",
            "observation": {"content": [{"type": "text", "text": output}]},
        },
    ]
    (tmp_path / "native-events.jsonl").write_text(
        "".join(
            json.dumps(
                {"method": "event", "params": {"event": row}}, ensure_ascii=False
            )
            + "\n"
            for row in events
        ),
        encoding="utf-8",
    )
    (tmp_path / "native-events.timing.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "line": i,
                    "world_time": AT,
                    "host_observed_at": AT,
                    "source_id": "pdf",
                }
            )
            + "\n"
            for i in (1, 2)
        )
    )
    agent = LifeWorldOpenHands(logs_dir=tmp_path, model_name="fixture")
    agent.sync_observations()
    agent.sync_observations()
    path = agent._reader.writer.path
    before = path.read_bytes()
    assert separator.encode() in before
    assert before.count(b"\n") == 2
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    (step,) = trajectory["steps"]
    assert step["observation"]["results"][0]["content"] == output
    assert step["extra"]["tool_result_host_observed_at"] == AT
    assert [row.text for row in load_observation_terminal_mutations(path)] == [
        "cat document.txt",
        output,
    ]
    # Recovery must retain the complete record and its deduplication identity.
    replay = ObservationWriter(tmp_path, harness="codex")
    record = json.loads(before.split(b"\n")[1])
    replay.append(
        event_id=record["external_event_id"],
        kind=record["kind"],
        data=record["data"],
        observed_at=record["observed_at"],
    )
    assert path.read_bytes() == before


@pytest.mark.parametrize("tail", [b'{"incomplete":', b'{"malformed":]}\n', b"\xff\n"])
def test_observation_snapshot_readers_reject_corruption_without_replacing_atif(
    tmp_path, tail
):
    writer = ObservationWriter(tmp_path, harness="codex")
    append(writer, "message", "assistant_message", {"text": "Visible message"})
    options = dict(
        harness="openhands-sdk", version=VERSIONS["openhands-sdk"], model="fixture"
    )
    write_trajectory(tmp_path, **options)
    published = (tmp_path / "trajectory.json").read_bytes()
    writer.path.write_bytes(writer.path.read_bytes() + tail)
    with pytest.raises(ValueError):
        ObservationWriter(tmp_path, harness="codex")
    with pytest.raises(ValueError):
        write_trajectory(tmp_path, **options)
    with pytest.raises(ValueError):
        load_observation_terminal_mutations(writer.path)
    assert (tmp_path / "trajectory.json").read_bytes() == published
