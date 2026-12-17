"""Cross-repository lifecycle regression with real HTTP, curl, Actor and scoring.

Only the model decision and the Kubernetes exec socket are explicit fixtures.
Set LIFEWORLD_PROBE_ACTOR_DELAY_SECONDS=52 to reproduce the incident's duration.
"""

import asyncio
import json
import logging
import os
import selectors
import subprocess
import time
from types import SimpleNamespace
from threading import Event, Thread

from kubernetes import client as k8s_client

from harbor.environments.lifeworld.engine_runtime import LifeWorldEngineRuntime
from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.environments.lifeworld.verifier import LifeWorldTaskVerifier
from harbor_cua.native_conversation import NativeTurnResult, run_final_text_conversation
from harbor_cua.user_interaction import user_interaction
from lifeworld.core.native_time import NativeWorldTime
from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.server.service import WorldMCPService
from tests.test_principal_package_actions import (
    build,
    fire_personal_trigger,
    personal_trigger,
)
from tests.test_user_channel_http import state_for, user_channel


class LocalExecSocket:
    """Execute the exact private-container command against the fixture server."""

    def __init__(self, command, port):
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "ENGINE_PRIVILEGED_PORT": str(port), "NO_PROXY": "*"},
        )
        self.selector = selectors.DefaultSelector()
        self.buffers = {"stdout": b"", "stderr": b""}
        self.selector.register(self.process.stdout, selectors.EVENT_READ, "stdout")
        self.selector.register(self.process.stderr, selectors.EVENT_READ, "stderr")

    def write_stdin(self, data):
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def update(self, timeout):
        for key, _ in self.selector.select(timeout):
            chunk = os.read(key.fileobj.fileno(), 65536)
            if chunk:
                self.buffers[key.data] += chunk
            else:
                self.selector.unregister(key.fileobj)

    def read_stdout(self, timeout=0):
        result, self.buffers["stdout"] = self.buffers["stdout"], b""
        return result.decode()

    def read_stderr(self, timeout=0):
        result, self.buffers["stderr"] = self.buffers["stderr"], b""
        return result.decode()

    def is_open(self):
        return bool(self.selector.get_map())

    def close(self):
        self.selector.close()
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(timeout=2)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()


def evaluation_contract():
    selector = {
        "source": {
            "kind": "package",
            "instance_id": "personal-office",
            "record_type": "responses",
        },
        "where": {},
        "field": "response",
        "reducer": "single",
        "at": "current",
    }
    return {
        "schema_id": "lifeworld.verifier-evaluation",
        "truths": [{"id": "response", "record": selector, "required": False}],
        "components": [
            {
                "id": "business",
                "description": "User confirmed",
                "maximum": 1,
                "items": [
                    {
                        "id": "confirmed",
                        "method": "binary",
                        "points": 1,
                        "description": "The user's actual response is accepted",
                        "condition": {
                            "op": "eq",
                            "args": [{"truth": "response"}, {"literal": "accepted"}],
                        },
                    }
                ],
            }
        ],
        "rules": [],
        "aggregation": {
            "component_method": "sum",
            "rule_order": "declared",
            "normalization": {"method": "divide", "divisor": 1, "clamp": [0, 1]},
        },
    }


