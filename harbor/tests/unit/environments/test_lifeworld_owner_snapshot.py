import base64
import gzip
import hashlib
import json
import logging
import os
import selectors
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.environments.lifeworld.engine_runtime import (
    EngineHttpError,
    EngineRuntimeConfig,
    LifeWorldEngineRuntime,
    _OWNER_SNAPSHOT_EXPORT,
    _validate_owner_snapshot,
)
from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.models.trial.outcome import WorldEngineFaultError


def _snapshot():
    return {
        "world_sec": 13,
        "settled_to": 12,
        "datetime": "2026-09-01T08:30:13+08:00",
        "systems": {
            "contracts": {"contracts": {"order-1": {"status": "closed"}}},
            "payments": {"accounts": {"customer": 120, "provider": 80}},
            "capacity": {"resources": {"translator": {"holds": []}}},
            "plugins": {"translation": {"records": {"downloaded_revision": 2}}},
        },
        "apps": {"translation": {"receipt": "file-digest"}},
        "rng": {},
        "event_bus": {},
        "async_queue": [],
        "actors": None,
        "kernel": {
            "schema_id": "lifeworld.kernel-runtime",
            "event_offset": 1,
            "event_store": {
                "schema_id": "lifeworld.event-store",
                "next_commit_seq": 2,
                "commits": [
                    {
                        "commit_seq": n,
                        "commit_id": f"commit-{n}",
                        "world_sec": 11 + n,
                        "events": [
                            {
                                "commit_seq": n,
                                "commit_id": f"commit-{n}",
                                "at_sec": 11 + n,
                                "type": "Settled",
                            }
                        ],
                    }
                    for n in range(2)
                ],
            },
        },
    }


def _runtime(tmp_path):
    return LifeWorldEngineRuntime(
        session_id="owner-snapshot-test",
        environment_dir=tmp_path,
        config=EngineRuntimeConfig.from_kwargs(
            {
                "engine_task_artifact_root": str(
                    tmp_path.parent / (tmp_path.name + "-artifacts")
                ),
                "engine_image": "registry.example/engine:test",
                "engine_namespace": "tests",
                "engine_app_interfaces": {"visa": ["gui"]},
                "engine_gui_apps": ["visa"],
                "engine_gui_hosts": {"visa": "qiantong.cn"},
            }
        ),
        logger=logging.getLogger("test"),
    )


def _export(raw):
    return json.dumps(
        {
            "path": "/persisted-state",
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "data": base64.b64encode(gzip.compress(raw)).decode(),
        }
    )


def test_snapshot_export_forwards_heartbeat_before_the_snapshot_is_available():
    release = threading.Event()
    raw = json.dumps(_snapshot()).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b" ")
            self.wfile.flush()
            assert release.wait(5)
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    process = subprocess.Popen(
        ["python3", "-c", _OWNER_SNAPSHOT_EXPORT],
        env={**os.environ, "ENGINE_PRIVILEGED_PORT": str(server.server_port)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=3), (
                "export buffered away the Engine heartbeat"
            )
            assert os.read(process.stdout.fileno(), 1) == b" "
        assert process.poll() is None
        release.set()
        output, error = process.communicate(timeout=3)
        assert process.returncode == 0, error.decode()
        exported = json.loads(output)
        assert gzip.decompress(base64.b64decode(exported["data"])) == b" " + raw
        assert exported["sha256"] == hashlib.sha256(b" " + raw).hexdigest()
    finally:
        release.set()
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=2)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)








def test_empty_commit_journal_is_a_complete_initial_cut():
    snapshot = _snapshot()
    snapshot["kernel"]["event_offset"] = -1
    snapshot["kernel"]["event_store"].update(commits=[], next_commit_seq=0)
    capture = _validate_owner_snapshot(snapshot, minimum_world_sec=0)
    assert capture["last_commit_id"] is None
    assert capture["commit_count"] == 0


def _environment(tmp_path, *, failure):
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(
        started=True,
        request_privileged=AsyncMock(return_value={"world_sec": 11}),
        capture_world_snapshot=AsyncMock(side_effect=WorldEngineFaultError(failure)),
        read_logs=AsyncMock(return_value="engine diagnostics"),
    )
    environment.trial_paths = SimpleNamespace(verifier_dir=tmp_path / "verifier")
    environment.logger = logging.getLogger("test")
    return environment


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True])
async def test_environment_records_explicit_incomplete_capture(tmp_path, strict):
    environment = _environment(
        tmp_path, failure="snapshot commit journal tail is incomplete"
    )
    if strict:
        with pytest.raises(WorldEngineFaultError, match="incomplete"):
            await environment._collect_engine_artifacts(strict=True)
    else:
        artifacts = await environment._collect_engine_artifacts(strict=False)
        assert "world_snapshot" not in artifacts
        assert "world_snapshot_capture" in artifacts
    verifier = environment.trial_paths.verifier_dir
    assert not (verifier / "world_snapshot.json").exists()
    capture = json.loads((verifier / "world_snapshot_capture.json").read_bytes())
    assert capture["status"] == "unavailable"
    assert capture["minimum_world_sec"] == 11
    assert "incomplete" in capture["reason"]


@pytest.mark.asyncio
async def test_unstarted_world_has_explicitly_unavailable_snapshot(tmp_path):
    environment = _environment(tmp_path, failure="unused")
    environment._engine.started = False
    artifacts = await environment._collect_engine_artifacts(strict=False)
    capture = json.loads(artifacts["world_snapshot_capture"].read_bytes())
    assert capture["status"] == "unavailable"
    environment._engine.capture_world_snapshot.assert_not_awaited()


def test_future_schedules_and_payload_times_do_not_invalidate_current_cut():
    snapshot = _snapshot()
    commit = snapshot["kernel"]["event_store"]["commits"][-1]
    commit["schedules"] = [{"due_sec": 86400, "command": {"kind": "delivery.finish"}}]
    commit["events"][0]["payload"] = {"delivery_due_sec": 86400}
    snapshot["kernel"]["scheduler"] = {"scheduled": commit["schedules"]}
    capture = _validate_owner_snapshot(snapshot, minimum_world_sec=11)
    assert capture["status"] == "complete"
    assert capture["settled_to"] == 12


@pytest.mark.asyncio
async def test_fault_before_evidence_fetch_records_incomplete_capture(tmp_path):
    environment = _environment(tmp_path, failure="unused")
    environment._engine.request_privileged = AsyncMock(
        side_effect=WorldEngineFaultError("kernel is faulted")
    )
    with pytest.raises(WorldEngineFaultError, match="faulted"):
        await environment._collect_engine_artifacts(strict=True)
    capture = json.loads(
        (
            environment.trial_paths.verifier_dir / "world_snapshot_capture.json"
        ).read_bytes()
    )
    assert capture["status"] == "unavailable"
    assert "Cannot collect /state" in capture["reason"]
    environment._engine.capture_world_snapshot.assert_not_awaited()
