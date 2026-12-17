"""Local platform: pages, trial index, experiment runner and model catalog.

The runner is exercised against stub scripts (no Docker): the compile stub
creates a compiled task, the trial stub writes a Harbor result.json.
"""

import json
import os
import shutil
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from harbor.platform.app import create_app
from harbor.platform.experiments import Settings, _latest_result

REPO = Path(__file__).resolve().parents[4]

COMPILE_STUB = """#!/usr/bin/env bash
set -e
mkdir -p "$3/task"; echo '{"status":"compiled"}' > "$3/report.json"
"""

TRIAL_STUB = """#!/usr/bin/env bash
set -e
python3 - "$1" <<'PY'
import json, os, sys
cfg = json.load(open(sys.argv[1]))
out = os.path.join(cfg["trials_dir"], cfg["artifact_subdir"])
os.makedirs(os.path.join(out, "agent"), exist_ok=True)
json.dump(cfg, open(os.path.join(out, "config.json"), "w"))
json.dump({"status": "SCORED", "task_name": "lifeworld/alpha-release-v1-3",
           "verifier_result": {"rewards": {"reward": 0.75}},
           "started_at": "2026-12-01T00:00:00Z"}, open(os.path.join(out, "result.json"), "w"))
PY
echo "gateway=$LIFEWORLD_GATEWAY_PORT dir=$LIFEWORLD_GATEWAY_DIR name=$LIFEWORLD_CONTROLLER_NAME"
"""


