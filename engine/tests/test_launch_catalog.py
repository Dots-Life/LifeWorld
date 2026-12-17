"""The executable launch catalog preserves secrets privately and excludes untested models."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_script():
    spec = importlib.util.spec_from_file_location(
        "render_launch_catalog", ROOT / "harbor/scripts/render_launch_catalog.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def templates(tmp_path):
    from harbor.models.trial.config import TrialConfig, TaskConfig, AgentConfig

    manual = TrialConfig(task=TaskConfig(path=tmp_path))
    manual.environment.kwargs.update(
        {
            role + "_model_service": {
                "model": "model-a",
                "protocol": "anthropic",
                "base_url": "https://gateway.invalid",
            }
            for role in ("actor", "judge")
        }
    )
    agent = manual.model_copy(deep=True)
    agent.agent = AgentConfig(
        name="claude-code",
        model_name="model-a",
        env={"ANTHROPIC_API_KEY": "fixture-secret-long-value"},
    )
    return manual, agent


def test_catalog_preserves_private_config_and_gates_unchecked_models(
    tmp_path, monkeypatch
):
    module = load_script()
    manual, agent = templates(tmp_path)
    monkeypatch.setattr(module, "_trial_configs", lambda *_: [manual])
    monkeypatch.setattr(module, "_development_agent_template", lambda *_: agent)
    profiles = [
        {
            "model_name": "model-a",
            "model_info": {"supported_endpoints": ["/v1/messages"]},
        },
        {
            "model_name": "model-b",
            "model_info": {"supported_endpoints": ["/v1/chat/completions"]},
        },
    ]
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(profiles))
    digest = hashlib.sha256(
        json.dumps(profiles[0], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    (tmp_path / "availability.json").write_text(
        json.dumps(
            {
                "model-a": {
                    "digest": digest,
                    "protocols": ["anthropic"],
                    "unavailable_reason": None,
                }
            }
        )
    )
    output = tmp_path / "launch.json"
    module.render(tmp_path / "manual.yaml", tmp_path / "agent.yaml", path, output)
    from harbor.content_development.launch_options import LaunchCatalog

    catalog = LaunchCatalog.load(output)
    assert (
        catalog.harnesses[0].agent.env["ANTHROPIC_API_KEY"]
        == "fixture-secret-long-value"
    )
    assert output.stat().st_mode & 0o777 == 0o600
    assert catalog.models[1].unavailable_reason
    assert "fixture-secret" not in json.dumps(catalog.public())
    assert catalog.resources[1].unavailable_reason
    assert {
        harness.id for harness in catalog.harnesses if not harness.unavailable_reason
    } == {"claude-code", "codex", "dsh", "openclaw", "opencode", "openhands-sdk"}
    with pytest.raises(ValueError, match="未通过"):
        catalog.resolve("agent", {"model": "model-b"})


def test_platform_renderer_declares_independent_world_role_defaults(monkeypatch):
    import runpy

    namespace = runpy.run_path(str(ROOT / "harbor/scripts/render_cua_job.py"))
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "https://gateway.invalid")
    monkeypatch.setenv("LIFEWORLD_MODEL_NAME", "different-agent-model")
    for role in ("ACTOR", "JUDGE"):
        monkeypatch.delenv(f"LIFEWORLD_{role}_MODEL", raising=False)
        monkeypatch.delenv(f"LIFEWORLD_{role}_PROTOCOL", raising=False)
    result = namespace["world_model_services"]()
    assert result["actor_model_service"]["model"] == "claude-opus-4-8"
    assert result["judge_model_service"]["model"] == "claude-opus-4-8"
    monkeypatch.setenv("LIFEWORLD_ACTOR_MODEL", "actor-custom")
    monkeypatch.setenv("LIFEWORLD_ACTOR_PROTOCOL", "responses")
    result = namespace["world_model_services"]()
    assert result["actor_model_service"]["model"] == "actor-custom"
    assert result["actor_model_service"]["protocol"] == "responses"
    assert result["judge_model_service"]["model"] == "claude-opus-4-8"
    monkeypatch.setenv("LIFEWORLD_JUDGE_PROTOCOL", "unsupported")
    with pytest.raises(SystemExit):
        namespace["world_model_services"]()


def test_nex_template_selects_native_provider_without_duplicate_placeholder(
    tmp_path, monkeypatch
):
    from harbor.content_development.launch_options import LaunchCatalog

    module = load_script()
    manual, agent = templates(tmp_path)
    for config in (manual, agent):
        config.environment.import_path = (
            "harbor.environments.lifeworld:LifeWorldNexEnvironment"
        )
        config.environment.kwargs["nex"] = {
            "image": "registry.invalid/carrier@sha256:" + "a" * 64
        }
    monkeypatch.setattr(module, "_trial_configs", lambda *_: [manual])
    monkeypatch.setattr(module, "_development_agent_template", lambda *_: agent)
    profiles = tmp_path / "profiles.json"
    row = {
        "model_name": "model-a",
        "model_info": {"supported_endpoints": ["/v1/messages"]},
    }
    profiles.write_text(json.dumps([row]))
    digest = hashlib.sha256(
        json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    (tmp_path / "availability.json").write_text(
        json.dumps(
            {
                "model-a": {
                    "digest": digest,
                    "protocols": ["anthropic"],
                    "unavailable_reason": None,
                }
            }
        )
    )
    output = tmp_path / "catalog.json"
    module.render(tmp_path / "manual.yaml", tmp_path / "agent.yaml", profiles, output)
    catalog = LaunchCatalog.load(output)
    assert catalog.defaults.resource == "nexsandbox"
    assert [row.id for row in catalog.resources] == ["nexsandbox"]
    assert catalog.resources[0].environment.import_path.endswith(
        ":LifeWorldNexEnvironment"
    )
    assert "nex" not in catalog.public()["resources"][0]


def test_nex_configuration_needs_no_ecs_credentials_or_checkout(tmp_path, monkeypatch):
    import runpy

    namespace = runpy.run_path(str(ROOT / "harbor/scripts/render_cua_job.py"))
    for name in (
        "LIFEWORLD_NATIVE_CLOUD_PYTHON",
        "LIFEWORLD_CUA_IMAGE_ID",
        "LIFEWORLD_CUA_USER_ID",
        "NEX_API_KEY",
        "LIFEWORLD_NEX_DOCKER_AUTH_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(
        "LIFEWORLD_NEX_IMAGE", "registry.invalid/carrier@sha256:" + "a" * 64
    )
    value = namespace["resource_configuration"]("nexsandbox", "owned-run", tmp_path)
    assert set(value) == {"nex"}
    assert "api_key" not in value["nex"]
    assert value["nex"]["sandbox_timeout_sec"] >= 86400 + 600
    monkeypatch.setenv("LIFEWORLD_NEX_IMAGE", "ubuntu:latest")
    with pytest.raises(SystemExit, match="digest"):
        namespace["resource_configuration"]("nexsandbox", "owned-run", tmp_path)
    monkeypatch.setenv(
        "LIFEWORLD_NEX_IMAGE", "registry.invalid/carrier@sha256:" + "a" * 64
    )
    monkeypatch.setenv("LIFEWORLD_NEX_TTL_SEC", "86400")
    with pytest.raises(SystemExit, match="cleanup"):
        namespace["resource_configuration"]("nexsandbox", "owned-run", tmp_path)
