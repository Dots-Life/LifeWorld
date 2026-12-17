"""Orchestration invariants without model requests or external tool checkouts."""
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


@pytest.fixture
def modules(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "harbor/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    return {name: importlib.import_module("lifeworld_postprocess." + name)
            for name in ["sources", "config", "runner", "report", "common"]}


def trial(path, name="trial-current", finished=True, harness="claude-code"):
    path.mkdir(parents=True)
    (path / "sidecar").mkdir()
    (path / "result.json").write_text(json.dumps({"id": name, "trial_name": name,
        "status": "SCORED", "finished_at": "2026-10-28T00:00:00Z" if finished else None,
        "agent_info": {"name": harness}, "verifier_result": {"rewards": {"reward": 0}}}))
    (path / "sidecar/manifest.json").write_text(json.dumps({"trial": name}))
    (path / "sidecar/agent.jsonl").write_text('{"messages": []}\n')
    return path


def configuration(tmp_path, source):
    repos = {name: str(tmp_path / name) for name in ["processor", "critic", "forge"]}
    tokenizer = tmp_path / "tokenizer"
    tokenizer.mkdir(exist_ok=True)
    return {"repositories": repos, "inputs": {"trials": [str(source)]}, "auth": {"api_key_env": "TEST_API_KEY"},
            "model": {"user_id": "test", "name": "test", "base_url": "https://example.invalid",
                      "concurrency": 1, "max_output_tokens": 65536},
            "python": sys.executable, "tokenizer": str(tokenizer), "shard_size": 2,
            "processor_policy": {"convert": {"loss_mask_strategy": "preserve"}}}


def test_current_trial_selection_excludes_attempt_archives(modules, tmp_path):
    source = trial(tmp_path / "group/task")
    trial(source / "attempts/attempt-001", name="old")
    selected = modules["sources"].select_trials({"groups": [str(source.parent)]})
    assert len(selected) == 1 and selected[0]["trial_id"] == "trial-current"
    with pytest.raises(ValueError, match="Archived attempts"):
        modules["sources"].select_trials({"trials": [str(source / "attempts/attempt-001")]})


def retry_trial(root):
    relative = "group/task/opencode/attempts/attempt-002"
    source = trial(root / relative, name="preview-retry", harness="opencode")
    config = {"trial_name": "preview-retry", "trials_dir": str(root), "artifact_subdir": relative}
    result = json.loads((source / "result.json").read_text())
    result["config"] = config
    (source / "result.json").write_text(json.dumps(result))
    (source / "config.json").write_text(json.dumps(config))
    return source


def test_independent_retry_is_explicitly_selectable(modules, tmp_path):
    source = retry_trial(tmp_path / "spool")
    selected = modules["sources"].select_trials({"trials": [str(source)]})
    assert len(selected) == 1
    assert selected[0]["trial_name"] == "preview-retry"
    assert selected[0]["group"] == "group"
    assert selected[0]["task"] == "task"
    modules["sources"].verify_sources(selected)


def test_cold_retry_requires_original_archive_owner(modules, tmp_path):
    source = retry_trial(tmp_path / "spool")
    config = json.loads((source / "config.json").read_text())
    cold = tmp_path / "cold" / config["artifact_subdir"]
    cold.parent.mkdir(parents=True)
    source.rename(cold)
    with pytest.raises(ValueError, match="Archived attempts"):
        modules["sources"].select_trials({"trials": [str(cold)]})
    receipt = cold / "archive-manifest.json"
    receipt.write_text(json.dumps({"trial_id": "preview-retry", "source": str(source)}))
    assert len(modules["sources"].select_trials({"trials": [str(cold)]})) == 1
    receipt.write_text(json.dumps({"trial_id": "another-trial", "source": str(source)}))
    with pytest.raises(ValueError, match="Archived attempts"):
        modules["sources"].select_trials({"trials": [str(cold)]})


