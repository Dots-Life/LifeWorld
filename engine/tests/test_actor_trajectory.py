from __future__ import annotations

import json

import pytest

from lifeworld.actors.trajectory import ActorTrajectoryLedger


def _event(external_event_id: str, text: str) -> dict:
    return {
        "external_event_id": external_event_id,
        "observed_at": "2026-01-01T00:00:01+08:00",
        "kind": "assistant",
        "data": {"message": {"content": [{"type": "text", "text": text}]}},
    }


def test_trajectory_ledger_is_durable_idempotent_and_bounded(tmp_path):
    journal = tmp_path / "actor-trajectory.jsonl"
    ledger = ActorTrajectoryLedger()
    ledger.bind(journal)

    result = ledger.append(
        [_event("event-1", "first"), _event("event-2", "second")],
        source_id="harbor",
        ingested_world_sec=7,
    )
    assert result == {"accepted": 2, "high_water_sequence": 2}
    assert ledger.append(
        [_event("event-1", "first"), _event("event-2", "second")],
        source_id="harbor",
        ingested_world_sec=8,
    ) == {"accepted": 0, "high_water_sequence": 2}

    restored = ActorTrajectoryLedger()
    restored.bind(journal)
    assert [row["sequence"] for row in restored.all_events()] == [1, 2]
    context = restored.bounded_context(event_limit=1, character_limit=4096)
    assert [row["external_event_id"] for row in context["events"]] == ["event-2"]
    assert context["event_count"] == 2
    assert context["included_count"] == 1
    assert context["omitted_prefix_count"] == 1
    assert len(context["omitted_prefix_sha256"]) == 64


def test_trajectory_ledger_rejects_a_duplicate_id_atomically(tmp_path):
    ledger = ActorTrajectoryLedger()
    ledger.bind(tmp_path / "actor-trajectory.jsonl")

    with pytest.raises(ValueError, match="repeats external id"):
        ledger.append(
            [_event("same", "one"), _event("same", "two")],
            source_id="harbor",
            ingested_world_sec=0,
        )

    assert ledger.count == 0
    assert (tmp_path / "actor-trajectory.jsonl").read_text() == ""


def test_trajectory_ledger_rejects_conflicting_retry_and_server_fields(tmp_path):
    ledger = ActorTrajectoryLedger()
    ledger.bind(tmp_path / "actor-trajectory.jsonl")
    ledger.append(
        [_event("event-1", "original")],
        source_id="harbor",
        ingested_world_sec=1,
    )

    with pytest.raises(ValueError, match="conflicts with the durable event"):
        ledger.append(
            [_event("event-1", "different")],
            source_id="harbor",
            ingested_world_sec=2,
        )
    with pytest.raises(ValueError, match="conflicts with the durable event"):
        ledger.append(
            [_event("event-1", "original")],
            source_id="different-controller",
            ingested_world_sec=2,
        )
    with pytest.raises(ValueError, match="server-owned fields"):
        ledger.append(
            [{**_event("event-2", "forged"), "sequence": 99}],
            source_id="harbor",
            ingested_world_sec=2,
        )

    assert ledger.count == 1


@pytest.mark.parametrize(
    "contents",
    [
        "\n",
        "{not-json}\n",
        json.dumps({"sequence": 2, "external_event_id": "event-1"}) + "\n",
    ],
)
def test_trajectory_ledger_fails_closed_on_malformed_journal(tmp_path, contents):
    journal = tmp_path / "actor-trajectory.jsonl"
    journal.write_text(contents)

    with pytest.raises(RuntimeError):
        ActorTrajectoryLedger().bind(journal)


@pytest.mark.parametrize("timestamp", [None, "", "2026-01-01T00:00:00", "not-a-time"])
def test_new_observations_require_a_world_timestamp_atomically(tmp_path, timestamp):
    ledger = ActorTrajectoryLedger()
    ledger.bind(tmp_path / "steps.jsonl")
    value = {**_event("new", "message"), "observed_at": timestamp}
    with pytest.raises(ValueError):
        ledger.append(
            [_event("first", "valid"), value], source_id="harbor", ingested_world_sec=1
        )
    assert ledger.count == 0
    assert (tmp_path / "steps.jsonl").read_text() == ""


