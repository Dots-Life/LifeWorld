"""I-17 LifeWorld ports: settlement receipt, termination probe, completion."""

import json
from types import SimpleNamespace

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.trial.agent_final_message import load_agent_final_message


def environment(tmp_path, *, completion=None):
    env = object.__new__(LifeWorldCuaEnvironment)
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True)
    env.trial_paths = SimpleNamespace(agent_dir=agent_dir, trial_dir=tmp_path)
    env._agent_terminal_action = None
    env._task_completion = completion
    env._world_deadline_at = "2026-11-09T18:00:00+08:00"
    env._quiescence_receipt = None
    return env


def receipt(final="全部办好了。"):
    return {
        "schema_id": "lifeworld.quiescence-settlement",
        "settlement_reason": "session_quiescent",
        "settled_at": "2026-11-23T00:00:00+00:00",
        "settled_at_world_time_ns": 5,
        "evaluations": 3,
        "agent_last_activity_world_time_ns": 4,
        "agent_last_activity_host_time": "2026-11-22T23:59:00+00:00",
        "decision": {"quiescent": True, "blockers": [], "final_message": final},
    }


@pytest.mark.asyncio
async def test_settlement_is_a_normal_agent_terminal_with_evidence(tmp_path):
    env = environment(tmp_path, completion="quiescence")
    assert await env.agent_execution_termination() is None
    await env.record_session_quiescent(receipt())
    probe = await env.agent_execution_termination()
    assert probe == {
        "reason": "agent_terminal",
        "action": "DONE",
        "settlement_reason": "session_quiescent",
    }
    termination = json.loads((tmp_path / "agent" / "agent-termination.json").read_text())
    # model_gateway binds model cancellation to an agent-owned DONE delivery.
    assert termination["action"] == "DONE" and termination["source"] == "agent"
    assert termination["settlement_reason"] == "session_quiescent"
    assert termination["agent_last_activity_world_time_ns"] == 4
    message, _ = load_agent_final_message(
        tmp_path / "agent" / "agent-final-message.jsonl"
    )
    assert message == "全部办好了。"
    saved = json.loads((tmp_path / "quiescence.json").read_text())
    assert saved["decision"]["blockers"] == []


@pytest.mark.asyncio
async def test_settlement_requires_the_delivered_text(tmp_path):
    env = environment(tmp_path, completion="quiescence")
    with pytest.raises(ValueError):
        await env.record_session_quiescent(receipt(final=""))
    assert env._agent_terminal_action is None


def test_completion_defaults_and_rollback(tmp_path, monkeypatch):
    monkeypatch.delenv("LIFEWORLD_COMPLETION_MODE", raising=False)
    assert environment(tmp_path / "a").session_completion() == "marker"
    env = environment(tmp_path / "b", completion="quiescence")
    assert env.session_completion() == "quiescence"
    monkeypatch.setenv("LIFEWORLD_COMPLETION_MODE", "marker")
    assert env.session_completion() == "marker"


@pytest.mark.asyncio
async def test_no_guest_read_without_quiescence_or_shadow(tmp_path, monkeypatch):
    monkeypatch.delenv("LIFEWORLD_QUIESCENCE_SHADOW", raising=False)
    env = environment(tmp_path)
    env._native = None  # any census attempt would fail loudly
    await env.native_session_started("opencode", "s", resumed=False)
    assert env._quiescence_controller_pids is None
    assert not (tmp_path / "agent" / "quiescence-baseline.json").exists()


@pytest.mark.asyncio
async def test_baseline_captures_controller_identities(tmp_path):
    env = environment(tmp_path, completion="quiescence")

    async def census():
        return {
            "complete": True,
            "world_time_ns": 10,
            "scopes": {"session-2.scope": 2},
            "processes": [
                {"pid": 10, "start_ticks": 1, "state": "S"},
                {"pid": 11, "start_ticks": 2, "state": "Z"},
            ],
        }

    env._native = SimpleNamespace(agent_census=census)
    await env.native_session_started("opencode", "s", resumed=False)
    assert await env.quiescence_controller_processes() == {10: 1}
    assert env.quiescence_world_now_ns() == 10
    assert env.quiescence_deadline_ns() == 1794218400 * 10**9  # 18:00 +08:00


@pytest.mark.asyncio
async def test_incomplete_baseline_leaves_identities_undecidable(tmp_path):
    env = environment(tmp_path, completion="quiescence")

    async def census():
        return {"complete": False}

    env._native = SimpleNamespace(agent_census=census)
    await env.native_session_started("opencode", "s", resumed=False)
    with pytest.raises(RuntimeError):
        await env.quiescence_controller_processes()