@pytest.mark.parametrize("document", ["result.json", "config.json", "sidecar/manifest.json"])
def test_retry_owners_must_match(modules, tmp_path, document):
    source = retry_trial(tmp_path / "spool")
    path = source / document
    value = json.loads(path.read_text())
    value["trial" if document.startswith("sidecar") else "trial_name"] = "another-trial"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="Archived attempts"):
        modules["sources"].select_trials({"trials": [str(source)]})


def test_copied_retry_cannot_reuse_original_identity(modules, tmp_path):
    source = retry_trial(tmp_path / "spool")
    copied = source.parent / "attempt-003"
    source.rename(copied)
    with pytest.raises(ValueError, match="Archived attempts"):
        modules["sources"].select_trials({"trials": [str(copied)]})


@pytest.mark.parametrize("harness", ["claude-code", "codex", "dsh", "openclaw", "opencode", "openhands-sdk"])
def test_six_harnesses_select_only_canonical_agent_sidecar(modules, tmp_path, harness):
    source = trial(tmp_path / harness, harness=harness)
    (source / "sidecar/judge.jsonl").write_text('{"principal":"judge"}\n')
    selected = modules["sources"].select_trials({"trials": [str(source)]})
    assert len(selected) == 1
    assert selected[0]["harness"] == harness
    assert selected[0]["source_file"] == str(source / "sidecar/agent.jsonl")
    assert selected[0]["records"] == 1


@pytest.mark.parametrize("harness", ["unknown-harness", None, ["codex"]])
def test_unverified_harness_is_rejected(modules, tmp_path, harness):
    source = trial(tmp_path / "unsupported", harness=harness)
    with pytest.raises(ValueError, match="No verified Processor adapter"):
        modules["sources"].select_trials({"trials": [str(source)]})


