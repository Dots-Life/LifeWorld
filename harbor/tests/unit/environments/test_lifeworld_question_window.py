"""v3.6 I-21: the native question tool owns its answer until its window ends."""

import asyncio
import contextlib
import logging
from types import SimpleNamespace

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment


class FakeEngine:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []
        self.timeouts = []

    async def request_privileged(self, method, path, body=None, timeout_sec=30):
        self.calls.append(path)
        self.timeouts.append((path, timeout_sec))
        if path == "/ask_user_async":
            return {"question_id": "q-1", "status": self.statuses.pop(0), "reply": None}
        if path == "/questions/status":
            status = self.statuses.pop(0) if self.statuses else "PENDING"
            return {"question_id": "q-1", "status": status, "reply": None}
        if path == "/questions/deliver":
            return {"question_id": "q-1", "status": "ANSWERED", "reply": "the answer"}
        if path == "/questions/release":
            return {"question_id": "q-1", "status": "PENDING", "reply": None}
        raise AssertionError(path)


def environment(engine, window):
    clock = SimpleNamespace(operation=lambda name: contextlib.nullcontext())

    @contextlib.asynccontextmanager
    async def operation(name):
        yield

    clock.operation = operation
    env = SimpleNamespace(
        _kwargs={"user_mode": "simulator"},
        _native=SimpleNamespace(clock=clock),
        _engine=engine,
        logger=logging.getLogger("test"),
        QUESTION_WINDOW_SEC=window,
    )
    return env


async def ask(env):
    from harbor_cua.user_interaction import user_interaction

    with user_interaction("session", "tool-call-1"):
        return await LifeWorldCuaEnvironment.ask_user_question(env, "Which one?")


async def test_answer_in_window_is_delivered_and_not_released():
    engine = FakeEngine(["PENDING", "ANSWERED"])
    assert await ask(environment(engine, 30)) == "the answer"
    assert engine.calls == [
        "/ask_user_async",
        "/questions/status",
        "/questions/deliver",
    ]
    assert all(timeout >= 180 for _, timeout in engine.timeouts)


async def test_default_question_window_uses_rpc_timeout_above_window():
    engine = FakeEngine(["PENDING", "ANSWERED"])
    assert await ask(environment(engine, LifeWorldCuaEnvironment.QUESTION_WINDOW_SEC)) == "the answer"
    expected = LifeWorldCuaEnvironment.QUESTION_WINDOW_SEC + 60
    assert all(timeout >= expected for _, timeout in engine.timeouts)


async def test_window_end_releases_the_question_for_a_late_message():
    engine = FakeEngine(["PENDING"])
    assert await ask(environment(engine, 0.05)) is None
    assert engine.calls[-1] == "/questions/release"
    assert "/questions/deliver" not in engine.calls


async def test_cancelled_wait_still_releases_the_question():
    engine = FakeEngine(["PENDING"])
    task = asyncio.create_task(ask(environment(engine, 30)))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert engine.calls[-1] == "/questions/release"


async def test_a_failed_release_does_not_replace_the_result():
    class Failing(FakeEngine):
        async def request_privileged(self, method, path, body=None, timeout_sec=30):
            if path == "/questions/release":
                self.calls.append(path)
                raise RuntimeError("engine unreachable")
            return await super().request_privileged(method, path, body, timeout_sec)

    engine = Failing(["PENDING"])
    assert await ask(environment(engine, 0.05)) is None
    assert engine.calls[-1] == "/questions/release"
