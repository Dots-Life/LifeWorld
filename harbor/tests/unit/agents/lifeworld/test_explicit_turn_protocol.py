"""An ordinary user answer never claims ownership of agent completion."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

import pytest
import json

from harbor_cua.explicit_turn import (
    ExplicitTurnProtocol,
    InterimDelivery,
)


@asynccontextmanager
async def admitted_user_interaction(_identity):
    yield


def native_clock():
    return SimpleNamespace(clock=SimpleNamespace(operation=admitted_user_interaction))


def test_fast_forward_rate_uses_total_host_time_not_one_heartbeat_interval():
    from harbor.environments.lifeworld.environment import _fast_forward_progress

    previous = {
        "status": "captured",
        "world_now_ns": 100,
        "clock": {
            "fast_forward_ns": 10,
            "world_settlements": 1,
            "unchanged_world_cuts": 2,
            "paced_world_deferrals": 3,
            "grants": 4,
        },
    }
    current = {
        "status": "captured",
        "world_now_ns": 1_000,
        "clock": {
            "fast_forward_ns": 30,
            "world_settlements": 3,
            "unchanged_world_cuts": 8,
            "paced_world_deferrals": 13,
            "grants": 24,
        },
    }

    progress = _fast_forward_progress(
        current,
        start_world_ns=0,
        previous=previous,
        total_host_elapsed_ns=100,
        host_interval_ns=10,
    )

    assert progress["world_advance_ns"] == 1_000
    assert progress["world_advance_ns_delta"] == 900
    assert progress["world_to_host_ratio"] == 10
    assert progress["world_to_host_interval_ratio"] == 90
    assert progress["world_settlements_delta"] == 2
    assert progress["unchanged_world_cuts_delta"] == 6
    assert progress["paced_world_deferrals_delta"] == 10
    assert progress["grants_delta"] == 20


@pytest.mark.asyncio
async def test_lifeworld_user_answer_cannot_set_terminal_state(tmp_path):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from harbor_cua.user_interaction import user_interaction

    env = object.__new__(LifeWorldCuaEnvironment)
    env._native = native_clock()
    env._kwargs = {}
    env._engine = SimpleNamespace(
        request_privileged=AsyncMock(
            return_value={"reply": "Please continue", "asked_count": 1}
        )
    )
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    with user_interaction("session", "question"):
        assert await env.answer_user_question("Which day?") == "Please continue"
    assert env._engine.request_privileged.call_args.args[1] == "/ask_user"
    assert not (tmp_path / "agent-termination.json").exists()
    await env.record_agent_termination("DONE")
    receipt = json.loads((tmp_path / "agent-termination.json").read_text())
    assert receipt["action"] == "DONE" and receipt["source"] == "agent"
    env._engine.request_privileged.assert_awaited_once()


def test_only_an_exact_final_line_authorizes_terminal_completion():
    assert ExplicitTurnProtocol.terminal_action("Verified.\n[DONE]") == "DONE"
    assert ExplicitTurnProtocol.terminal_action("Impossible.\n[INFEASIBLE]") == "FAIL"
    assert ExplicitTurnProtocol.terminal_action("I will not use [DONE] yet.") is None
    assert (
        ExplicitTurnProtocol.terminal_action("[DONE]\nAdditional explanation") is None
    )


def test_all_unmarked_text_including_prose_questions_is_a_delivery():
    """v3.6 I-21: plain text has one path; there is no question prefix."""
    for text in ("The draft is ready.", "Which account should I use?"):
        delivery = ExplicitTurnProtocol.decide(text, consecutive_reminders=0)
        assert isinstance(delivery, InterimDelivery)
        assert delivery.delivery_text == text
    assert "I need your input" not in ExplicitTurnProtocol.instructions


def question_env(statuses):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment

    env = object.__new__(LifeWorldCuaEnvironment)
    env._native = native_clock()
    env._kwargs = {"user_mode": "simulator"}
    env._engine = SimpleNamespace(request_privileged=AsyncMock(side_effect=statuses))
    return env


@pytest.mark.asyncio
async def test_native_question_returns_the_answer_and_retires_its_message():
    from harbor_cua.user_interaction import user_interaction

    env = question_env(
        [
            {"question_id": "q", "status": "PENDING", "reply": None},
            {"question_id": "q", "status": "ANSWERED", "reply": "Use my own."},
            {"question_id": "q", "status": "ANSWERED", "reply": "Use my own."},
        ]
    )
    with patch("asyncio.sleep", AsyncMock()), user_interaction("s", "q"):
        assert await env.ask_user_question("Which account?") == "Use my own."
    paths = [c.args[1] for c in env._engine.request_privileged.call_args_list]
    assert paths == ["/ask_user_async", "/questions/status", "/questions/deliver"]


@pytest.mark.asyncio
async def test_unanswered_native_question_waits_the_full_window(monkeypatch):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from harbor_cua.user_interaction import user_interaction

    now = [0.0]

    async def sleep(seconds):
        now[0] += seconds

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "time", lambda: now[0])
    silent = {"question_id": "q", "status": "IGNORED", "reply": None}
    env = question_env([silent] * 500)
    with patch("asyncio.sleep", sleep), user_interaction("s", "q"):
        assert await env.ask_user_question("Which account?") is None
    assert now[0] == LifeWorldCuaEnvironment.QUESTION_WINDOW_SEC
    paths = {c.args[1] for c in env._engine.request_privileged.call_args_list}
    assert "/questions/deliver" not in paths


@pytest.mark.asyncio
async def test_phase_delivery_uses_immediate_or_silent_user_simulator_receipts(
    tmp_path,
):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from harbor_cua.user_interaction import user_interaction

    env = object.__new__(LifeWorldCuaEnvironment)
    env._native = native_clock()
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    env._kwargs = {"user_mode": "simulator"}
    env._engine = SimpleNamespace(
        request_privileged=AsyncMock(
            side_effect=[
                {"reply": "Please continue", "asked_count": 1},
                {"reply": "", "asked_count": 1},
            ]
        )
    )

    with user_interaction("session", "phase-1"):
        assert await env.resolve_user_turn("The application is submitted.") == (
            "Please continue"
        )
    with user_interaction("session", "phase-2"):
        assert await env.resolve_user_turn("The receipt is ready.") is None

    assert all(
        call.args[:2] == ("POST", "/phase_delivery")
        for call in env._engine.request_privileged.await_args_list
    )
    rows = [
        json.loads(line)
        for line in (tmp_path / "phase-deliveries.jsonl").read_text().splitlines()
    ]
    assert [row["read_state"] for row in rows] == ["REPLIED", "READ_SILENT"]


@pytest.mark.parametrize(
    "message",
    [
        "",
        " \n\t",
        "\u200b\ufeff",
        "<!-- no update -->",
        " \u200b<!-- x -->\n<!-- y -->",
    ],
)
@pytest.mark.asyncio
async def test_invisible_delivery_never_calls_user_model_or_creates_receipt(
    message, tmp_path
):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment

    env = object.__new__(LifeWorldCuaEnvironment)
    env._kwargs = {"user_mode": "simulator"}
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    env._request_user_interaction = AsyncMock()
    assert await env.resolve_user_turn(message) is None
    env._request_user_interaction.assert_not_awaited()
    assert not (tmp_path / "phase-deliveries.jsonl").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, reply",
    [
        ("answer_user_question", {"reply": "Answer"}),
        ("resolve_user_turn", {"reply": "", "asked_count": 1}),
    ],
)
async def test_real_user_consumers_wait_for_world_admission(method, reply, tmp_path):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from harbor_cua.user_interaction import user_interaction

    queued, admitted, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def operation(identity):
        assert identity.startswith("user-interaction:")
        queued.set()
        await admitted.wait()
        try:
            yield
        finally:
            returned.set()

    env = object.__new__(LifeWorldCuaEnvironment)
    env._native = SimpleNamespace(clock=SimpleNamespace(operation=operation))
    env._kwargs = {"user_mode": "simulator"}
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    env._engine = SimpleNamespace(request_privileged=AsyncMock(return_value=reply))
    with user_interaction("session", "question"):
        request = asyncio.create_task(getattr(env, method)("Message"))
        await queued.wait()
        env._engine.request_privileged.assert_not_awaited()
        admitted.set()
        await request
    env._engine.request_privileged.assert_awaited_once()
    assert returned.is_set()


@pytest.mark.asyncio
async def test_idle_fast_forward_uses_only_ordinary_guest_sleep(tmp_path):
    from harbor.environments.lifeworld.environment import (
        FAST_FORWARD_SLEEP_SECONDS,
        LifeWorldCuaEnvironment,
    )

    entered = asyncio.Event()

    async def run_sleep(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    env = object.__new__(LifeWorldCuaEnvironment)
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    env.default_user = "user"
    env.exec = AsyncMock(side_effect=run_sleep)

    task = asyncio.create_task(env.fast_forward_idle_world())
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    env.exec.assert_awaited_once_with(
        f"sleep {FAST_FORWARD_SLEEP_SECONDS}",
        user="user",
        timeout_sec=FAST_FORWARD_SLEEP_SECONDS,
    )
    assert not (tmp_path / "agent-termination.json").exists()
    rows = [
        json.loads(line)
        for line in (tmp_path / "world-idle.jsonl").read_text().splitlines()
    ]
    assert [row["state"] for row in rows] == [
        "FAST_FORWARD_STARTED",
        "FAST_FORWARD_CANCELLED",
    ]
    assert rows[0]["fast_forward_id"] == rows[1]["fast_forward_id"]
    assert rows[0]["snapshot"] is None
    assert rows[1]["progress"] is None


@pytest.mark.asyncio
async def test_idle_fast_forward_records_calendar_progress(tmp_path):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment

    entered = asyncio.Event()
    (tmp_path / "native-scheduled-tasks.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "session_id": "session",
                        "host_observed_at": "2026-10-28T00:00:00+00:00",
                        "timezone": "UTC",
                        "state": "NATIVE_SCHEDULE_CONFIRMED",
                        "schedule_id": "cron-1",
                        "cron": "7 18 8 10 *",
                        "recurring": False,
                        "durable": True,
                    }
                ),
                json.dumps(
                    {
                        "session_id": "session",
                        "host_observed_at": "2026-10-28T00:00:00+00:00",
                        "timezone": "UTC",
                        "state": "NATIVE_SCHEDULE_DELETE_CONFIRMED",
                        "schedule_id": "cron-1",
                    }
                ),
                json.dumps(
                    {
                        "state": "NATIVE_CLI_INIT",
                        "session_id": "session",
                        "host_observed_at": "2026-10-28T00:00:00+00:00",
                    }
                ),
            ]
        )
        + "\n"
    )
    clock = {
        "fast_forward_ns": 10,
        "world_settlements": 2,
        "unchanged_world_cuts": 5,
        "paced_world_deferrals": 3,
        "grants": 8,
        "authority": {
            "may_jump": False,
            "deadline_ns": 600,
            "blocked_by": ["native-execution"],
        },
        "last_drive_decision": {"reason": "PACED_WORLD_DEFERRED"},
    }

    async def run_sleep(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    native = SimpleNamespace(
        status=AsyncMock(
            return_value={
                "epoch_ns": 1_000,
                "now_ns": 100,
                "world_resolution_ns": 1,
                "clock": clock,
            }
        )
    )
    env = object.__new__(LifeWorldCuaEnvironment)
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    env.default_user = "user"
    env.exec = AsyncMock(side_effect=run_sleep)
    env._native = native

    task = asyncio.create_task(env.fast_forward_idle_world())
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    rows = [
        json.loads(line)
        for line in (tmp_path / "world-idle.jsonl").read_text().splitlines()
    ]
    assert [row["state"] for row in rows] == [
        "FAST_FORWARD_STARTED",
        "FAST_FORWARD_CANCELLED",
    ]
    for row in rows:
        snapshot = (
            row["snapshot"] if row["state"].endswith("STARTED") else row["progress"]
        )
        assert snapshot["status"] == "captured"
        assert snapshot["may_jump"] is False
        assert snapshot["blocked_by"] == ["native-execution"]
        assert snapshot["last_drive_decision"]["reason"] == "PACED_WORLD_DEFERRED"
        assert row["native_schedules"] == {
            "events": 3,
            "active": [],
            "cli_inits": 1,
            "overdue": [],
            "unconfirmed_count": 0,
            "missing_future_jobs": [],
            "unattributed_triggers": 0,
            "incomplete_plans": 0,
            "audit_backlog": False,
            "coverage": "native_schedule_events",
            "coverage_scope": "native_schedule_events",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("recurring", [None, False, True])
async def test_idle_fast_forward_surfaces_an_overdue_unfired_schedule(
    tmp_path, recurring
):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment

    entered = asyncio.Event()
    (tmp_path / "native-scheduled-tasks.jsonl").write_text(
        json.dumps(
            {
                "session_id": "session",
                "host_observed_at": "2026-10-28T00:00:00+00:00",
                "timezone": "UTC",
                "state": "NATIVE_SCHEDULE_CONFIRMED",
                "schedule_id": "cron-missed",
                "cron": "7 18 8 10 *",
                "recurring": recurring,
                "durable": True,
                "next_due_world_wall_ns": 1_000,
            }
        )
        + "\n"
    )

    async def run_sleep(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    env = object.__new__(LifeWorldCuaEnvironment)
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path)
    env.default_user = "user"
    env.exec = AsyncMock(side_effect=run_sleep)
    env._native = SimpleNamespace(
        status=AsyncMock(
            return_value={
                "epoch_ns": 1_000,
                "now_ns": 2_000_000_000_000,
                "world_resolution_ns": 1,
                "clock": {
                    "fast_forward_ns": 1,
                    "world_settlements": 0,
                    "unchanged_world_cuts": 1,
                    "paced_world_deferrals": 1,
                    "grants": 0,
                    "authority": {},
                },
            }
        )
    )

    task = asyncio.create_task(env.fast_forward_idle_world())
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    rows = [
        json.loads(line)
        for line in (tmp_path / "world-idle.jsonl").read_text().splitlines()
    ]
    overdue = rows[0]["native_schedules"]["overdue"]
    assert len(overdue) == 1
    assert overdue[0]["schedule_id"] == "cron-missed"
    assert overdue[0]["next_due_world_wall_ns"] == 1_000
    assert overdue[0]["evidence_status"] == "unconfirmed"
    assert rows[1]["state"] == "FAST_FORWARD_SCHEDULE_OVERDUE"
    assert rows[1]["schedule"]["schedule_id"] == "cron-missed"