@pytest.fixture
def platform(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/compile_registry_task.sh").write_text(COMPILE_STUB)
    (repo / "scripts/run_local_trial.sh").write_text(TRIAL_STUB)
    shutil.copytree(REPO / "engine/scripts", repo / "engine/scripts")
    registry = repo / "examples/release-v1"
    for task in ("alpha", "beta"):
        (registry / "task" / task).mkdir(parents=True)
        (registry / "task" / task / "task.json").write_text("{}")
    (registry / "collections").mkdir()
    (registry / "collections/release-v1.json").write_text(json.dumps({"package_roots": ["task/alpha", "task/beta"]}))
    state = tmp_path / "state"
    models = state / "models.yaml"
    state.mkdir()
    shutil.copy(REPO / "scripts/models.example.yaml", models)
    credentials = state / "credentials.env"
    credentials.write_text("")
    credentials.chmod(0o600)
    bundle = tmp_path / ("a" * 64 + ".tar.zst")
    bundle.write_bytes(b"bundle")
    settings = Settings(repo=repo, state=state, models=models, credentials=credentials,
                        bundle=bundle, engine_image="lifeworld-engine:engine-test")
    app = create_app(settings, [repo / "examples"])
    with TestClient(app) as client:
        yield client, settings, registry


def form(registry, **extra):
    return {"name": "exp1", "package_root": str(registry), "collection": "release-v1",
            "models": ["agent-model"], "harnesses": ["codex", "claude-code"],
            "actor_model": "actor-model", "judge_model": "judge-model", "concurrency": 2, **extra}


def wait_done(client, name):
    for _ in range(200):
        group = client.get(f"/api/experiments/{name}").json()
        if group["state"] == "done":
            return group
        time.sleep(0.05)
    raise AssertionError(group)


def test_three_pages_and_navigation(platform):
    client, _, _ = platform
    for path, title in [("/runs", "Experiments & Runs"),
                        ("/evaluate", "Evaluation Board"), ("/models", "Model Config")]:
        page = client.get(path)
        assert page.status_code == 200 and title in page.text
        assert page.text.count('class="lw-nav"') == 1
        assert f'aria-current="page">{title}<' in page.text
        assert 'data-lang-toggle' in page.text
        assert 'data-lang="en"' in page.text
    # Legacy /experiments/new redirects cleanly to the merged /runs?new=1 workspace.
    redir = client.get("/experiments/new", follow_redirects=False)
    assert redir.status_code in (302, 307) and redir.headers["location"] == "../runs?new=1"
    # Switching to Chinese via ?lang=zh persists in cookie across pages.
    for path, title in [("/runs", "实验与运行"),
                        ("/evaluate", "评测看板"), ("/models", "模型配置")]:
        page = client.get(f"{path}?lang=zh")
        assert page.status_code == 200 and title in page.text
        assert f'aria-current="page">{title}<' in page.text
        assert 'data-lang="zh"' in page.text
    # Cookie persisted from ?lang=zh renders Chinese without query parameter.
    persisted = client.get("/runs")
    assert 'data-lang="zh"' in persisted.text and "实验与运行" in persisted.text
    # Switching back to English clears back to English.
    back = client.get("/runs?lang=en")
    assert 'data-lang="en"' in back.text and "Experiments &amp; Runs" in back.text or "Experiments & Runs" in back.text
    # Accept-Language zh-CN works when no cookie/query is set.
    client.cookies.clear()
    zh_header = client.get("/runs", headers={"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
    assert 'data-lang="zh"' in zh_header.text and "实验与运行" in zh_header.text
    assert client.get("/", follow_redirects=False).headers["location"] == "runs"


def test_sources_and_options(platform):
    client, _, registry = platform
    roots = client.get("/api/experiments/sources").json()["package_roots"]
    assert roots == [{"path": str(registry), "label": "examples/release-v1", "collections": ["release-v1"]}]
    tasks = client.get("/api/experiments/tasks", params={"package_root": str(registry), "collection": "release-v1"})
    assert tasks.json()["tasks"] == ["alpha", "beta"]
    options = client.get("/api/experiments/options").json()
    assert options["models"] == ["agent-model", "actor-model", "judge-model"]
    assert options["defaults"] == {"actor_model": "actor-model", "judge_model": "judge-model"}
    assert {h["id"] for h in options["harnesses"]} == {"claude-code", "codex", "opencode", "openhands-sdk", "openclaw", "dsh"}


def test_experiment_runs_every_cell_and_appears_on_runs_and_board(platform):
    client, settings, registry = platform
    group = client.post("/api/experiments", json=form(registry)).json()
    assert len(group["cells"]) == 4
    group = wait_done(client, "exp1")
    assert {c["state"] for c in group["cells"]} == {"done"}
    assert {c["status"] for c in group["cells"]} == {"SCORED"}
    # One compiled task per registry task, reused by both harnesses.
    compiled = sorted(p.name for p in (settings.compiled_dir / "engine-test" / "release-v1").iterdir())
    assert compiled == ["alpha", "beta"]
    trial = json.loads((settings.experiments_dir / "exp1/cells/0000.trial.json").read_text())
    port = trial["environment"]["kwargs"]["actor_model_service"]["base_url"].rsplit(":", 1)[1]
    assert trial["agent"]["env"]["DESKTOP_MODEL_BASE_URL"].endswith(":" + port)
    assert trial["environment"]["kwargs"]["native_bundle"]["sha256"] == "a" * 64
    log = client.get("/api/experiments/exp1/cells/0/log").json()["lines"]
    assert any(f"gateway={port}" in line and "name=lifeworld-trial-exp1-0000" in line for line in log)
    claude = json.loads((settings.experiments_dir / "exp1/cells/0001.trial.json").read_text())
    assert claude["agent"]["env"]["ANTHROPIC_MODEL"] == "agent-model"
    runs = client.get("/api/runs").json()["runs"]
    # The stub reports task_name "alpha" for every trial; the run names keep the real cells.
    assert len(runs) == 4 and {r["experiment"] for r in runs} == {"exp1"}
    assert {(r["harness"], r["status"], r["reward"]) for r in runs} == {
        ("codex", "SCORED", 0.75), ("claude-code", "SCORED", 0.75)}
    assert sorted(r["name"] for r in runs) == [
        "exp1/alpha/claude-code", "exp1/alpha/codex", "exp1/beta/claude-code", "exp1/beta/codex"]


@pytest.mark.parametrize("change, en_msg, zh_msg", [
    ({"name": "bad name"}, "Experiment name", "实验名"),
    ({"models": []}, "at least one model", "至少选择"),
    ({"models": ["nope"]}, "not registered", "未在模型配置"),
    ({"harnesses": ["nope"]}, "Unknown harness", "未知 harness"),
    ({"package_root": "/etc"}, "Content directory", "内容目录"),
    ({"task_ids": ["alpha"]}, "not both", "二选一"),
    ({"collection": "", "task_ids": ["zzz"]}, "not found", "任务不存在"),
    ({"concurrency": 0}, "concurrency", "concurrency"),
])
def test_invalid_submissions(platform, change, en_msg, zh_msg):
    client, _, registry = platform
    response_en = client.post("/api/experiments", json=form(registry, **change))
    assert response_en.status_code == 400 and en_msg in response_en.json()["detail"]
    response_zh = client.post("/api/experiments", json=form(registry, **change), headers={"Cookie": "lw_lang=zh"})
    assert response_zh.status_code == 400 and zh_msg in response_zh.json()["detail"]


def test_resubmitting_a_different_config_under_the_same_name_is_refused(platform):
    client, _, registry = platform
    client.post("/api/experiments", json=form(registry, harnesses=["codex"]))
    wait_done(client, "exp1")
    clash = client.post("/api/experiments", json=form(registry, harnesses=["dsh"]))
    assert clash.status_code == 409


def test_model_catalog_never_returns_keys(platform):
    client, settings, _ = platform
    added = client.post("/api/models", json={
        "name": "my-model", "upstream_model": "custom_openai/foo", "api_base": "https://h/v1",
        "key_env": "MY_KEY", "api_key": "sk-secret", "supported_endpoints": ["/v1/chat/completions"],
        "max_input_tokens": 100000, "supports_vision": True})
    assert added.status_code == 200
    assert "sk-secret" not in added.text and "sk-secret" not in client.get("/api/models").text
    row = next(m for m in client.get("/api/models").json()["models"] if m["name"] == "my-model")
    assert row["key_set"] and row["key_env"] == "MY_KEY" and row["supported_endpoints"] == ["/v1/chat/completions"]
    assert "MY_KEY=sk-secret" in settings.credentials.read_text()
    assert oct(settings.credentials.stat().st_mode & 0o777) == "0o600"
    stored = yaml.safe_load(settings.models.read_text())["model_list"][-1]
    assert stored["litellm_params"]["api_key"] == "os.environ/MY_KEY"
    # Editing without a key keeps the stored key.
    client.put("/api/models/my-model", json={"name": "my-model", "upstream_model": "custom_openai/bar",
                                             "key_env": "MY_KEY", "supported_endpoints": ["/v1/messages"]})
    assert "MY_KEY=sk-secret" in settings.credentials.read_text()
    assert client.post("/api/models", json={"name": "my-model", "upstream_model": "custom_openai/x",
                                            "api_base": "https://h/v1",
                                            "supported_endpoints": ["/v1/messages"]}).status_code == 409
    assert client.delete("/api/models/my-model").status_code == 200
    assert "my-model" not in settings.models.read_text()

    # Draft connection test validates inputs without persisting to models.yaml or credentials.env.
    before_models = settings.models.read_text()
    before_creds = settings.credentials.read_text()
    bad_base = client.post("/api/models/test", json={"upstream_model": "foo", "api_base": "not-a-url", "api_key": "sk-draft-secret"})
    assert bad_base.status_code == 400 and "sk-draft-secret" not in bad_base.text
    missing_env = client.post("/api/models/test", json={"upstream_model": "foo", "api_base": "https://h/v1", "key_env": "UNSET_TEST_KEY"})
    assert missing_env.status_code == 200 and missing_env.json()["ok"] is False and "UNSET_TEST_KEY" in missing_env.json()["error"]
    assert settings.models.read_text() == before_models
    assert settings.credentials.read_text() == before_creds


def test_latest_attempt_result_wins(tmp_path):
    (tmp_path / "attempts/attempt-002").mkdir(parents=True)
    (tmp_path / "result.json").write_text(json.dumps({"status": "MODEL_SERVICE_FAULTED"}))
    (tmp_path / "attempts/attempt-002/result.json").write_text(json.dumps({"status": "SCORED"}))
    assert _latest_result(tmp_path)["status"] == "SCORED"


def test_trial_page_and_raw_data(platform):
    client, settings, registry = platform
    client.post("/api/experiments", json=form(registry, harnesses=["codex"], collection="", task_ids=["alpha"]))
    wait_done(client, "exp1")
    trial_dir = settings.trials_dir / "exp1/alpha/codex"
    (trial_dir / "sidecar").mkdir()
    (trial_dir / "sidecar/agent.jsonl").write_text(json.dumps(
        {"agent_id": "a", "metadata": {"model": "m"}, "messages": [{"role": "user", "content": "hi"}]}) + "\n")
    run = client.get("/api/runs").json()["runs"][0]
    page = client.get(f"/runs/{run['id']}")
    assert page.status_code == 200 and "window.LifeWorldRawPanel" in page.text and 'class="lw-nav"' in page.text
    index = client.get(f"/api/runs/{run['id']}/raw/agent-view.json").json()
    assert index["available"] and len(index["conversations"]) == 1
    assert client.get(f"/api/runs/{run['id']}/raw/agent-view-0.json").json()["turns"][0]["text"]["t"] == "hi"
    assert client.get(f"/api/runs/{run['id']}/raw/../../etc/passwd").status_code == 404
    assert client.get("/runs/" + "0" * 24).status_code == 404


def test_subpath_reverse_proxy_relative_urls(platform):
    """All pages use relative links and LW_ROOT so reverse proxies with a URL prefix work cleanly."""
    client, settings, registry = platform
    assert client.get("/", follow_redirects=False).headers["location"] == "runs"
    runs_html = client.get("/runs").text
    assert 'href="runs"' in runs_html and 'href="models"' in runs_html and 'const LW_ROOT=""' in runs_html
    submit_redir = client.get("/experiments/new", follow_redirects=False)
    assert submit_redir.headers["location"] == "../runs?new=1"
    eval_html = client.get("/evaluate").text
    assert 'href="runs"' in eval_html and "location.pathname.replace(/\\/evaluate\\/?$/, '')" in eval_html
    # Trial detail page uses relative base href and relative raw_url + ../../ nav links.
    client.post("/api/experiments", json=form(registry, harnesses=["codex"], collection="", task_ids=["alpha"]))
    wait_done(client, "exp1")
    run = client.get("/api/runs").json()["runs"][0]
    detail_html = client.get(f"/runs/{run['id']}").text
    assert f'<base href="{run["id"]}/">' in detail_html
    assert 'href="../../runs"' in detail_html and 'href="../../models"' in detail_html
    assert f'../../api/runs/{run["id"]}/raw' in detail_html


def test_clean_clone_without_examples_and_task_only_registry(tmp_path):
    """A clean checkout without examples/ starts cleanly and discovers task-only registries (no collections/)."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copytree(REPO / "engine/scripts", repo / "engine/scripts")
    state = tmp_path / "state"
    content_dir = state / "content" / "opensource"
    (content_dir / "task" / "solo-task").mkdir(parents=True)
    (content_dir / "task" / "solo-task" / "task.json").write_text("{}")
    (content_dir / "catalog.json").write_text("{}")
    models = state / "models.yaml"
    shutil.copy(REPO / "scripts/models.example.yaml", models)
    credentials = state / "credentials.env"
    credentials.write_text("")
    credentials.chmod(0o600)
    settings = Settings(repo=repo, state=state, models=models, credentials=credentials,
                        bundle=None, engine_image="lifeworld-engine:engine-test")
    app = create_app(settings, [repo / "examples", state / "content"])
    with TestClient(app) as client:
        assert client.get("/experiments/new").status_code == 200
        roots = client.get("/api/experiments/sources").json()["package_roots"]
        assert len(roots) == 1
        assert roots[0]["path"] == str(content_dir.resolve())
        assert roots[0]["collections"] == []
        tasks = client.get("/api/experiments/tasks", params={"package_root": roots[0]["path"]}).json()["tasks"]
        assert tasks == ["solo-task"]


def test_publish_board_and_rich_evaluation_board_api(platform):
    client, _, registry = platform
    # Submit page shows the publish_board checkbox in both EN and ZH.
    assert 'name="publish_board"' in client.get("/experiments/new?lang=en").text
    assert "结果进入评测看板" in client.get("/experiments/new?lang=zh").text

    # Evaluation page renders the full 3-tab Evaluation Board in EN and ZH.
    en_eval = client.get("/evaluate?lang=en").text
    assert "Evaluation Matrix" in en_eval and "Model Leaderboard" in en_eval and "Run Statistics" in en_eval
    zh_eval = client.get("/evaluate?lang=zh").text
    assert "评测矩阵" in zh_eval and "模型排行榜" in zh_eval and "运行统计" in zh_eval

    # Experiment with publish_board=False is NOT auto-added to board, but appears in catalog.
    client.post("/api/experiments", json=form(registry, name="exp-private", harnesses=["codex"], collection="", task_ids=["alpha"], publish_board=False))
    wait_done(client, "exp-private")
    snap0 = client.get("/api/evaluation").json()
    assert snap0["board"]["experiment_ids"] == []
    catalog_ids = [e["id"] for e in client.get("/api/evaluation/experiments").json()["experiments"]]
    assert "exp-private" in catalog_ids

    # Experiment with publish_board=True IS auto-added to board and populates matrix + leaderboard.
    client.post("/api/experiments", json=form(registry, name="exp-board", harnesses=["codex", "claude-code"], collection="", task_ids=["alpha"], publish_board=True))
    wait_done(client, "exp-board")
    snap1 = client.get("/api/evaluation").json()
    assert snap1["board"]["experiment_ids"] == ["exp-board"]
    assert len(snap1["cells"]) == 2
    assert snap1["leaderboard"][0]["model_id"] == "agent-model"
    assert snap1["leaderboard"][0]["mean_score"] == pytest.approx(0.75)

    # PUT /api/evaluation enforces revision CAS and supports adding experiments + hiding tasks.
    rev = snap1["board"]["revision"]
    stale = client.put("/api/evaluation", json={"revision": rev + 99, "experiment_ids": ["exp-board"], "hidden_task_ids": [], "hidden_model_ids": []})
    assert stale.status_code == 409
    updated = client.put("/api/evaluation", json={
        "revision": rev,
        "experiment_ids": ["exp-board", "exp-private"],
        "hidden_task_ids": ["alpha"],
        "hidden_model_ids": [],
    })
    assert updated.status_code == 200
    body = updated.json()
    assert body["board"]["revision"] == rev + 1
    assert set(body["board"]["experiment_ids"]) == {"exp-board", "exp-private"}
    assert body["summary"]["visible_tasks"] == 0
    assert body["leaderboard"] == []


def test_error_diagnostics_retry_and_delete(platform):
    client, settings, registry = platform
    # Submit an experiment and wait for completion, then test delete & board cleanup.
    client.post("/api/experiments", json=form(registry, name="exp-ctl", harnesses=["codex"], collection="", task_ids=["alpha"], publish_board=True))
    g = wait_done(client, "exp-ctl")
    assert g["cells"][0]["trial_id"]
    assert g["cells"][0]["reward"] == pytest.approx(0.75)
    assert g["summary"]["scored"] == 1
    assert "exp-ctl" in client.get("/api/evaluation").json()["board"]["experiment_ids"]

    # Simulate a preflight failure cell log + gateway log and verify root-cause extraction.
    cells_path = settings.experiments_dir / "exp-ctl" / "cells.json"
    cells = json.loads(cells_path.read_text())
    cells[0].update(state="failed", status=None, reward=None, error="run_local_trial 退出码 0，没有产生 result.json")
    cells_path.write_text(json.dumps(cells))
    (settings.experiments_dir / "exp-ctl" / "cells" / "0000.log").write_text(
        "ModelServiceFaultError: Selected model protocol has not passed its current\npreflight\n=== attempt 1: no result.json\n"
    )
    gw_dir = settings.state / "platform" / "gateways" / "exp-ctl-0000"
    gw_dir.mkdir(parents=True, exist_ok=True)
    (gw_dir / "availability.json").write_text(json.dumps({"agent-model": {"protocols": []}}))
    (gw_dir / "gateway.log").write_text(
        "LiteLLM Proxy:ERROR - Exception occured - Custom_openaiException - Missing credentials. Received Model Group=agent-model\n"
    )

    inspected = client.get("/api/experiments/exp-ctl").json()
    assert "Selected model protocol has not passed its current preflight" in inspected["cells"][0]["error"]
    assert "Missing credentials" in inspected["cells"][0]["error"]
    assert inspected["error_groups"][0]["count"] == 1
    assert inspected["cells"][0]["has_gateway_log"] is True
    gw_log = client.get("/api/experiments/exp-ctl/cells/0/log", params={"source": "gateway"}).json()
    assert gw_log["source"] == "gateway" and any("Missing credentials" in l for l in gw_log["lines"])

    # Retry re-queues the failed cell and succeeds against the stub.
    retried = client.post("/api/experiments/exp-ctl/retry", json={})
    assert retried.status_code == 200
    g2 = wait_done(client, "exp-ctl")
    assert g2["cells"][0]["state"] == "done" and g2["cells"][0]["status"] == "SCORED"

    # Delete removes experiment, trials, gateway dir, and board entry.
    deleted = client.delete("/api/experiments/exp-ctl")
    assert deleted.status_code == 200 and deleted.json() == {"deleted": "exp-ctl"}
    assert client.get("/api/experiments/exp-ctl").status_code == 404
    assert not (settings.experiments_dir / "exp-ctl").exists()
    assert not (settings.trials_dir / "exp-ctl").exists()
    assert not gw_dir.exists()
    assert "exp-ctl" not in client.get("/api/evaluation").json()["board"]["experiment_ids"]


def test_cell_container_names_match_engine_runtime_and_isolate_prefixes():
    from harbor.environments.lifeworld.engine_runtime import _resource_name
    from harbor.platform.experiments import _cell_container_names

    names_a = set(_cell_container_names("20261210-dsh", 0))
    names_b = set(_cell_container_names("20261210-dsh-1", 0))
    assert "lifeworld-trial-20261210-dsh-0000" in names_a
    assert _resource_name("20261210-dsh-0000") in names_a
    assert f"{_resource_name('20261210-dsh-0000')}-gw" in names_a
    assert _resource_name("20261210-dsh-0000-attempt2") in names_a
    assert names_a.isdisjoint(names_b)


def test_runner_start_cleans_stale_containers_before_requeue(tmp_path, monkeypatch):
    from harbor.platform import experiments as exp_mod
    from harbor.platform.experiments import ContentRoots, Runner

    state = tmp_path / "state"
    exp_dir = state / "platform" / "experiments" / "exp-stale"
    exp_dir.mkdir(parents=True)
    (exp_dir / "config.json").write_text(json.dumps({"name": "exp-stale", "concurrency": 1}))
    (exp_dir / "cells.json").write_text(json.dumps([
        {"index": 0, "state": "running"},
        {"index": 1, "state": "done"},
        {"index": 2, "state": "compiling"},
    ]))
    settings = Settings(
        repo=tmp_path, state=state, models=state / "models.yaml",
        credentials=state / "credentials.env", bundle=None, engine_image="lifeworld-engine:test",
    )
    removed = []
    monkeypatch.setattr(exp_mod, "_remove_cell_containers", lambda name, idx: removed.append((name, idx)))
    runner = Runner(settings, ContentRoots([]), models=None)
    monkeypatch.setattr(runner._thread, "start", lambda: None)
    runner.start()
    assert removed == [("exp-stale", 0), ("exp-stale", 2)]
    cells = json.loads((exp_dir / "cells.json").read_text())
    assert [c["state"] for c in cells] == ["queued", "done", "queued"]


def test_latest_attempt_status_hides_stale_prior_fault_and_exposes_history(platform):
    """When attempt 1 faulted and attempt 2 is running, group overview and cell top-level
    strictly reflect attempt 2 (running, no error), while attempt 1 stays inspectable."""
    client, settings, registry = platform
    client.post("/api/experiments", json=form(registry, name="exp-att", harnesses=["codex"], collection="", task_ids=["alpha"]))
    wait_done(client, "exp-att")

    trial_dir = settings.trials_dir / "exp-att/alpha/codex"
    # Rewrite attempt 1 as a retryable WORLD_ENGINE_FAULTED failure with its own sidecar.
    (trial_dir / "result.json").write_text(json.dumps({
        "status": "WORLD_ENGINE_FAULTED",
        "task_name": "lifeworld/alpha-release-v1-3",
        "started_at": "2026-12-10T00:00:00Z",
        "finished_at": "2026-12-10T00:02:00Z",
        "failures": [{"code": "world_engine_start_failed", "message": "owner lock", "retryable": True}],
    }))
    (trial_dir / "sidecar").mkdir(exist_ok=True)
    (trial_dir / "sidecar/agent.jsonl").write_text(json.dumps(
        {"agent_id": "a1", "metadata": {"model": "m"}, "messages": [{"role": "user", "content": "attempt-1-msg"}]}
    ) + "\n")

    # Attempt 2 is actively running (has config.json + agent/ + sidecar, NO result.json yet).
    att2 = trial_dir / "attempts/attempt-002"
    (att2 / "agent").mkdir(parents=True)
    (att2 / "sidecar").mkdir(parents=True)
    (att2 / "config.json").write_text((trial_dir / "config.json").read_text())
    (att2 / "sidecar/agent.jsonl").write_text(json.dumps(
        {"agent_id": "a2", "metadata": {"model": "m"}, "messages": [{"role": "user", "content": "attempt-2-msg"}]}
    ) + "\n")

    cells_path = settings.experiments_dir / "exp-att" / "cells.json"
    cells = json.loads(cells_path.read_text())
    cells[0].update(state="running", status=None, reward=None, error=None, finished_at=None)
    cells_path.write_text(json.dumps(cells))

    # 1. During active attempt 2: overview & cell top-level must NOT show attempt 1's fault.
    detail = client.get("/api/experiments/exp-att").json()
    c0 = detail["cells"][0]
    assert c0["state"] == "running"
    assert c0["status"] is None
    assert c0["error"] is None
    assert c0["reward"] is None
    assert c0["attempt_current"] == 2
    assert c0["attempt_count"] == 2
    assert [a["attempt"] for a in c0["attempts"]] == [1, 2]
    assert c0["attempts"][0]["status"] == "WORLD_ENGINE_FAULTED"
    assert "world_engine_start_failed" in c0["attempts"][0]["error"]
    assert c0["attempts"][1]["state"] == "running"
    assert c0["attempts"][1]["status"] is None and c0["attempts"][1]["error"] is None
    assert detail["summary"]["faulted"] == 0
    assert detail["error_groups"] == []

    overview = next(e for e in client.get("/api/experiments").json()["experiments"] if e["name"] == "exp-att")
    assert overview["state"] == "running"
    assert overview["faulted"] == 0
    assert overview["last_error"] is None

    # 2. Both attempt 1 and attempt 2 detail pages + raw endpoints serve their own attempt's data.
    tid = c0["trial_id"]
    p1 = client.get(f"/runs/{tid}?attempt=1")
    assert p1.status_code == 200 and f"../../api/runs/{tid}/attempts/1/raw" in p1.text
    assert client.get(f"/api/runs/{tid}/attempts/1/raw/agent-view-0.json").json()["turns"][0]["text"]["t"] == "attempt-1-msg"
    assert client.get(f"/api/runs/{tid}/attempts/2/raw/agent-view-0.json").json()["turns"][0]["text"]["t"] == "attempt-2-msg"
    assert client.get(f"/api/runs/{tid}/raw/agent-view-0.json").json()["turns"][0]["text"]["t"] == "attempt-2-msg"
    assert client.get(f"/runs/{tid}?attempt=99").status_code == 404

    # 3. Once attempt 2 finishes SCORED, latest shows SCORED (0.9) while attempt 1 stays WORLD_ENGINE_FAULTED.
    (att2 / "result.json").write_text(json.dumps({
        "status": "SCORED",
        "task_name": "lifeworld/alpha-release-v1-3",
        "verifier_result": {"rewards": {"reward": 0.9}},
        "started_at": "2026-12-10T00:03:00Z",
        "finished_at": "2026-12-10T00:10:00Z",
    }))
    cells[0].update(state="done", status="SCORED", reward=0.9, error=None, finished_at=time.time())
    cells_path.write_text(json.dumps(cells))

    done_detail = client.get("/api/experiments/exp-att").json()
    c0_done = done_detail["cells"][0]
    assert c0_done["status"] == "SCORED" and c0_done["reward"] == pytest.approx(0.9)
    assert c0_done["error"] is None
    assert done_detail["summary"]["scored"] == 1 and done_detail["summary"]["faulted"] == 0
    assert c0_done["attempts"][0]["status"] == "WORLD_ENGINE_FAULTED"
    assert c0_done["attempts"][1]["status"] == "SCORED" and c0_done["attempts"][1]["reward"] == pytest.approx(0.9)


def test_rejudge_resumes_frozen_evidence_without_rerunning_agent(platform):
    from harbor.platform.rejudge import publish_rejudge_result

    client, settings, registry = platform
    (settings.repo / "scripts/rejudge_local_trial.sh").write_text(
        """#!/usr/bin/env bash
set -e
python3 - "$1" <<'PY'
import sys
from pathlib import Path
from harbor.platform.rejudge import publish_rejudge_result
from harbor.environments.lifeworld.judge_recovery import JOURNAL
import json

trial_dir = Path(sys.argv[1])
publish_rejudge_result(trial_dir, {
    "rewards": {"reward": 0.88},
    "score_breakdown": {"status": "SCORED", "normalized_score": 0.88},
    "status": "SCORED",
    "failures": [],
})
j = json.loads((trial_dir / JOURNAL).read_text())
j["status"] = "complete"
(trial_dir / JOURNAL).write_text(json.dumps(j))
PY
"""
    )

    client.post("/api/experiments", json=form(registry, name="exp-rj", harnesses=["codex"], collection="", task_ids=["alpha"]))
    wait_done(client, "exp-rj")

    trial_dir = settings.trials_dir / "exp-rj/alpha/codex"
    (trial_dir / "verifier").mkdir(exist_ok=True)
    (trial_dir / "verifier/judge-input.json").write_text(json.dumps({"trial": "exp-rj-0000"}))
    (trial_dir / "judge-recovery.json").write_text(json.dumps({
        "trial": "exp-rj-0000", "input_digest": "abc", "status": "pending",
    }))
    (trial_dir / "result.json").write_text(json.dumps({
        "status": "EVALUATOR_FAULTED",
        "task_name": "lifeworld/alpha-release-v1-3",
        "verifier_result": {"rewards": None},
        "failures": [
            {"status": "AGENT_FAILED", "code": "agent_timeout", "message": "timed out", "retryable": False},
            {"status": "MODEL_SERVICE_FAULTED", "code": "judge_evidence_read_limit", "message": "budget", "retryable": True},
            {"status": "EVALUATOR_FAULTED", "code": "judge_scoring_pending", "message": "pending", "retryable": False},
        ],
    }))
    cells_path = settings.experiments_dir / "exp-rj/cells.json"
    cells = json.loads(cells_path.read_text())
    cells[0].update(state="done", status="EVALUATOR_FAULTED", reward=None, error="judge_scoring_pending")
    cells_path.write_text(json.dumps(cells))

    before = client.get("/api/experiments/exp-rj").json()
    assert before["cells"][0]["can_rejudge"] is True

    resp = client.post("/api/experiments/exp-rj/rejudge", json={"indices": [0]})
    assert resp.status_code == 200
    after = wait_done(client, "exp-rj")
    c0 = after["cells"][0]
    # Raw result.json preserves AGENT_FAILED/agent_timeout, while platform displays scored timeout as SCORED without error.
    raw_res = json.loads((trial_dir / "result.json").read_text())
    assert raw_res["status"] == "AGENT_FAILED"
    assert c0["status"] == "SCORED"
    assert c0["timeout_reason"] == "agent_timeout"
    assert c0["reward"] == pytest.approx(0.88)
    # Completed frozen-evidence trials remain re-judgeable on demand.
    assert c0["can_rejudge"] is True
    assert c0["error"] is None
    assert after["error_groups"] == []
    assert after["summary"]["scored"] == 1

    # Bulk rejudge without explicit indices only targets pending/running trials (not already complete).
    assert client.post("/api/experiments/exp-rj/rejudge", json={}).status_code == 400
    # Explicit per-cell rejudge succeeds even when judge-recovery.json is already complete.
    resp2 = client.post("/api/experiments/exp-rj/rejudge", json={"indices": [0], "attempt": 1})
    assert resp2.status_code == 200
    wait_done(client, "exp-rj")

    # Direct publish_rejudge_result updates result.verifier_result.score_breakdown/status/failures
    # so /api/evaluation never reads a stale pre-rejudge EVALUATOR_FAULTED scorecard.
    stale_dir = settings.trials_dir / "exp-rj/alpha/stale-test"
    stale_dir.mkdir(parents=True)
    (stale_dir / "result.json").write_text(json.dumps({
        "status": "EVALUATOR_FAULTED",
        "verifier_result": {
            "rewards": None,
            "status": "EVALUATOR_FAULTED",
            "score_breakdown": {
                "schema_id": "lifeworld.scorecard",
                "status": "EVALUATOR_FAULTED",
                "valid": False,
                "task_success": None,
                "normalized_score": 0.74,
            },
            "failures": [{"status": "MODEL_SERVICE_FAULTED", "code": "judge_evidence_read_limit", "message": "budget"}],
        },
        "failures": [
            {"status": "AGENT_FAILED", "code": "agent_timeout", "message": "timed out"},
            {"status": "MODEL_SERVICE_FAULTED", "code": "judge_evidence_read_limit", "message": "budget"},
            {"status": "EVALUATOR_FAULTED", "code": "judge_scoring_pending", "message": "pending"},
        ],
    }))
    summary = publish_rejudge_result(stale_dir, {
        "rewards": {"reward": 0.75},
        "score_breakdown": {
            "schema_id": "lifeworld.scorecard",
            "status": "SCORED",
            "valid": True,
            "task_success": False,
            "normalized_score": 0.75,
        },
        "status": "SCORED",
        "failures": [],
    })
    assert summary["status"] == "AGENT_FAILED" and summary["reward"] == pytest.approx(0.75)
    updated_res = json.loads((stale_dir / "result.json").read_text())
    assert updated_res["verifier_result"]["rewards"]["lifeworld_score"] == pytest.approx(0.75)
    assert updated_res["verifier_result"]["score_breakdown"]["valid"] is True
    assert updated_res["verifier_result"]["score_breakdown"]["normalized_score"] == pytest.approx(0.75)
    assert updated_res["verifier_result"]["status"] == "AGENT_FAILED"
    assert [f["code"] for f in updated_res["verifier_result"]["failures"]] == ["agent_timeout"]

    # Direct publish_rejudge_result on a clean trial (no agent_timeout) transitions to SCORED.
    clean_dir = settings.trials_dir / "clean-rj"
    clean_dir.mkdir(parents=True)
    (clean_dir / "result.json").write_text(json.dumps({
        "status": "EVALUATOR_FAULTED",
        "failures": [{"status": "MODEL_SERVICE_FAULTED", "code": "judge_deadline", "message": "timeout"}],
    }))
    summary = publish_rejudge_result(clean_dir, {
        "rewards": {"reward": 0.92},
        "score_breakdown": {"status": "SCORED", "normalized_score": 0.92},
        "status": "SCORED",
        "failures": [],
    })
    assert summary["status"] == "SCORED" and summary["reward"] == pytest.approx(0.92)
    assert json.loads((clean_dir / "result.json").read_text())["failures"] == []


def test_scored_agent_timeout_and_world_deadline_display_as_scored(platform):
    client, settings, registry = platform
    client.post("/api/experiments", json=form(registry, name="exp-to", harnesses=["codex", "claude-code"], collection="", task_ids=["alpha"]))
    wait_done(client, "exp-to")

    codex_dir = settings.trials_dir / "exp-to/alpha/codex"
    (codex_dir / "result.json").write_text(json.dumps({
        "status": "AGENT_FAILED",
        "task_name": "lifeworld/alpha-release-v1-3",
        "verifier_result": {"rewards": {"reward": 0.985}},
        "failures": [{"status": "AGENT_FAILED", "code": "world_deadline", "message": "deadline reached"}],
    }))
    claude_dir = settings.trials_dir / "exp-to/alpha/claude-code"
    (claude_dir / "result.json").write_text(json.dumps({
        "status": "AGENT_FAILED",
        "task_name": "lifeworld/alpha-release-v1-3",
        "verifier_result": {"rewards": {"reward": 0.4}},
        "failures": [{"status": "AGENT_FAILED", "code": "agent_timeout", "message": "timed out"}],
    }))
    cells_path = settings.experiments_dir / "exp-to/cells.json"
    cells = json.loads(cells_path.read_text())
    cells[0].update(state="done", status="AGENT_FAILED", reward=0.985, error="world_deadline: deadline reached")
    cells[1].update(state="done", status="AGENT_FAILED", reward=0.4, error="agent_timeout: timed out")
    cells_path.write_text(json.dumps(cells))

    detail = client.get("/api/experiments/exp-to").json()
    assert detail["summary"]["scored"] == 2
    assert detail["summary"]["faulted"] == 0
    assert detail["error_groups"] == []
    assert [c["status"] for c in detail["cells"]] == ["SCORED", "SCORED"]
    assert [c["error"] for c in detail["cells"]] == [None, None]
    assert [c["timeout_reason"] for c in detail["cells"]] == ["world_deadline", "agent_timeout"]

    overview = next(e for e in client.get("/api/experiments").json()["experiments"] if e["name"] == "exp-to")
    assert overview["scored"] == 2 and overview["last_error"] is None

    runs = [r for r in client.get("/api/runs").json()["runs"] if r["experiment"] == "exp-to"]
    assert len(runs) == 2
    assert all(r["status"] == "SCORED" and r["error"] is None for r in runs)
    assert {r["timeout_reason"] for r in runs} == {"world_deadline", "agent_timeout"}


def test_single_cell_cancel_and_reset_complete_checkpoints(platform, tmp_path):
    from harbor.platform.rejudge import _reset_complete_checkpoints, can_rejudge_attempt

    client, settings, registry = platform
    client.post("/api/experiments", json=form(registry, name="exp-sc", harnesses=["codex", "claude-code"], collection="", task_ids=["alpha"]))
    wait_done(client, "exp-sc")

    # Simulate two active cells and cancel only index 0.
    cells_path = settings.experiments_dir / "exp-sc/cells.json"
    cells = json.loads(cells_path.read_text())
    cells[0]["state"] = "queued"
    cells[1]["state"] = "queued"
    cells_path.write_text(json.dumps(cells))

    resp = client.post("/api/experiments/exp-sc/cancel", json={"indices": [0]})
    assert resp.status_code == 200
    updated = resp.json()["cells"]
    assert updated[0]["state"] == "cancelled"
    assert updated[1]["state"] == "queued"

    # Resetting completed judge checkpoints preserves digest invariants while marking groups pending.
    tdir = tmp_path / "trial-complete"
    groups_dir = tdir / "verifier" / "judge-groups"
    groups_dir.mkdir(parents=True)
    (tdir / "verifier" / "evidence.json").write_text("{}")
    (tdir / "verifier" / "judge-input.json").write_text(json.dumps({
        "trial": "t1", "evidence": "verifier/evidence.json",
    }))
    journal = {"trial": "t1", "input_digest": "d1", "status": "complete"}
    (tdir / "judge-recovery.json").write_text(json.dumps(journal))
    grp_file = groups_dir / "g0.json"
    grp_file.write_text(json.dumps({
        "group": {"task": "a", "component": "c", "item": "i", "group": 0},
        "input_digest": "fp0",
        "status": "complete",
        "result": {"criteria": []},
    }))
    assert can_rejudge_attempt(tdir, include_complete=True) is True
    assert can_rejudge_attempt(tdir, include_complete=False) is False
    _reset_complete_checkpoints(tdir, journal)
    assert json.loads((tdir / "judge-recovery.json").read_text())["status"] == "pending"
    reset_grp = json.loads(grp_file.read_text())
    assert set(reset_grp) == {"group", "input_digest", "status"}
    assert reset_grp["status"] == "pending"


def test_eval_board_attempts_and_cell_actions(platform):
    client, settings, registry = platform
    client.post("/api/experiments", json=form(registry, name="exp-ev", harnesses=["codex"], collection="", task_ids=["alpha"]))
    wait_done(client, "exp-ev")

    trial_dir = settings.trials_dir / "exp-ev/alpha/codex"
    (trial_dir / "verifier").mkdir(exist_ok=True)
    (trial_dir / "verifier/evidence.json").write_text("{}")
    (trial_dir / "verifier/judge-input.json").write_text(json.dumps({
        "trial": "exp-ev-0000", "evidence": "verifier/evidence.json",
    }))
    (trial_dir / "judge-recovery.json").write_text(json.dumps({
        "trial": "exp-ev-0000", "input_digest": "abc", "status": "complete",
    }))
    att2 = trial_dir / "attempts/attempt-002"
    (att2 / "agent").mkdir(parents=True)
    (att2 / "verifier").mkdir(parents=True)
    (att2 / "config.json").write_text((trial_dir / "config.json").read_text())
    (att2 / "result.json").write_text(json.dumps({
        "trial_name": "exp-ev-0000-attempt2",
        "status": "SCORED",
        "task_name": "lifeworld/alpha-release-v1-3",
        "started_at": "2026-12-11T05:00:00Z",
        "finished_at": "2026-12-11T05:10:00Z",
        "verifier_result": {"rewards": {"reward": 0.91}},
    }))
    (att2 / "verifier/evidence.json").write_text("{}")
    (att2 / "verifier/judge-input.json").write_text(json.dumps({
        "trial": "exp-ev-0000-attempt2", "evidence": "verifier/evidence.json",
    }))
    (att2 / "judge-recovery.json").write_text(json.dumps({
        "trial": "exp-ev-0000-attempt2", "input_digest": "def", "status": "complete",
    }))

    snap = client.get("/api/evaluation").json()
    cell = next(c for c in snap["cells"] if c["trial"]["experiment_id"] == "exp-ev")
    tr_row = cell["trial"]
    assert tr_row["cell_index"] == 0
    assert tr_row["can_retry"] is True
    assert tr_row["can_rejudge"] is True
    assert tr_row["can_cancel"] is False
    assert [a["attempt_index"] for a in tr_row["attempts"]] == [1, 2]
    assert tr_row["attempts"][0]["url"].endswith("?attempt=1")
    assert tr_row["attempts"][1]["url"].endswith("?attempt=2")
    assert all(a["can_rejudge"] is True for a in tr_row["attempts"])

    # Verify /runs page includes the dedicated Attempt column & Stop label.
    html = client.get("/runs").text
    assert "runs_col_attempt" in html and "runs_exp_stop_cell" in html

    # When a cell is actively re-judging, /api/evaluation flags rejudging=True on that attempt.
    cells_path = settings.experiments_dir / "exp-ev/cells.json"
    raw_cells = json.loads(cells_path.read_text())
    raw_cells[0]["state"] = "running"
    raw_cells[0]["rejudging_attempt"] = 2
    cells_path.write_text(json.dumps(raw_cells))
    snap_rj = client.get("/api/evaluation").json()
    tr_rj = next(c["trial"] for c in snap_rj["cells"] if c["trial"]["experiment_id"] == "exp-ev")
    assert tr_rj["runner_state"] == "running"
    assert tr_rj["rejudging"] is True
    assert tr_rj["can_cancel"] is True
    assert tr_rj["can_rejudge"] is False
    assert [a["rejudging"] for a in tr_rj["attempts"]] == [False, True]


def test_retry_trial_existing_max_attempt(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "retry_trial",
        Path(__file__).resolve().parents[4] / "scripts/retry_trial.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    base = {"trials_dir": str(tmp_path), "trial_name": "exp-0000", "artifact_subdir": "exp/alpha/codex"}
    assert mod.existing_max_attempt(base) == 0
    root = tmp_path / "exp/alpha/codex"
    root.mkdir(parents=True)
    (root / "config.json").write_text("{}")
    assert mod.existing_max_attempt(base) == 1
    att2 = root / "attempts/attempt-002"
    att2.mkdir(parents=True)
    (att2 / "config.json").write_text("{}")
    assert mod.existing_max_attempt(base) == 2
    att5 = root / "attempts/attempt-005"
    att5.mkdir(parents=True)
    (att5 / "result.json").write_text("{}")
    assert mod.existing_max_attempt(base) == 5


def test_rejudge_publish_clears_stale_exception_info_on_scored(tmp_path):
    from harbor.platform.rejudge import publish_rejudge_result

    (tmp_path / "result.json").write_text(
        json.dumps(
            {
                "status": "EVALUATOR_FAULTED",
                "exception_info": {
                    "exception_type": "EvaluatorFaultError",
                    "exception_message": "Judge scoring awaits continuation on frozen Trial evidence",
                },
                "failures": [
                    {"code": "judge_scoring_pending", "status": "EVALUATOR_FAULTED"}
                ],
            }
        )
    )
    publish_rejudge_result(
        tmp_path, {"status": "SCORED", "rewards": {"reward": 0.55}, "failures": []}
    )
    res = json.loads((tmp_path / "result.json").read_text())
    assert res["status"] == "SCORED"
    assert res["exception_info"] is None

