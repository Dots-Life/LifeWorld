"""Registration publishes only a fully checked addition to the durable catalog."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from lifeworld.model_service.configuration import model_digest
from lifeworld.model_service import register
from lifeworld.model_service.registry import initialize_registry, read_registry


def model(name):
    return {
        "model_name": name,
        "litellm_params": {
            "model": "custom_openai/" + name,
            "api_key": "os.environ/MODEL_KEY",
            "api_base": "http://127.0.0.1:18999/v1",
            "max_parallel_requests": 2,
        },
        "model_info": {"supported_endpoints": ["/v1/chat/completions"]},
    }


def checked(row):
    return {
        "digest": model_digest(row),
        "protocols": ["openai"],
        "native_pdf": False,
        "unavailable_reason": None,
    }


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "registry"
    initial = model("original")
    initialize_registry(root, [initial], {"original": checked(initial)})
    monkeypatch.setenv("LIFEWORLD_MODEL_REGISTRY_ROOT", str(root))
    monkeypatch.setenv("LIFEWORLD_MODEL_PROXY_WORKERS", "32")
    credentials = tmp_path / "private.env"
    credentials.write_text("MODEL_KEY=private-test-key\n")
    credentials.chmod(0o600)
    monkeypatch.setenv("LIFEWORLD_MODEL_CREDENTIAL_ENV", str(credentials))
    candidate = tmp_path / "new.yaml"
    candidate.write_text(yaml.safe_dump({"model_list": [model("new")]}))
    return root, candidate


def test_failed_preflight_leaves_registry_unchanged(setup, monkeypatch):
    root, candidate = setup
    before = (root / "current.json").read_bytes()

    def fail(*_):
        raise ValueError("protocol unavailable")

    monkeypatch.setattr(register, "preflight", fail)
    with pytest.raises(ValueError, match="protocol unavailable"):
        register.register(candidate)
    assert (root / "current.json").read_bytes() == before


def test_success_adds_once_preserving_existing_model(setup, monkeypatch):
    root, candidate = setup
    calls = []

    def probe(row, credentials, evidence):
        calls.append(row["model_name"])
        assert register.credential_environment(row, credentials) == {
            "MODEL_KEY": "private-test-key"
        }
        return checked(row)

    monkeypatch.setattr(register, "preflight", probe)
    assert register.register(candidate)["revision"] == 2
    assert register.register(candidate)["already_registered"]
    assert calls == ["new"]
    current = read_registry(root)
    assert current["models"] == [model("original"), model("new")]
    assert "private-test-key" not in (root / "current.json").read_text()
    replacement = model("new")
    replacement["litellm_params"]["api_base"] = "http://different.invalid"
    candidate.write_text(yaml.safe_dump({"model_list": [replacement]}))
    with pytest.raises(ValueError, match="cannot change"):
        register.register(candidate)
    assert read_registry(root) == current


def test_partial_or_stale_preflight_cannot_publish():
    candidate = model("new")
    candidate["model_info"]["supported_endpoints"].append("/v1/messages")
    with pytest.raises(ValueError, match="every declared"):
        register.validate_preflight(candidate, checked(candidate))
    with pytest.raises(ValueError, match="every declared"):
        register.validate_preflight(model("other"), checked(model("new")))


def test_rate_quota_cannot_be_multiplied_by_hot_add(setup, monkeypatch):
    root, candidate = setup
    row = model("new")
    row["litellm_params"]["rpm"] = 20
    candidate.write_text(yaml.safe_dump({"model_list": [row]}))
    monkeypatch.setattr(
        register, "preflight", lambda *_: pytest.fail("should reject before probe")
    )
    with pytest.raises(ValueError, match="shared RPM/TPM"):
        register.register(candidate)
    assert read_registry(root)["revision"] == 1


def test_registration_uses_installed_release_and_rejects_changed_config(tmp_path):
    script = (
        Path(__file__).resolve().parents[1] / "harbor/scripts/reload_platform_models.py"
    )
    spec = importlib.util.spec_from_file_location("reload_models", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    configuration = tmp_path / "boot.env"
    configuration.write_text("export LIFEWORLD_MODEL_REGISTRY_ROOT=/private/registry\n")
    source = tmp_path / "source"
    registrar = source / "world-engine/lifeworld/model_service/register.py"
    registrar.parent.mkdir(parents=True)
    registrar.write_text("# installed entry\n")
    marker = {"file": "/shared/source.tar.gz", "sha256": "a" * 64}
    (source / ".deployment-archive.json").write_text(json.dumps(marker))
    definition = tmp_path / "new.yaml"
    definition.write_text("model_list: []\n")
    deployment = tmp_path / "release.json"
    deployment.write_text(
        json.dumps(
            {
                "sources": {**marker, "target": str(source)},
                "configuration": str(configuration),
                "configuration_sha256": hashlib.sha256(
                    configuration.read_bytes()
                ).hexdigest(),
            }
        )
    )
    command = module.registration_command(deployment, definition)
    assert command[-2:] == [str(configuration), str(definition)]
    assert "restart" not in " ".join(command)
    configuration.write_text("changed\n")
    with pytest.raises(ValueError, match="release digest"):
        module.registration_command(deployment, definition)


def test_bootstrap_restores_added_models_instead_of_sealed_alias_list(
    setup, monkeypatch
):
    import subprocess
    import sys

    root, candidate = setup
    monkeypatch.setattr(register, "preflight", lambda row, *_: checked(row))
    register.register(candidate)
    output = root.parent / "new-gateway/catalog.json"
    script = (
        Path(__file__).resolve().parents[1]
        / "harbor/scripts/configure_model_catalog.py"
    )
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    subprocess.run(
        [
            sys.executable,
            str(script),
            "--directory",
            str(root.parent / "unused-sealed-catalog"),
            "--registry",
            str(root),
            "--output",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(output.read_text()) == [model("original"), model("new")]
    assert "private-test-key" not in output.read_text()
