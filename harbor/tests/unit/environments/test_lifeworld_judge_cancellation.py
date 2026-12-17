"""Real HTTP fixtures for the Trial-owned Judge cancellation boundary."""

import asyncio
from contextlib import suppress
import json
from types import SimpleNamespace

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment

ITEM = {
    "id": "quality",
    "task_id": "fixture",
    "component": {"id": "fixture"},
    "points": 1,
    "rubric": [{"id": "correct", "max_points": 1}],
    "evidence_truths": ["file"],
}
VALUE = {
    "criteria": [
        {"id": "correct", "score": 1, "reason": "fixture", "evidence_refs": ["file"]}
    ],
    "overall_reason": "fixture",
}


@pytest.fixture
async def pending_judge(tmp_path, monkeypatch, request):
    received = asyncio.Event()
    disconnected = asyncio.Event()
    release = asyncio.Event()
    handlers = set()
    requests = []
    finished = []
    body_wait = getattr(request, "param", "headers") == "body"

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            size = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            requests.append(json.loads(await reader.readexactly(size)))
            if body_wait:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n"
                    b"Content-Type: application/json\r\n\r\n{"
                )
                await writer.drain()
            received.set()
            peer = asyncio.create_task(reader.read())
            allow = asyncio.create_task(release.wait())
            try:
                done, _ = await asyncio.wait(
                    {peer, allow}, return_when=asyncio.FIRST_COMPLETED
                )
                if peer in done:
                    disconnected.set()
                    return
                if body_wait:
                    return
                body = json.dumps(
                    {
                        "id": "fixture",
                        "status": "completed",
                        "output": [
                            {
                                "type": "function_call",
                                "name": "submit_judge_result",
                                "status": "completed",
                                "arguments": json.dumps(VALUE),
                            }
                        ],
                        "usage": {},
                    }
                ).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
            finally:
                peer.cancel()
                allow.cancel()
                await asyncio.gather(peer, allow, return_exceptions=True)
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    class Verifier:
        def __init__(self, **kwargs):
            self.judge = kwargs["judge"]

        def evaluate(self):
            # Cancellation must prevent both the result and the next rubric.
            for index in range(2):
                self.judge.judge(
                    item={**ITEM, "id": f"quality-{index}"},
                    evidence={"file": "fixture"},
                )
            finished.append(True)
            return {"reward": 1}, {"status": "SCORED"}

    monkeypatch.setattr(
        "harbor.environments.lifeworld.environment.LifeWorldTaskVerifier", Verifier
    )
    root = tmp_path / "task"
    (root / "verifier").mkdir(parents=True)
    (root / "verifier/task.json").write_text(
        json.dumps({"task_id": "fixture", "evaluation": {"evaluation": {}}})
    )
    evidence = tmp_path / "evidence.json"
    evidence.write_text("{}")
    env = object.__new__(LifeWorldCuaEnvironment)
    env.session_id = "fixture-trial"
    model_state = tmp_path / "model-state"
    model_state.mkdir()
    (model_state / "models.json").write_text(json.dumps([{"model_name": "fixture"}]))
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(model_state))
    env._judge_model_service = {
        "protocol": "responses",
        "base_url": f"http://127.0.0.1:{port}/v1",
        "model": "fixture",
        "api_key": "fixture",
    }
    args = {
        "task": SimpleNamespace(paths=SimpleNamespace(task_dir=root), instruction=""),
        "trial_paths": SimpleNamespace(
            trial_dir=tmp_path, agent_dir=tmp_path, verifier_dir=tmp_path
        ),
        "snapshots": {"evidence": evidence},
        "override_env": None,
    }
    yield env, args, received, disconnected, release, requests, finished
    release.set()
    server.close()
    await server.wait_closed()
    if handlers:
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("pending_judge", ["headers", "body"], indirect=True)
async def test_cancelled_trial_disconnects_judge_and_joins_scorer(
    pending_judge, repeat
):
    env, args, received, disconnected, release, requests, finished = pending_judge
    scoring = asyncio.create_task(env._score(**args))
    try:
        await asyncio.wait_for(received.wait(), 3)
        scoring.cancel()
        if repeat:
            await asyncio.sleep(0)
            scoring.cancel()
        done, _ = await asyncio.wait({scoring}, timeout=0.5)
        assert done, "cancelled Trial is still waiting for its Judge HTTP response"
        assert scoring.cancelled()
        await asyncio.wait_for(disconnected.wait(), 0.5)
        assert len(requests) == 1, "cancelled verification started another rubric"
        assert not finished, "cancelled verification returned a score"
    finally:
        release.set()
        await asyncio.gather(scoring, return_exceptions=True)


async def test_normal_judge_keeps_complete_rubric_results(pending_judge):
    env, args, received, _, release, requests, finished = pending_judge
    scoring = asyncio.create_task(env._score(**args))
    await asyncio.wait_for(received.wait(), 3)
    release.set()
    assert await scoring == ({"reward": 1}, {"status": "SCORED"})
    assert len(requests) == 2
    assert finished == [True]
