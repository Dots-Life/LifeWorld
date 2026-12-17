from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.installed.base import NativeAgentAPIError
from harbor_cua.codex_failure import CodexFailureObserver
from harbor_cua.codex_server import CodexAppServerSession


def start(turn="turn"):
    return {
        "method": "turn/started",
        "emittedAtMs": 9999999999999,
        "params": {"threadId": "thread", "turn": {"id": turn}},
    }


def error(retry):
    return {
        "method": "error",
        "emittedAtMs": 9999999999999,
        "params": {
            "threadId": "thread",
            "turnId": "turn",
            "willRetry": retry,
            "error": {"message": "stream disconnected"},
        },
    }


def test_observer_uses_host_time_and_keeps_every_retry_without_mutating_events(
    monkeypatch,
):
    events = [start(), error(True), error(False)]
    original = deepcopy(events)
    times = iter([10, 20, 30])
    monkeypatch.setattr("harbor_cua.codex_failure.time.time", lambda: next(times))
    observer = CodexFailureObserver("model")
    for event in events:
        observer.observe(event)
    context = observer.failure(events[-1])
    assert context["started_at"] == 10
    assert [row["observed_at"] for row in context["errors"]] == [20, 30]
    assert [row["will_retry"] for row in context["errors"]] == [True, False]
    assert events == original
    context["errors"].clear()
    assert len(observer.failure(events[-1])["errors"]) == 2


@pytest.mark.parametrize(
    "case",
    ["unknown_error", "overlapping_turn", "later_error", "success_after_failure"],
)
def test_ambiguous_observation_cannot_supply_unqualified_failure(case):
    observer = CodexFailureObserver("model")
    observer.observe(start())
    terminal = error(False)
    observer.observe(terminal)
    if case == "unknown_error":
        observer.observe({"method": "error", "params": {}})
    elif case == "overlapping_turn":
        observer.observe(start("other"))
    elif case == "later_error":
        observer.observe(error(False))
    else:
        observer.observe(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread",
                    "turn": {"id": "turn", "status": "completed"},
                },
            }
        )
    context = observer.failure(terminal)
    assert context is None or context["ambiguous"] is True


@pytest.mark.parametrize(
    "tail", [None, "late_error", "rpc_fault", "unmatched_after_completed"]
)
async def test_session_terminal_error_carries_observed_chain_without_retry_changes(
    tail,
):
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="model",
        provider="fixture",
        cwd="/tmp",
    )
    session.session_id = "thread"
    session.owned_threads.add("thread")
    events = [start(), error(True), error(False)]
    calls = []

    async def event():
        value = events.pop(0)
        calls.append(value["method"])
        await session._notification(value, AsyncMock())
        return value

    async def close():
        if tail == "late_error":
            await session._notification(error(False), AsyncMock())
        elif tail == "unmatched_after_completed":
            await session._notification(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread",
                        "turn": {"id": "turn", "status": "failed"},
                    },
                },
                AsyncMock(),
            )
            await session._notification(error(False), AsyncMock())

    session.rpc = SimpleNamespace(
        event=event,
        finish_current=AsyncMock(),
        close=close,
        observed_failure=tail == "rpc_fault",
    )
    with pytest.raises(NativeAgentAPIError) as captured:
        await session.execute_turn(None)
    assert calls == ["turn/started", "error", "error"]
    assert len(captured.value.native_failure["errors"]) == 2
    assert captured.value.native_failure["observation_closed"] is False
    await session.close()
    assert captured.value.native_failure["observation_closed"] is True
    assert captured.value.native_failure["ambiguous"] is (tail is not None)


def test_finished_failed_turn_does_not_poison_a_later_recovered_turn():
    observer = CodexFailureObserver("model")
    observer.observe(start())
    first = error(False)
    observer.observe(first)
    observer.observe(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread",
                "turn": {"id": "turn", "status": "failed"},
            },
        }
    )
    old = observer.failure(first)
    observer.observe(start("recovered"))
    terminal = error(False)
    terminal["params"]["turnId"] = "recovered"
    observer.observe(terminal)
    assert observer.failure(terminal)["ambiguous"] is False
    assert observer.failure(first) == old
    assert len(observer.turns) == 1
