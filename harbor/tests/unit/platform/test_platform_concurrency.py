"""P-2: Runtime hot-reload of global, per-model, and per-experiment concurrency limits."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from harbor.platform.app import create_app
from harbor.platform.experiments import ContentRoots, Runner, Settings

REPO = Path(__file__).resolve().parents[4]

COMPILE_STUB = """#!/usr/bin/env bash
set -e
mkdir -p "$3/task"
echo '{"status":"compiled"}' > "$3/report.json"
"""

GATE_TRIAL_STUB = """#!/usr/bin/env bash
set -e
python3 - "$1" <<'PY'
import json, os, sys, time
from pathlib import Path

cfg = json.load(open(sys.argv[1]))
out = Path(cfg["trials_dir"]) / cfg["artifact_subdir"]
(out / "agent").mkdir(parents=True, exist_ok=True)
(out / "config.json").write_text(json.dumps(cfg))

gate_dir = Path(os.environ["LW_TEST_GATE_DIR"])
model = cfg["agent"]["model_name"]
task = cfg["artifact_subdir"].split("/")[1]
marker = gate_dir / f"started-{model}-{task}-{os.getpid()}.json"
marker.write_text(json.dumps({"model": model, "task": task, "pid": os.getpid()}))

release = gate_dir / f"release-{model}"
release_all = gate_dir / "release-all"
deadline = time.monotonic() + 15.0
while time.monotonic() < deadline:
    if release.exists() or release_all.exists():
        break
    time.sleep(0.05)

(out / "result.json").write_text(json.dumps({
    "status": "SCORED",
    "task_name": f"lifeworld/{task}",
    "verifier_result": {"rewards": {"reward": 1.0}},
    "started_at": "2026-12-15T00:00:00Z",
}))
PY
"""


def _build_platform(tmp_path: Path, trial_stub: str):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/compile_registry_task.sh").write_text(COMPILE_STUB)
    (repo / "scripts/run_local_trial.sh").write_text(trial_stub)
    shutil.copytree(REPO / "engine/scripts", repo / "engine/scripts")

    registry = repo / "examples/release-v1"
    for task in ("alpha", "beta", "gamma"):
        (registry / "task" / task).mkdir(parents=True)
        (registry / "task" / task / "task.json").write_text("{}")
    (registry / "collections").mkdir()
    (registry / "collections/release-v1.json").write_text(
        json.dumps({"package_roots": ["task/alpha", "task/beta", "task/gamma"]})
    )

    state = tmp_path / "state"
    state.mkdir()
    models = state / "models.yaml"
    shutil.copy(REPO / "scripts/models.example.yaml", models)
    # Add a second agent model alias for per-model concurrency tests.
    data = yaml.safe_load(models.read_text())
    base_entry = dict(data["model_list"][0])
    base_entry["model_name"] = "agent-model-b"
    data["model_list"].append(base_entry)
    models.write_text(yaml.safe_dump(data, sort_keys=False))

    credentials = state / "credentials.env"
    credentials.write_text("")
    credentials.chmod(0o600)
    bundle = tmp_path / ("b" * 64 + ".tar.zst")
    bundle.write_bytes(b"bundle")
    settings = Settings(
        repo=repo,
        state=state,
        models=models,
        credentials=credentials,
        bundle=bundle,
        engine_image="lifeworld-engine:engine-test",
    )
    return settings, registry


def _wait_for(predicate, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for condition")


def test_concurrency_api_validation_and_persistence(tmp_path):
    settings, _ = _build_platform(tmp_path, GATE_TRIAL_STUB)
    app = create_app(settings, [settings.repo / "examples"])
    with TestClient(app) as client:
        r = client.get("/api/platform/concurrency")
        assert r.status_code == 200
        body = r.json()
        assert body["max_concurrent_trials"] is None
        assert body["per_model"] == {}

        r = client.put(
            "/api/platform/concurrency",
            json={"max_concurrent_trials": 6, "per_model": {"agent-model": 2, "agent-model-b": 4}},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["max_concurrent_trials"] == 6
        assert body["per_model"] == {"agent-model": 2, "agent-model-b": 4}

        # Invalid values fail closed (400).
        assert client.put("/api/platform/concurrency", json={"max_concurrent_trials": -1}).status_code == 400
        assert client.put("/api/platform/concurrency", json={"per_model": {"agent-model": -2}}).status_code == 400

        # Nonexistent experiment PATCH fails closed (404).
        assert client.patch("/api/experiments/missing/concurrency", json={"concurrency": 3}).status_code == 404

    # Persistence check across fresh Runner instance.
    reloaded = Runner(settings, ContentRoots([]), models=None)
    st = reloaded.concurrency_state()
    assert st["max_concurrent_trials"] == 6
    assert st["per_model"] == {"agent-model": 2, "agent-model-b": 4}


def test_per_model_cap_no_hol_blocking_and_hot_increase(tmp_path, monkeypatch):
    gate_dir = tmp_path / "gates"
    gate_dir.mkdir()
    monkeypatch.setenv("LW_TEST_GATE_DIR", str(gate_dir))

    settings, registry = _build_platform(tmp_path, GATE_TRIAL_STUB)
    app = create_app(settings, [settings.repo / "examples"])
    with TestClient(app) as client:
        # Cap global=2, agent-model=1, agent-model-b unlimited.
        res = client.put(
            "/api/platform/concurrency",
            json={"max_concurrent_trials": 2, "per_model": {"agent-model": 1}},
        )
        assert res.status_code == 200

        # Submit 2 tasks x 2 models with experiment concurrency=4.
        # Because agent-model is capped at 1, cell #0 (agent-model) and an agent-model-b cell
        # MUST run concurrently without head-of-line blocking on agent-model's queued cells.
        submit = client.post(
            "/api/experiments",
            json={
                "name": "conc-hol",
                "package_root": str(registry),
                "task_ids": ["alpha", "beta"],
                "models": ["agent-model", "agent-model-b"],
                "harnesses": ["codex"],
                "actor_model": "actor-model",
                "judge_model": "judge-model",
                "concurrency": 4,
            },
        )
        assert submit.status_code == 200

        # Wait for 1 agent-model and 1 agent-model-b trial to start.
        def _started_by_model():
            counts: dict[str, int] = {}
            for p in gate_dir.glob("started-*.json"):
                d = json.loads(p.read_text())
                counts[d["model"]] = counts.get(d["model"], 0) + 1
            return counts

        _wait_for(
            lambda: _started_by_model().get("agent-model", 0) == 1
            and _started_by_model().get("agent-model-b", 0) == 1
        )
        time.sleep(0.25)
        # Still strictly capped at 1 for agent-model and 2 globally!
        counts = _started_by_model()
        assert counts["agent-model"] == 1
        assert counts["agent-model-b"] == 1

        # Hot-increase max_concurrent_trials=4 and per_model agent-model=2: queued cells should start immediately!
        up = client.put(
            "/api/platform/concurrency",
            json={"max_concurrent_trials": 4, "per_model": {"agent-model": 2}},
        )
        assert up.status_code == 200
        _wait_for(lambda: _started_by_model().get("agent-model", 0) == 2)

        # Hot-patch per-experiment concurrency downward & verify config reflects it.
        patched = client.patch("/api/experiments/conc-hol/concurrency", json={"concurrency": 1})
        assert patched.status_code == 200
        assert patched.json()["config"]["concurrency"] == 1

        # Release all trials and verify experiment completes cleanly.
        (gate_dir / "release-all").write_text("go")
        _wait_for(lambda: client.get("/api/experiments/conc-hol").json()["state"] == "done")