@pytest.mark.parametrize("branch", ["lifeworld-v3.2", "lifeworld-v3.1", "main", "colleague/work"])
def test_dirty_repository_requires_owned_work_branch(modules, tmp_path, branch):
    repo = tmp_path / "tool"
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    repo.mkdir()
    git("init", "--quiet", "--initial-branch=" + branch)
    tracked = repo / "tracked.txt"
    tracked.write_text("committed")
    git("add", "tracked.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "fixture")
    assert modules["common"].repository_identity(repo)["dirty"] is False
    tracked.write_text("modified")
    if branch in {"lifeworld-v3.1", "lifeworld-v3.2"}:
        identity = modules["common"].repository_identity(repo)
        assert identity["branch"] == branch and identity["dirty"] is True
        (repo / "untracked.txt").write_text("new source")
        changed = modules["common"].repository_identity(repo)
        assert changed != identity
        assert "untracked.txt" in changed["untracked"]
    else:
        with pytest.raises(ValueError, match="Modified tool repository"):
            modules["common"].repository_identity(repo)


def test_source_identity_and_completion_required(modules, tmp_path):
    source = trial(tmp_path / "task", finished=False)
    with pytest.raises(ValueError, match="not finished"):
        modules["sources"].select_trials({"trials": [str(source)]})
    value = json.loads((source / "result.json").read_text())
    value["finished_at"] = "finished"
    (source / "result.json").write_text(json.dumps(value))
    (source / "sidecar/manifest.json").write_text('{"trial":"different-attempt"}')
    with pytest.raises(ValueError, match="identity differ"):
        modules["sources"].select_trials({"trials": [str(source)]})


def test_changed_sources_rejected(modules, tmp_path):
    source = trial(tmp_path / "task")
    selected = modules["sources"].select_trials({"trials": [str(source)]})
    (source / "sidecar/agent.jsonl").write_text('{"messages": ["changed"]}\n')
    with pytest.raises(ValueError, match="source changed"):
        modules["sources"].verify_sources(selected)


def test_plan_and_completed_resume_do_not_call_models(modules, monkeypatch, tmp_path):
    source = trial(tmp_path / "task")
    cfg = configuration(tmp_path, source)
    runner = modules["runner"]
    monkeypatch.setattr(runner, "identity", lambda config: {"fixed": "version"})
    calls = []
    monkeypatch.setattr(runner, "child_environment", lambda config: {})
    def execute(stage, root, config, env):
        calls.append(stage)
        path = root / (stage + "-fixture.json")
        path.write_text('{"complete":true}')
        return [path.name]
    monkeypatch.setattr(runner, "execute_stage", execute)
    monkeypatch.setattr(modules["report"], "write_report", lambda *args: {"status": "complete"})
    output = tmp_path / "output"
    assert runner.run_pipeline(cfg, output, plan_only=True)["model_requests_sent"] == 0
    assert calls == []
    runner.run_pipeline(cfg, output, resume=True)
    # The model Critic is off by default.
    assert calls == [stage for stage in runner.STAGES if stage != "critic"]
    calls.clear()
    runner.run_pipeline(cfg, output, resume=True)
    assert calls == []
    (output / "labels-fixture.json").write_text('{"tampered":true}')
    with pytest.raises(ValueError, match="artifact changed"):
        runner.run_pipeline(cfg, output, resume=True)
    assert calls == []


def test_resume_refuses_changed_config_identity(modules, monkeypatch, tmp_path):
    source = trial(tmp_path / "task")
    cfg = configuration(tmp_path, source)
    runner = modules["runner"]
    monkeypatch.setattr(runner, "identity", lambda config: {"version": 1})
    output = tmp_path / "output"
    runner.run_pipeline(cfg, output, plan_only=True)
    monkeypatch.setattr(runner, "identity", lambda config: {"version": 2})
    with pytest.raises(ValueError, match="identity changed"):
        runner.run_pipeline(cfg, output, resume=True)


def test_python_virtualenv_symlink_is_not_resolved(modules, tmp_path):
    source = trial(tmp_path / "task")
    cfg = configuration(tmp_path, source)
    for name, marker in [("processor", "run.py"), ("critic", "dots_critic/qa_v2.py"),
                         ("forge", "capability_labeling/main.py")]:
        path = Path(cfg["repositories"][name]) / marker
        path.parent.mkdir(parents=True)
        path.touch()
    venv = tmp_path / "venv/bin/python"
    venv.parent.mkdir(parents=True)
    venv.symlink_to(sys.executable)
    cfg["python"] = str(venv)
    cfg.pop("processor_policy")
    cfg["model"].pop("name")
    file = tmp_path / "config.yaml"
    file.write_text(yaml.safe_dump(cfg))
    loaded = modules["config"].load_config(file)
    assert loaded["python"] == str(venv)


def test_native_needs_review_exit_is_only_accepted_explicitly(modules, tmp_path):
    command = [sys.executable, "-c", "raise SystemExit(2)"]
    modules["common"].run_command(command, cwd=tmp_path, env={}, log=tmp_path / "review.log", success_codes=(0, 2))
    with pytest.raises(ValueError, match="exit 2"):
        modules["common"].run_command(command, cwd=tmp_path, env={}, log=tmp_path / "failed.log")


def _loadable(modules, tmp_path, **extra):
    source = trial(tmp_path / "task")
    cfg = configuration(tmp_path, source)
    for name, marker in [("processor", "run.py"), ("critic", "dots_critic/qa_v2.py"),
                         ("forge", "capability_labeling/main.py")]:
        path = Path(cfg["repositories"][name]) / marker
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    cfg.pop("processor_policy")
    cfg.update(extra)
    file = tmp_path / "config.yaml"
    file.write_text(yaml.safe_dump(cfg))
    return file


def test_critic_is_off_by_default_and_runs_only_when_enabled(modules, tmp_path):
    load, runner = modules["config"].load_config, modules["runner"]
    default = load(_loadable(modules, tmp_path / "a"))
    assert default["stages"] == {"critic": False}
    assert "critic" not in runner.enabled_stages(default)
    enabled = load(_loadable(modules, tmp_path / "b", stages={"critic": True}))
    assert runner.enabled_stages(enabled) == runner.STAGES
    for index, bad in enumerate(({"critic": "yes"}, {"labels": False})):
        with pytest.raises(ValueError, match="critic switch"):
            load(_loadable(modules, tmp_path / f"bad{index}", stages=bad))