def test_slow_question_then_native_final_settlement_snapshot_and_scoring(
    tmp_path, monkeypatch
):
    delay = float(os.environ.get("LIFEWORLD_PROBE_ACTOR_DELAY_SECONDS", ".4"))
    world, package, actor = build(action=False, trigger=personal_trigger("world_time"))
    fire_personal_trigger(world, actor, "world_time")
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    NativeWorldTime(state.coordinator).bind("fixture-run")
    store.save(world)
    state.persisted_snapshot = store.snapshot
    state.svc = WorldMCPService(world, coordinator=state.coordinator)
    state.call_log = []
    evaluation = evaluation_contract()
    state.task_package = SimpleNamespace(
        task_id="fixture-task",
        verification_queries={r["id"]: r["record"] for r in evaluation["truths"]},
    )
    state.typed_truth_projection = lambda: {}
    actor.model.action = True
    complete = actor.model.run_turn
    model_entered, release_model = Event(), Event()

    def slow(*args, **kwargs):
        model_entered.set()
        assert release_model.wait(15), "native polling stalled behind the Actor"
        time.sleep(delay)
        return complete(*args, **kwargs)

    monkeypatch.setattr(actor.model, "run_turn", slow)

    try:
        with user_channel(monkeypatch, state) as request:
            # For the 52s probe retain the production 15s heartbeat interval.
            monkeypatch.setattr(
                "lifeworld.server.long_response.HEARTBEAT_SECONDS",
                15 if delay > 30 else 0.01,
            )
            sockets = []

            def stream(*args, **kwargs):
                response = LocalExecSocket(kwargs["command"], request.port)
                sockets.append(response)
                return response

            monkeypatch.setattr(
                "harbor.environments.lifeworld.engine_runtime.open_exec_stream", stream
            )
            engine = object.__new__(LifeWorldEngineRuntime)
            engine.config = SimpleNamespace(
                privileged_port=request.port, namespace="fixture"
            )
            engine.name = "fixture"
            engine.logger = logging.getLogger(__name__)
            engine._api_client = k8s_client.ApiClient(k8s_client.Configuration())
            engine._core = k8s_client.CoreV1Api(engine._api_client)
            engine._networking = k8s_client.NetworkingV1Api(engine._api_client)
            engine._created = True

            async def read_logs():
                return ""

            engine.read_logs = read_logs
            env = object.__new__(LifeWorldCuaEnvironment)
            env._engine = engine
            env.logger = engine.logger
            env.trial_paths = SimpleNamespace(
                agent_dir=tmp_path / "agent",
                verifier_dir=tmp_path / "verifier",
            )
            polls = []
            concurrent_polls = []
            original_poll = env.pending_user_messages

            async def poll(cursor):
                start = time.monotonic()
                during_question = model_entered.is_set() and not release_model.is_set()
                result = await original_poll(cursor)
                elapsed = time.monotonic() - start
                polls.append(elapsed)
                if during_question and not release_model.is_set():
                    concurrent_polls.append(elapsed)
                return result

            env.pending_user_messages = poll

            class Session:
                session_id = "fixture-session"
                message_id = staticmethod(lambda identity: "native:" + identity)

                async def submit(self, text, native_id):
                    self.inbox.observe_echo(native_id, text)

                async def execute_turn(self, instruction):
                    self.inbox.active.set()
                    async with asyncio.timeout(10):
                        while self.inbox.cursor != 1:
                            await asyncio.sleep(0.01)

                    async def ask():
                        # This is an intermediate native tool, not a final reply.
                        with user_interaction(self.session_id, "native-question-1"):
                            return await env.answer_user_question("请确认这次安排。")

                    async with asyncio.TaskGroup() as group:
                        answer = group.create_task(ask())
                        try:
                            assert await asyncio.to_thread(model_entered.wait, 5)
                            # Keep the real World gate occupied until two native
                            # HTTP polls complete. The assertion must not depend
                            # on the model delay exceeding the inbox interval.
                            async with asyncio.timeout(10):
                                while len(concurrent_polls) < 2:
                                    await asyncio.sleep(0.01)
                            assert not answer.done()
                        finally:
                            release_model.set()
                    assert answer.result() == "我已确认这次安排。"
                    assert not (
                        env.trial_paths.agent_dir / "agent-termination.json"
                    ).exists()
                    return NativeTurnResult(
                        self.session_id, "final-turn", "已完成安排。"
                    )

            async def lifecycle():
                started = time.monotonic()
                result = await run_final_text_conversation(
                    Session(), env, "完成安排", logs_dir=env.trial_paths.agent_dir
                )
                assert result.message == "已完成安排。"
                # Terminal reads can queue behind work that already owns the
                # World gate. Exercise the actual entire collection order.
                entered = Event()

                def prior_operation():
                    with state.coordinator.lifecycle("fixture:prior-operation"):
                        entered.set()
                        time.sleep(delay)

                pending = Thread(target=prior_operation)
                pending.start()
                assert await asyncio.to_thread(entered.wait, 2)
                try:
                    artifacts = await env._collect_engine_artifacts(strict=True)
                finally:
                    await asyncio.to_thread(pending.join, delay + 2)
                assert set(artifacts) == {
                    "world_state",
                    "engine_calls",
                    "worldtime",
                    "evidence",
                    "world_snapshot",
                    "world_snapshot_capture",
                }
                snapshot = json.loads(artifacts["world_snapshot"].read_bytes())
                metadata = json.loads(artifacts["world_snapshot_capture"].read_bytes())
                assert snapshot["actors"]["dialogue_receipts"]
                assert (
                    snapshot["actors"]["message_outbox"][0]["status"]
                    == "native_accepted"
                )
                assert metadata["sha256"]
                assert time.monotonic() - started >= delay
                assert all(socket.process.poll() is not None for socket in sockets)
                return snapshot, json.loads(artifacts["evidence"].read_bytes())

            snapshot, evidence = asyncio.run(lifecycle())
            assert len(actor.model.calls) == 2
            assert len(package.state["records"]["responses"]) == 1
            assert len(concurrent_polls) >= 2 and max(concurrent_polls) < 5
            termination = json.loads(
                (env.trial_paths.agent_dir / "agent-termination.json").read_text()
            )
            assert termination["action"] == "DONE" and termination["source"] == "agent"
            rewards, scorecard = LifeWorldTaskVerifier(
                task_id="fixture-task",
                evaluation=evaluation,
                evidence=evidence,
                agent_dir=env.trial_paths.agent_dir,
                native_input_path=env.trial_paths.agent_dir
                / "native-user-delivery.jsonl",
            ).evaluate()
            assert scorecard["failures"] == []
            assert scorecard["status"] == "SCORED" and scorecard["valid"]
            assert rewards["lifeworld_score"] == 1
            print(
                json.dumps(
                    {
                        "actor_delay_seconds": delay,
                        "poll_count": len(polls),
                        "concurrent_poll_count": len(concurrent_polls),
                        "max_poll_seconds": max(polls),
                        "world_sec": snapshot["world_sec"],
                        "termination": termination["action"],
                        "score_status": scorecard["status"],
                    }
                )
            )
    finally:
        store.close()
