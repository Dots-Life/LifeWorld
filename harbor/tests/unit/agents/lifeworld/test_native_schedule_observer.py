"""Audit native facts without taking over a harness's scheduler or input."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ToolUseBlock,
    ToolResultBlock,
    UserMessage,
)

from harbor.models.trial.outcome import EvidenceFaultError
from harbor_cua.native_schedule_audit import NativeScheduleAudit
from harbor_cua.native_schedule_state import NativeScheduleObserver

NS = 1_000_000_000
BASE = int(datetime(2026, 10, 28, 9, tzinfo=UTC).timestamp()) * NS
DUE = BASE + 60 * NS


def rig(tmp_path):
    audit = NativeScheduleAudit(
        tmp_path / "native-scheduled-tasks.jsonl", "session", timezone="UTC"
    )
    observer = NativeScheduleObserver(
        audit.path, tmp_path / "native-wakeup-audit.jsonl"
    )
    return audit, observer


def test_missing_schedule_coverage_does_not_report_zero_missed_wakeups(tmp_path):
    _, observer = rig(tmp_path)
    # Other native harnesses can submit continuations without producing this
    # Claude schedule journal. Their lack of coverage is not a failure count.
    snapshot = observer.observe(DUE, final=True)
    assert snapshot["coverage"] == "not_observed"
    assert snapshot["coverage_scope"] == "native_schedule_events"
    for key in ("unconfirmed_count", "unattributed_triggers", "incomplete_plans"):
        assert snapshot[key] is None
        assert records(observer)[-1][key] is None
    assert snapshot["active"] == snapshot["overdue"] == []


def create(audit, identity="job-a", *, recurring=False):
    tool = "create-" + identity
    audit.observe(
        AssistantMessage(
            [ToolUseBlock(tool, "CronCreate", {"cron": "* * * * *"})], model="fixture"
        ),
        world_time_ns=BASE,
    )
    audit.observe(
        UserMessage(
            [ToolResultBlock(tool, "Created")],
            uuid="ack-" + identity,
            tool_use_result={"id": identity, "recurring": recurring, "durable": True},
        ),
        world_time_ns=BASE,
    )


def trigger(audit, identity, *, event="trigger", due=DUE, at=DUE, native_times=True):
    origin = {"kind": "task-notification", "subkind": "scheduled-trigger"}
    if identity is not None:
        origin["taskId"] = identity
        origin["scheduledForNs"] = due
    if native_times:
        origin["firedAtNs"] = at
        origin["injectedAtNs"] = at
    audit.observe(
        UserMessage("Scheduled prompt", uuid=event, origin=origin), world_time_ns=at
    )


def records(observer):
    return [json.loads(line) for line in observer.output.read_text().splitlines()]


def test_list_absence_tracks_only_unexpired_future_durable_one_shots(tmp_path):
    audit, observer = rig(tmp_path)
    future = BASE + 3600 * NS
    for identity, recurring, due in (
        ("future", False, future),
        ("recurring", True, future),
        ("early-jitter", False, BASE + 90 * NS),
        ("already-due", False, BASE),
    ):
        audit._record(
            "NATIVE_SCHEDULE_CONFIRMED",
            schedule_id=identity,
            cron="0 10 * * *",
            recurring=recurring,
            durable=True,
            next_due_world_wall_ns=due,
            world_time_ns=BASE,
        )
    for _ in range(2):
        audit._record("NATIVE_SCHEDULE_LIST", jobs=[], world_time_ns=BASE)
    snapshot = observer.observe(BASE)
    assert [row["schedule_id"] for row in snapshot["missing_future_jobs"]] == ["future"]
    assert (
        len(
            [
                row
                for row in records(observer)
                if row["state"] == "NATIVE_SCHEDULE_MISSING_FROM_LIST"
            ]
        )
        == 1
    )
    assert all(not job["cancelled"] for job in snapshot["active"])
    assert observer.failure is None


@pytest.mark.parametrize(
    "resolution", ["listed_again", "native_delete", "native_trigger"]
)
def test_future_list_absence_closes_on_explicit_native_evidence(tmp_path, resolution):
    audit, observer = rig(tmp_path)
    future = BASE + 3600 * NS
    audit._record(
        "NATIVE_SCHEDULE_CONFIRMED",
        schedule_id="future",
        cron="0 10 * * *",
        recurring=False,
        durable=True,
        next_due_world_wall_ns=future,
        world_time_ns=BASE,
    )
    audit._record("NATIVE_SCHEDULE_LIST", jobs=[], world_time_ns=BASE)
    assert len(observer.observe(BASE)["missing_future_jobs"]) == 1
    if resolution == "listed_again":
        audit._record(
            "NATIVE_SCHEDULE_LIST",
            jobs=[{"id": "future", "cron": "0 10 * * *"}],
            world_time_ns=BASE,
        )
    elif resolution == "native_delete":
        audit._record(
            "NATIVE_SCHEDULE_DELETE_CONFIRMED", schedule_id="future", world_time_ns=BASE
        )
    else:
        trigger(audit, "future", due=future, at=future)
    assert observer.observe(BASE)["missing_future_jobs"] == []
    resolved = [
        row
        for row in records(observer)
        if row["state"] == "NATIVE_SCHEDULE_LIST_ABSENCE_RESOLVED"
    ]
    assert len(resolved) == 1 and resolved[0]["reason"] == resolution


def test_unrelated_init_cannot_confirm_either_of_two_jobs(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    create(audit, "job-b")
    audit._record(
        "NATIVE_CLI_INIT", native_event_id="unrelated", world_time_ns=DUE + NS
    )
    snapshot = observer.observe(DUE + 61 * NS)
    assert snapshot["cli_inits"] == 1
    assert {row["schedule_id"] for row in snapshot["overdue"]} == {"job-a", "job-b"}
    assert all(row["evidence_status"] == "unconfirmed" for row in snapshot["overdue"])
    assert {row["state"] for row in records(observer)} == {
        "NATIVE_SCHEDULE_UNCONFIRMED"
    }


def test_trigger_proves_only_its_named_job_and_preserves_four_timestamps(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    create(audit, "job-b")
    confirmations = [
        json.loads(line)
        for line in audit.path.read_text().splitlines()
        if json.loads(line)["state"] == "NATIVE_SCHEDULE_CONFIRMED"
    ]
    assert [(row["schedule_id"], row["tool_use_id"]) for row in confirmations] == [
        ("job-a", "create-job-a"),
        ("job-b", "create-job-b"),
    ]
    trigger(audit, "job-a")
    snapshot = observer.observe(DUE + 61 * NS)
    assert [row["schedule_id"] for row in snapshot["overdue"]] == ["job-b"]
    accepted = next(
        row
        for row in records(observer)
        if row["state"] == "NATIVE_SCHEDULE_INPUT_OBSERVED"
    )
    assert accepted["scheduled_for_world_ns"] == DUE
    assert accepted["fired_world_ns"] == DUE
    assert accepted["session_injected_world_ns"] == DUE
    assert (
        datetime.fromisoformat(accepted["source_host_observed_at"]).tzinfo is not None
    )


def test_native_notification_without_identity_stays_unattributed(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    trigger(audit, None, native_times=False)
    snapshot = observer.observe(DUE + 61 * NS)
    assert snapshot["unattributed_triggers"] == 1
    assert snapshot["unconfirmed_count"] == 1
    row = next(
        row
        for row in records(observer)
        if row["state"] == "NATIVE_SCHEDULE_TRIGGER_UNCORRELATED"
    )
    assert row["fired_world_ns"] is None and row["session_injected_world_ns"] is None


def test_early_one_shot_does_not_become_overdue(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    trigger(audit, "job-a", at=DUE - 10 * NS)
    assert observer.observe(DUE + 61 * NS)["overdue"] == []


def test_recurring_receipt_does_not_confirm_later_occurrences(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit, recurring=True)
    trigger(audit, "job-a")
    second = DUE + 60 * NS
    snapshot = observer.observe(second + 1860 * NS + 1)
    assert [row["next_due_world_wall_ns"] for row in snapshot["overdue"]] == [second]
    # A late, explicit native receipt resolves exactly that occurrence.
    trigger(
        audit, "job-a", event="second-trigger", due=second, at=second + 1860 * NS + 2
    )
    assert observer.observe(None)["overdue"] == []
    assert any(
        row["state"] == "NATIVE_SCHEDULE_LATE_CONFIRMED" for row in records(observer)
    )


def test_recurring_notification_without_occurrence_cannot_fill_a_gap(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit, recurring=True)
    audit.observe(
        UserMessage(
            "Reminder",
            uuid="trigger",
            origin={
                "kind": "task-notification",
                "subkind": "scheduled-trigger",
                "taskId": "job-a",
            },
        ),
        world_time_ns=DUE,
    )
    snapshot = observer.observe(DUE + 1860 * NS + 1)
    assert snapshot["unattributed_triggers"] == snapshot["unconfirmed_count"] == 1


def test_delete_uses_correlated_request_even_when_ack_has_no_id(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    audit.observe(
        AssistantMessage(
            [ToolUseBlock("delete", "CronDelete", {"id": "job-a"})], model="fixture"
        ),
        world_time_ns=BASE,
    )
    audit.observe(
        UserMessage(
            [ToolResultBlock("delete", "Deleted")], tool_use_result={"deleted": True}
        ),
        world_time_ns=BASE,
    )
    assert observer.observe(DUE + 61 * NS)["overdue"] == []
    assert observer.observe(None)["active"] == []


def test_failed_delete_cannot_remove_the_watch(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    audit.observe(
        AssistantMessage(
            [ToolUseBlock("delete", "CronDelete", {"id": "job-a"})], model="fixture"
        )
    )
    audit.observe(
        UserMessage(
            [ToolResultBlock("delete", "Failed", is_error=True)],
            tool_use_result={"id": "job-a"},
        )
    )
    assert observer.observe(DUE + 61 * NS)["unconfirmed_count"] == 1


def test_list_does_not_erase_an_earlier_unverified_occurrence(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit, recurring=True)
    audit.observe(
        AssistantMessage([ToolUseBlock("list", "CronList", {})], model="fixture")
    )
    audit.observe(
        UserMessage(
            [ToolResultBlock("list", "Jobs")],
            tool_use_result={
                "jobs": [
                    {
                        "id": "job-a",
                        "cron": "* * * * *",
                        "recurring": True,
                        "durable": True,
                    }
                ]
            },
        ),
        world_time_ns=DUE + 1860 * NS + 1,
    )
    assert observer.observe(None)["overdue"][0]["next_due_world_wall_ns"] == DUE


def test_duplicate_native_event_is_idempotent_but_different_receipts_are_visible(
    tmp_path,
):
    audit, observer = rig(tmp_path)
    create(audit)
    trigger(audit, "job-a")
    trigger(audit, "job-a")
    trigger(audit, "job-a", event="duplicate-injection")
    observer.observe(DUE)
    states = [row["state"] for row in records(observer)]
    assert states.count("NATIVE_SCHEDULE_INPUT_OBSERVED") == 1
    assert states.count("NATIVE_SCHEDULE_DUPLICATE_TRIGGER") == 1


def test_incomplete_tail_waits_during_execution_and_fails_at_finalization(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    observer.observe(BASE)
    with audit.path.open("a") as stream:
        stream.write('{"state":')
    assert observer.observe(BASE)["audit_backlog"]
    with pytest.raises(EvidenceFaultError):
        observer.observe(BASE, final=True)


def test_different_session_or_replaced_journal_is_an_owned_fault(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    observer.observe(BASE)
    alien = NativeScheduleAudit(audit.path, "another-session")
    create(alien, "job-b")
    with pytest.raises(EvidenceFaultError):
        observer.observe(BASE)


async def test_foreground_health_monitors_schedules_without_idle_sleep(tmp_path):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment

    audit, _ = rig(tmp_path)
    create(audit)
    env = object.__new__(LifeWorldCuaEnvironment)
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    env._host_carrier = None
    env._capture_native_clock = AsyncMock()
    env._native = SimpleNamespace(
        status=AsyncMock(
            return_value={"state": "ready", "epoch_ns": BASE, "now_ns": 122 * NS}
        )
    )
    await env._require_native_runtime()
    rows = [
        json.loads(line)
        for line in (tmp_path / "native-wakeup-audit.jsonl").read_text().splitlines()
    ]
    assert rows[0]["state"] == "NATIVE_SCHEDULE_UNCONFIRMED"
    assert env._native.status.await_count == 1


def test_finalization_ingests_remaining_events_without_a_world_poll(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit)
    observer.observe(BASE)
    trigger(audit, "job-a")
    snapshot = observer.observe(None, final=True)
    assert snapshot["overdue"] == []
    assert records(observer)[-1]["state"] == "NATIVE_SCHEDULE_AUDIT_FINAL"


def test_trigger_before_plan_ack_is_reconciled_from_native_identities(tmp_path):
    audit, observer = rig(tmp_path)
    trigger(audit, "job-a")
    assert observer.observe(DUE)["unattributed_triggers"] == 1
    create(audit)
    snapshot = observer.observe(DUE)
    assert snapshot["unattributed_triggers"] == 0
    assert snapshot["unconfirmed_count"] == 0
    assert any(row.get("plan_observed_after_trigger") for row in records(observer))


def test_long_empty_interval_uses_bounded_work_and_bounded_recent_context(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit, recurring=True)
    now = BASE + 24 * 3600 * NS
    first = observer.observe(now)
    assert first["audit_backlog"] and first["unconfirmed_count"] == 64
    second = observer.observe(now)
    assert second["unconfirmed_count"] == 128
    assert len(second["overdue"]) == len(observer.unconfirmed) == 64


def test_cron_boundary_does_not_round_nanoseconds_into_the_next_minute():
    from harbor_cua.native_schedule_audit import cron_next_occurrence

    assert cron_next_occurrence("* * * * *", DUE - 1, "UTC") == DUE
    assert cron_next_occurrence("* * * * *", DUE, "UTC") == DUE + 60 * NS
    assert cron_next_occurrence("0/5 * * * *", BASE, "UTC") == BASE + 300 * NS
    assert cron_next_occurrence("0 9 * * 1-7", BASE, "UTC") == BASE + 86400 * NS


async def test_terminal_audit_reuses_the_captured_final_status(tmp_path, monkeypatch):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from harbor.environments.lifeworld import setup_diagnostics

    audit, _ = rig(tmp_path)
    create(audit)
    env = object.__new__(LifeWorldCuaEnvironment)
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    env._stop_desktop_recording = AsyncMock()
    env._participant_services = []
    captured = AsyncMock(return_value={"epoch_ns": BASE, "now_ns": 122 * NS})
    monkeypatch.setattr(setup_diagnostics, "capture_runtime_terminal", captured)
    await env.after_agent_execution()
    rows = [
        json.loads(line)
        for line in (tmp_path / "native-wakeup-audit.jsonl").read_text().splitlines()
    ]
    assert rows[0]["state"] == "NATIVE_SCHEDULE_UNCONFIRMED"
    assert rows[-1]["state"] == "NATIVE_SCHEDULE_AUDIT_FINAL"
    assert rows[-1]["world_time_ns"] == BASE + 122 * NS
    captured.assert_awaited_once_with(env)


def test_native_delete_result_without_id_keeps_its_source_time():
    from harbor_cua.stdio_transport import RemoteStdioTransport

    assert RemoteStdioTransport._needs_schedule_world_time(
        {
            "type": "user",
            "uuid": "delete-result",
            "tool_use_result": {"deleted": True},
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "delete",
                        "content": "Deleted",
                    }
                ],
            },
        }
    )


def test_incomplete_creation_keeps_coverage_partial(tmp_path):
    audit, observer = rig(tmp_path)
    audit.observe(
        AssistantMessage(
            [ToolUseBlock("create", "CronCreate", {"cron": "* * * * *"})],
            model="fixture",
        ),
        world_time_ns=BASE,
    )
    audit.observe(
        UserMessage([ToolResultBlock("create", "Created")], tool_use_result={}),
        world_time_ns=BASE,
    )
    snapshot = observer.observe(DUE + 61 * NS)
    assert snapshot["coverage"] == "partial"
    assert snapshot["incomplete_plans"] == 1
    assert snapshot["active"] == []
    assert snapshot["overdue"] == []


def test_child_init_is_not_recorded_as_the_main_session(tmp_path):
    from claude_agent_sdk import SystemMessage

    audit, observer = rig(tmp_path)
    create(audit)
    audit.observe(
        SystemMessage(subtype="init", data={"session_id": "child", "uuid": "init"}),
        world_time_ns=DUE,
    )
    snapshot = observer.observe(DUE + 61 * NS)
    assert snapshot["cli_inits"] == 0
    assert snapshot["unconfirmed_count"] == 1


def test_audit_directory_failure_has_an_owned_evidence_error(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file")
    audit = NativeScheduleAudit(blocker / "audit.jsonl", "session")
    with pytest.raises(EvidenceFaultError, match="could not be persisted"):
        audit._record("NATIVE_CLI_INIT")


def test_native_session_turn_consumes_unambiguous_one_shot_and_clears_ledger(tmp_path):
    from claude_agent_sdk import ResultMessage
    from harbor_cua.native_schedule_ledger import claude_ledger

    audit, observer = rig(tmp_path)
    create(audit, "job-a", recurring=False)
    audit.observe(
        ResultMessage(
            subtype="success",
            duration_ms=1000,
            duration_api_ms=500,
            is_error=False,
            num_turns=1,
            session_id="session",
            uuid="res-1",
            result="Checked mail.",
        ),
        world_time_ns=DUE + 15 * NS,
        turn_source="native_session",
        turn_init_world_time_ns=DUE + NS,
    )
    snapshot = observer.observe(DUE + 20 * NS)
    assert snapshot["unconfirmed_count"] == 0
    assert snapshot["overdue"] == []
    assert snapshot["active"][0]["next_due_world_wall_ns"] is None
    ledger = claude_ledger(tmp_path, DUE + 20 * NS)
    assert ledger["active"] == []
    assert ledger["fired"] == 1


def test_host_input_or_overlapping_jobs_do_not_consume_via_native_session_turn(tmp_path):
    from claude_agent_sdk import ResultMessage

    audit, observer = rig(tmp_path)
    create(audit, "job-a", recurring=False)
    audit.observe(
        ResultMessage(
            subtype="success",
            duration_ms=1000,
            duration_api_ms=500,
            is_error=False,
            num_turns=1,
            session_id="session",
            uuid="res-host",
            result="Replied to user.",
        ),
        world_time_ns=DUE + 10 * NS,
        turn_source="host_input",
        turn_init_world_time_ns=DUE + NS,
    )
    audit.observe(
        ResultMessage(
            subtype="success",
            duration_ms=1000,
            duration_api_ms=500,
            is_error=False,
            num_turns=1,
            session_id="session",
            uuid="res-task",
            result="Handled bg task.",
        ),
        world_time_ns=DUE + 12 * NS,
        turn_source="native_task_notification",
        turn_init_world_time_ns=DUE + 2 * NS,
    )
    assert observer.observe(DUE + 61 * NS)["unconfirmed_count"] == 1

    # Overlapping due windows: two jobs due at the same instant stay unconfirmed.
    audit2 = NativeScheduleAudit(
        tmp_path / "overlap.jsonl", "session", timezone="UTC"
    )
    observer2 = NativeScheduleObserver(
        audit2.path, tmp_path / "overlap-wakeup.jsonl"
    )
    create(audit2, "job-a", recurring=False)
    create(audit2, "job-b", recurring=False)
    audit2.observe(
        ResultMessage(
            subtype="success",
            duration_ms=1000,
            duration_api_ms=500,
            is_error=False,
            num_turns=1,
            session_id="session",
            uuid="res-ambig",
            result="Ambiguous.",
        ),
        world_time_ns=DUE + 10 * NS,
        turn_source="native_session",
        turn_init_world_time_ns=DUE + NS,
    )
    assert observer2.observe(DUE + 61 * NS)["unconfirmed_count"] == 2


def test_native_session_turn_advances_recurring_with_jitter_and_late_confirms(tmp_path):
    from claude_agent_sdk import ResultMessage

    audit, observer = rig(tmp_path)
    audit._record(
        "NATIVE_SCHEDULE_CONFIRMED",
        schedule_id="rec-1",
        cron="3,13,23,33,43,53 * * * *",
        recurring=True,
        durable=False,
        next_due_world_wall_ns=DUE,
        world_time_ns=BASE,
    )
    # Recurring job fires with +226s CLI jitter.
    audit.observe(
        ResultMessage(
            subtype="success",
            duration_ms=1000,
            duration_api_ms=500,
            is_error=False,
            num_turns=1,
            session_id="session",
            uuid="res-rec-1",
            result="Polled.",
        ),
        world_time_ns=DUE + 240 * NS,
        turn_source="native_session",
        turn_init_world_time_ns=DUE + 226 * NS,
    )
    snap = observer.observe(DUE + 250 * NS)
    assert snap["unconfirmed_count"] == 0
    assert snap["active"][0]["next_due_world_wall_ns"] > DUE

    # Late confirmation after a slow one-shot turn (>60s).
    audit2 = NativeScheduleAudit(
        tmp_path / "late.jsonl", "session", timezone="UTC"
    )
    observer2 = NativeScheduleObserver(
        audit2.path, tmp_path / "late-wakeup.jsonl"
    )
    create(audit2, "slow-job", recurring=False)
    assert observer2.observe(DUE + 70 * NS)["unconfirmed_count"] == 1
    audit2.observe(
        ResultMessage(
            subtype="success",
            duration_ms=75000,
            duration_api_ms=50000,
            is_error=False,
            num_turns=3,
            session_id="session",
            uuid="res-slow",
            result="Done slowly.",
        ),
        world_time_ns=DUE + 76 * NS,
        turn_source="native_session",
        turn_init_world_time_ns=DUE + NS,
    )
    snap2 = observer2.observe(DUE + 80 * NS)
    assert snap2["unconfirmed_count"] == 0
    assert snap2["overdue"] == []
    assert any(
        row["state"] == "NATIVE_SCHEDULE_LATE_CONFIRMED"
        for row in records(observer2)
    )


def test_cron_list_absence_after_due_consumes_one_shot(tmp_path):
    audit, observer = rig(tmp_path)
    create(audit, "job-a", recurring=False)
    audit._record("NATIVE_SCHEDULE_LIST", jobs=[], world_time_ns=DUE + 20 * NS)
    snap = observer.observe(DUE + 70 * NS)
    assert snap["unconfirmed_count"] == 0
    assert snap["overdue"] == []
    assert snap["active"][0]["next_due_world_wall_ns"] is None
    assert any(
        row["state"] == "NATIVE_SCHEDULE_CONSUMED_BY_LIST"
        for row in records(observer)
    )
