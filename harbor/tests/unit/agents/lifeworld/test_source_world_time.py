import json
from types import SimpleNamespace

import pytest

from harbor.agents.lifeworld.claude import LifeWorldClaude
from harbor.agents.lifeworld.events import ClaudeObservationReader, EVENTS_FILENAME
from harbor.agents.lifeworld.source_time import source_timing, world_iso
from harbor.agents.lifeworld.trajectory import write_trajectory
from harbor.models.trial.outcome import EvaluatorFaultError


def test_nanoseconds_never_round_into_a_future_world_second():
    assert world_iso(1_790_000_000_999_999_999).endswith(".999999999+00:00")
    assert (
        world_iso(1_790_000_000_000_000_000).split(".")[0]
        == world_iso(1_790_000_000_999_999_999).split(".")[0]
    )


def test_host_only_receipt_is_not_accepted_as_world_time():
    with pytest.raises(EvaluatorFaultError):
        source_timing({"line": 1, "observed_at": "2026-09-21T00:00:00Z"})


@pytest.mark.asyncio
async def test_formal_world_profile_requires_native_time_provider_before_setup(
    tmp_path,
):
    agent = LifeWorldClaude(logs_dir=tmp_path, model_name="fixture")
    with pytest.raises(EvaluatorFaultError, match="native process/time"):
        await agent.setup(SimpleNamespace())


def test_final_source_drain_rejects_unstamped_steps(tmp_path):
    (tmp_path / "claude-code.events.jsonl").write_text(
        '{"type":"user","message":{"content":"hello"}}\n'
    )
    reader = ClaudeObservationReader(tmp_path)
    reader.sync()  # Live mirroring can still be receiving the separate sidecar.
    with pytest.raises(EvaluatorFaultError, match="World timestamps"):
        reader.sync(final=True)


def test_source_time_survives_empty_tool_output_and_differs_from_host_time(tmp_path):
    rows = [
        {"type": "system", "subtype": "init"},
        {"type": "user", "message": {"content": "Read the page."}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call",
                        "name": "Bash",
                        "input": {"command": "true"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call",
                        "content": "",
                        "is_error": False,
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Done."}]},
        },
    ]
    source = tmp_path / "claude-code.events.jsonl"
    source.write_text("".join(json.dumps(row) + "\n" for row in rows))
    stamps = [
        {
            "line": index,
            "world_time": f"2026-09-01T08:30:0{index}+08:00",
            "host_observed_at": f"2026-09-21T00:00:0{index}Z",
            "source_id": f"kernel-output-{index}",
        }
        for index in range(1, len(rows) + 1)
    ]
    (tmp_path / "claude-code.events.timing.jsonl").write_text(
        "".join(json.dumps(stamp) + "\n" for stamp in stamps)
    )
    reader = ClaudeObservationReader(tmp_path, complete_on_result=False)
    reader.sync(final=True)
    assert reader.line == len(
        rows
    )  # The native system/init also has a checked footprint.
    events = [
        json.loads(line)
        for line in (tmp_path / EVENTS_FILENAME).read_text().splitlines()
    ]
    assert events[0]["observed_at"] == stamps[1]["world_time"]
    assert events[2]["data"]["output"] == ""
    write_trajectory(
        tmp_path, harness="claude-code", version="2.1.170", model="fixture"
    )
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert trajectory["steps"][0]["timestamp"] == stamps[1]["world_time"]
    assert (
        trajectory["steps"][0]["extra"]["host_observed_at"]
        == stamps[1]["host_observed_at"]
    )
    assert trajectory["steps"][1]["extra"]["tool_result_at"] == stamps[3]["world_time"]
