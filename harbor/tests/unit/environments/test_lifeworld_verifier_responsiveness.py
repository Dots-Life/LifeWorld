"""A slow Judge must not stop other Trials or escape terminal ownership."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace
import urllib.request

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment


@pytest.fixture
def slow_judge(tmp_path, monkeypatch):
    entered, release, finished = (threading.Event() for _ in range(3))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            entered.set()
            # A separate host thread bounds the old blocking implementation;
            # the event loop itself must remain able to release this request.
            release.wait(1.5)
            body = b'{"reward": 1}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()

    class Verifier:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def evaluate(self):
            with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}/judge", timeout=5
            ) as response:
                value = json.loads(response.read())
            finished.set()
            return value, {"status": "SCORED"}

    monkeypatch.setattr(
        "harbor.environments.lifeworld.environment.LifeWorldTaskVerifier", Verifier
    )
    task_dir = tmp_path / "task"
    (task_dir / "verifier").mkdir(parents=True)
    (task_dir / "verifier/task.json").write_text(
        json.dumps({"task_id": "owned-fixture", "evaluation": {"evaluation": {}}})
    )
    evidence = tmp_path / "evidence.json"
    evidence.write_text("{}")
    env = object.__new__(LifeWorldCuaEnvironment)
    env._judge_model_service = None
    args = {
        "task": SimpleNamespace(
            paths=SimpleNamespace(task_dir=task_dir), instruction=""
        ),
        "trial_paths": SimpleNamespace(agent_dir=tmp_path, verifier_dir=tmp_path),
        "snapshots": {"evidence": evidence},
        "override_env": None,
    }
    yield env, args, entered, release, finished
    release.set()
    server.shutdown()
    server.server_close()
    serving.join(timeout=3)


async def test_slow_judge_keeps_other_trial_deadlines_responsive(slow_judge):
    env, args, entered, release, finished = slow_judge
    scoring = asyncio.create_task(env._score(**args))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        # This stands for a different Trial's clock/status/timeout callback.
        await asyncio.sleep(0.01)
        assert not finished.is_set(), "Judge HTTP blocked the shared event loop"
    finally:
        release.set()
        result = await scoring
    assert result == ({"reward": 1}, {"status": "SCORED"})


async def test_cancelled_scoring_joins_the_started_judge(slow_judge):
    env, args, entered, release, finished = slow_judge
    scoring = asyncio.create_task(env._score(**args))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        scoring.cancel()
        await asyncio.sleep(0)
        assert not scoring.done(), "running Judge lost its Trial owner"
        scoring.cancel()
        await asyncio.sleep(0)
        assert not scoring.done(), "recancel abandoned the running Judge"
    finally:
        release.set()
        await asyncio.gather(scoring, return_exceptions=True)
    assert finished.is_set()
    assert scoring.cancelled()
