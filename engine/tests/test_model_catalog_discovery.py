"""A public catalog has one YAML per alias and never serializes credentials."""

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from lifeworld.model_service.configuration import configured_model_catalog
from lifeworld.task_package.model_selection import validate_model_selection

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "configure_model_catalog", ROOT / "harbor/scripts/configure_model_catalog.py"
)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def declaration(name, key):
    return {
        "model_name": name,
        "litellm_params": {
            "model": "anthropic/" + name,
            "api_base": "https://example.invalid",
            "api_key": "os.environ/" + key,
        },
        "model_info": {"supported_endpoints": ["/v1/messages"]},
    }


def test_independent_credentials_and_explicit_activation(tmp_path, monkeypatch):
    for alias in ("first", "second"):
        (tmp_path / (alias + ".yaml")).write_text(
            yaml.safe_dump({"model_list": [declaration(alias, alias.upper() + "_KEY")]})
        )
    monkeypatch.setenv("FIRST_KEY", "private-secret")
    output = tmp_path / "private/catalog.json"
    module.write_catalog(tmp_path, output, include=["first"])
    assert [row["model_name"] for row in json.loads(output.read_text())] == ["first"]
    assert "private-secret" not in output.read_text()
    assert output.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="SECOND_KEY"):
        module.write_catalog(tmp_path, output)
    with pytest.raises(ValueError, match="unknown model"):
        configured_model_catalog(tmp_path, include=["missing"])


def test_alias_and_filename_must_match(tmp_path):
    (tmp_path / "wrong.yaml").write_text(
        yaml.safe_dump({"model_list": [declaration("actual", "KEY")]})
    )
    with pytest.raises(ValueError, match="filename"):
        configured_model_catalog(tmp_path)


@pytest.mark.parametrize(
    "value",
    [
        {"model": "https://upstream.invalid"},
        {"api_key": "secret"},
        {"judge_protocol": []},
        {"actor_profiles": {"default": {"model": "first", "protocol": "anthropic"}}},
        {"actor_profiles": {"npc": {"model": "first", "protocol": "openai"}}},
    ],
)
def test_task_model_selection_rejects_credentials_endpoints_and_invalid_profiles(value):
    with pytest.raises(ValueError):
        validate_model_selection(value)


def test_task_actor_profiles_are_explicit_aliases():
    value = {
        "model": "first",
        "actor_profiles": {"clerk": {"model": "second", "protocol": "anthropic"}},
        "judge_model": "judge",
        "judge_protocol": "openai",
    }
    assert validate_model_selection(value) == value


def test_repository_catalog_is_unique_and_credential_free():
    rows = configured_model_catalog(ROOT / "configs/models")
    names = [row["model_name"] for row in rows]
    assert len(names) == len(set(names))
    assert set(names) == {
        path.stem for path in (ROOT / "configs/models").glob("*.yaml")
    }
    assert all(
        row["litellm_params"]["api_key"].startswith("os.environ/") for row in rows
    )


@pytest.mark.parametrize("setting", ["LIFEWORLD_MODEL_ENV", "LIFEWORLD_LITELLM_CONFIG"])
def test_obsolete_model_environment_entrypoints_fail_before_gateway_start(setting):
    import subprocess

    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; export "$2"=retired; start_model_gateway',
            "model-check",
            str(ROOT / "harbor/scripts/model_gateway.sh"),
            setting,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "Retired model setting: " + setting in result.stderr