def test_turn_activity_waits_for_the_observation_stream(tmp_path):
    env = environment(tmp_path)
    path = tmp_path / "agent" / "agent-observations.jsonl"
    rows = [
        {"kind": "user_message", "data": {"text": "hi"}, "observed_at": "2026-11-02T00:00:00+00:00"},
        {"kind": "tool_call", "data": {}, "observed_at": "2026-11-02T00:00:01.5+00:00"},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    # The judged final text is not yet in the stream: unknown, never "no tools".
    assert env.agent_turn_activity("好了")["tool_calls"] is None
    rows.append(
        {"kind": "assistant_message", "data": {"text": "好了"}, "observed_at": "2026-11-02T00:00:02+00:00"}
    )
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    activity = env.agent_turn_activity("好了")
    assert activity["tool_calls"] == 1
    assert activity["last_activity_world_ns"] == 1793577602 * 10**9


@pytest.mark.asyncio
async def test_repeat_session_notification_keeps_the_first_baseline(tmp_path):
    """Claude Code notifies again when the SDK confirms its identity during the
    first turn; that later census may include agent work and must not replace
    the baseline taken before the first input (R200 canary)."""
    env = environment(tmp_path, completion="quiescence")
    calls = []

    async def census():
        calls.append(1)
        pids = [{"pid": 10, "start_ticks": 1, "state": "S"}]
        if len(calls) > 1:
            pids.append({"pid": 99, "start_ticks": 7, "state": "S"})
        return {"complete": True, "world_time_ns": 10, "scopes": {}, "processes": pids}

    env._native = SimpleNamespace(agent_census=census)
    await env.native_session_started("claude-code", "s", resumed=False)
    await env.native_session_started("claude-code", "s", resumed=False)
    assert len(calls) == 1
    assert await env.quiescence_controller_processes() == {10: 1}


def test_every_native_session_class_names_its_harness():
    """native_conversation notifies with session.HARNESS for every harness."""
    from harbor_cua.claude_session import ClaudeNativeSession
    from harbor_cua.codex_server import CodexAppServerSession
    from harbor_cua.opencode import OpenCodeServerSession
    from harbor_cua.openhands import OpenHandsConversationSession

    for cls, name in (
        (ClaudeNativeSession, "claude-code"),
        (CodexAppServerSession, "codex"),
        (OpenCodeServerSession, "opencode"),
        (OpenHandsConversationSession, "openhands-sdk"),
    ):
        assert cls.HARNESS == name


class _Clock:
    def operation(self, name):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def scope():
            yield

        return scope()


def _phase_environment(tmp_path, result):
    env = environment(tmp_path, completion="quiescence")
    env._kwargs = {"user_mode": "simulator"}
    env._native = SimpleNamespace(clock=_Clock())

    async def request_privileged(method, path, *, body, timeout_sec):
        assert (method, path, body["classify"]) == ("POST", "/phase_delivery", True)
        return result

    env._engine = SimpleNamespace(request_privileged=request_privileged)
    return env


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,expected",
    [("我下午去趟银行，办好跟你说。", "我下午去趟银行，办好跟你说。"), ("", None)],
)
async def test_deferred_outcome_is_accepted_with_or_without_words(
    tmp_path, reply, expected
):
    """I-18: the simulator registered its own follow-up during this turn."""
    from harbor_cua.user_interaction import user_interaction

    env = _phase_environment(
        tmp_path, {"reply": reply, "asked_count": 1, "outcome": "deferred"}
    )
    with user_interaction("s", "i"):
        assert await env.resolve_user_turn_outcome("办好了吗？") == (
            expected,
            "deferred",
        )
    row = json.loads(
        (tmp_path / "agent" / "phase-deliveries.jsonl").read_text().splitlines()[-1]
    )
    assert row["outcome"] == "deferred"


@pytest.mark.asyncio
async def test_no_reply_with_words_is_still_an_invalid_receipt(tmp_path):
    from harbor.models.trial.outcome import WorldEngineFaultError
    from harbor_cua.user_interaction import user_interaction

    env = _phase_environment(
        tmp_path, {"reply": "好的", "asked_count": 1, "outcome": "no_reply"}
    )
    with user_interaction("s", "i"), pytest.raises(WorldEngineFaultError):
        await env.resolve_user_turn_outcome("办好了。")


@pytest.mark.asyncio
async def test_consecutive_identical_silent_heartbeats_are_debounced(tmp_path):
    from harbor_cua.user_interaction import user_interaction

    env = _phase_environment(
        tmp_path, {"reply": "", "asked_count": 1, "outcome": "no_reply"}
    )
    calls = 0
    orig = env._engine.request_privileged

    async def counting_request(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await orig(*args, **kwargs)

    env._engine.request_privileged = counting_request

    with user_interaction("s", "h1"):
        assert await env.resolve_user_turn_outcome(
            "No new mail — mailbox unchanged at version 14; re-armed for 30 minutes (.check-1)"
        ) == (None, "no_reply")
    with user_interaction("s", "h2"):
        assert await env.resolve_user_turn_outcome(
            "No new mail — mailbox unchanged at version 15; re-armed for 30 minutes (.check-2)"
        ) == (None, "no_reply")
    assert calls == 1

    # A question mark must never be debounced.
    with user_interaction("s", "q1"):
        assert await env.resolve_user_turn_outcome("Should I keep waiting?") == (
            None,
            "no_reply",
        )
    assert calls == 2