def test_ingestion_time_never_replaces_the_source_world_time(tmp_path):
    ledger = ActorTrajectoryLedger()
    ledger.bind(tmp_path / "steps.jsonl")
    event = _event("step", "message")
    ledger.append([event], source_id="harbor", ingested_world_sec=600)
    ledger.append([event], source_id="harbor", ingested_world_sec=1200)
    stored = ledger.all_events()[0]
    assert stored["observed_at"] == event["observed_at"]
    assert stored["ingested_world_sec"] == 600
    with pytest.raises(ValueError, match="conflicts"):
        ledger.append(
            [{**event, "observed_at": "2026-01-01T00:00:02+08:00"}],
            source_id="harbor",
            ingested_world_sec=1200,
        )


def test_actor_rejects_host_time_outside_its_world_and_preserves_subseconds(tmp_path):
    from lifeworld.actors import ActorRuntime
    from lifeworld.core.world import World

    world = World(seed=93)
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    runtime.bind_trajectory_journal(tmp_path / "steps.jsonl")
    event = {
        **_event("step", "message"),
        "observed_at": "2026-01-01T00:00:00.999999999+08:00",
    }
    runtime.append_agent_trajectory([event], source_id="harbor")
    past, future = "2025-12-31T00:00:00+08:00", "2026-09-21T00:00:00+08:00"
    with pytest.raises(ValueError, match="World timeline"):
        runtime.append_agent_trajectory(
            [{**event, "external_event_id": past, "observed_at": past}],
            source_id="harbor",
        )
    # A later observation and everything after it wait for a later cut.
    assert runtime.append_agent_trajectory(
        [
            {**event, "external_event_id": future, "observed_at": future},
            {**event, "external_event_id": "later-now"},
        ],
        source_id="harbor",
    ) == {"accepted": 0, "high_water_sequence": 1, "deferred": 2}
    assert runtime.trajectory.count == 1


def test_invalid_later_journal_row_does_not_publish_a_partial_restore(tmp_path):
    path = tmp_path / "steps.jsonl"
    ledger = ActorTrajectoryLedger()
    ledger.bind(path)
    ledger.append([_event("step", "message")], source_id="harbor", ingested_world_sec=1)
    with path.open("a") as stream:
        stream.write(json.dumps({"sequence": 2}) + "\n")
    recovered = ActorTrajectoryLedger()
    with pytest.raises(RuntimeError):
        recovered.bind(path)
    assert recovered.count == recovered.high_water_sequence == 0


@pytest.mark.parametrize("future_field", ["observed_at", "ingested_world_sec"])
def test_world_rejects_future_restore_before_publishing_any_rows(
    tmp_path, future_field
):
    from lifeworld.actors import ActorRuntime
    from lifeworld.core.world import World

    path = tmp_path / "steps.jsonl"
    row = {
        **_event("step", "message"),
        "observed_at": "2026-01-01T00:00:00+08:00",
        "sequence": 1,
        "source_id": "harbor",
        "ingested_world_sec": 0,
    }
    future = {
        **row,
        future_field: "2026-01-01T00:00:01+08:00"
        if future_field == "observed_at"
        else 1,
    }
    path.write_text(json.dumps(future) + "\n")
    world = World(seed=93)
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    with pytest.raises(ValueError, match="World timeline"):
        runtime.bind_trajectory_journal(path)
    assert runtime.trajectory.count == runtime.trajectory.high_water_sequence == 0
    # A rejected journal did not become the bound, idempotently accepted path.
    path.write_text(json.dumps(row) + "\n")
    runtime.bind_trajectory_journal(path)
    assert runtime.trajectory.all_events() == [row]


def test_metadata_and_actor_evidence_wait_for_complete_ledger_append(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from lifeworld.actors import ActorRuntime
    from lifeworld.core.world import World

    world = World(seed=93)
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    ledger = runtime.trajectory
    ledger.bind(tmp_path / "steps.jsonl")
    published, release, reading = Event(), Event(), Event()

    class PausingList(list):
        def append(self, value):
            super().append(value)
            published.set()
            assert release.wait(3)

    ledger._events = PausingList()

    def evidence():
        reading.set()
        return runtime.evidence()

    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(
            ledger.append,
            [_event("one", "hello")],
            source_id="harbor",
            ingested_world_sec=1,
        )
        try:
            assert published.wait(3)
            result = pool.submit(evidence)
            assert reading.wait(3)
            assert not result.done()
        finally:
            release.set()
        writing.result(timeout=3)
        view = result.result(timeout=3)
    assert view["trajectory_event_count"] == view["trajectory_high_water_sequence"] == 1
    assert ledger.metadata() == {"event_count": 1, "high_water_sequence": 1}
