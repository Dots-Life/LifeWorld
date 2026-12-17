"""Independent rubric work is bounded, ordered and owned by Trial cancellation."""

import asyncio
from contextlib import suppress
import json
import threading
from types import SimpleNamespace
import urllib.request

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.environments.lifeworld.verifier import LifeWorldTaskVerifier


def test_item_workers_are_bounded_and_results_keep_declaration_order():
    barrier = threading.Barrier(4, timeout=3)
    lock = threading.Lock()
    active = maximum = 0
    completed = []

    class Verifier(LifeWorldTaskVerifier):
        def _evaluate_item(self, job, **context):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            barrier.wait()
            with lock:
                completed.append(job[0])
                active -= 1
            return job[0]

    verifier = object.__new__(Verifier)
    verifier.judge_concurrency = 4
    verifier.judge = object()
    result = verifier._evaluate_items([(i, {"method": "llm_judge"}) for i in range(8)])
    assert result == list(range(8))
    assert sorted(completed) == result
    assert maximum == 4 and active == 0


@pytest.mark.asyncio
async def test_parallel_judges_disconnect_and_join_on_trial_cancellation(monkeypatch):
    ready = asyncio.Event()
    received, disconnected, handlers = [], [], set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            size = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            body = json.loads(await reader.readexactly(size))
            received.append(body["item"])
            if len(received) == 4:
                ready.set()
            await reader.read()
            disconnected.append(body["item"])
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/judge"

    class Verifier(LifeWorldTaskVerifier):
        def _evaluate_item(self, job, **context):
            request = urllib.request.Request(
                url,
                data=json.dumps({"item": job[0]}).encode(),
                headers={"Content-Type": "application/json"},
            )
            return self.judge(request, 600, [])

    def score_sync(*, read_response, **kwargs):
        verifier = object.__new__(Verifier)
        verifier.judge_concurrency = 4
        verifier.judge = read_response
        return verifier._evaluate_items(
            [(i, {"method": "llm_judge"}) for i in range(20)]
        )

    env = object.__new__(LifeWorldCuaEnvironment)
    env._judge_model_service = None
    monkeypatch.setattr(env, "_score_sync", score_sync)
    scoring = asyncio.create_task(
        env._score(
            task=SimpleNamespace(),
            trial_paths=SimpleNamespace(),
            snapshots={},
            override_env=None,
        )
    )
    try:
        await asyncio.wait_for(ready.wait(), 3)
        await asyncio.sleep(0.02)
        assert len(received) == 4
        scoring.cancel()
        done, _ = await asyncio.wait({scoring}, timeout=1)
        assert done and scoring.cancelled()
        async with asyncio.timeout(1):
            while len(disconnected) != 4:
                await asyncio.sleep(0)
        assert len(received) == 4, "queued rubrics opened HTTP after cancellation"
        assert not handlers
    finally:
        scoring.cancel()
        await asyncio.gather(scoring, return_exceptions=True)
        server.close()
        await server.wait_closed()
        for task in tuple(handlers):
            task.cancel()
        await asyncio.gather(*tuple(handlers), return_exceptions=True)
