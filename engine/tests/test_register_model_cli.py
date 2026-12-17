"""Colleague-facing model CLI: own account, HTTP API only, key never on argv."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("register_model", ROOT / "harbor/scripts/register_model.py")
cli = importlib.util.module_from_spec(SPEC)
sys.path.insert(0, str(ROOT / "harbor/scripts"))
SPEC.loader.exec_module(cli)

BASE = ["--platform", "http://p:1", "--username", "alice"]
REGISTER = BASE + ["--alias", "eval-alias", "--upstream-model", "example-model",
                   "--api-base", "http://203.0.113.10:18000/v1", "--context", "524288"]


class FakePlatform:
    calls = []

    def __init__(self, url, username):
        self.url, self.username = url, username

    def call(self, path, body=None, *, timeout=300, filename=None):
        FakePlatform.calls.append((path, body))
        if path == "/api/models" and body is None:
            return {"revision": 6, "models": []}
        return {"model": body["alias"], "revision": 7, "protocols": ["anthropic", "openai", "responses"]}


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    FakePlatform.calls = []
    monkeypatch.setattr(cli, "Platform", FakePlatform)
    monkeypatch.delenv("LIFEWORLD_MODEL_API_KEY", raising=False)


def test_register_sends_platform_and_upstream_names_separately():
    assert cli.main(REGISTER) == 0
    path, body = FakePlatform.calls[-1]
    assert path == "/api/models"
    assert body["alias"] == "eval-alias" and body["upstream_model"] == "example-model"
    assert body["max_input_tokens"] == 524288 and "api_key" not in body
    assert body["supported_endpoints"] == ["/v1/messages", "/v1/chat/completions", "/v1/responses"]


def test_key_comes_from_env_or_hidden_prompt_never_argv(monkeypatch):
    monkeypatch.setenv("LIFEWORLD_MODEL_API_KEY", "sk-from-env")
    assert cli.main(REGISTER) == 0
    assert FakePlatform.calls[-1][1]["api_key"] == "sk-from-env"
    monkeypatch.delenv("LIFEWORLD_MODEL_API_KEY")
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "sk-typed")
    assert cli.main(REGISTER + ["--ask-key"]) == 0
    assert FakePlatform.calls[-1][1]["api_key"] == "sk-typed"
    with pytest.raises(SystemExit):
        cli.parse(REGISTER + ["--api-key", "sk-argv"])  # no such option exists


def test_protocol_subset_and_list_mode(capsys):
    assert cli.main(REGISTER + ["--protocols", "openai"]) == 0
    assert FakePlatform.calls[-1][1]["supported_endpoints"] == ["/v1/chat/completions"]
    assert cli.main(BASE + ["--list"]) == 0
    assert FakePlatform.calls[-1] == ("/api/models", None)
    assert cli.main(REGISTER + ["--protocols", "grpc"]) == 2


def test_missing_registration_fields_are_reported():
    with pytest.raises(SystemExit):
        cli.parse(BASE + ["--alias", "x"])


class EditPlatform(FakePlatform):
    def call(self, path, body=None, *, timeout=300, filename=None, method=None):
        FakePlatform.calls.append((path, body, method))
        if path == "/api/models" and body is None:
            return {"revision": 6, "models": [{"name": "sft_teacher_final", "version": 3}]}
        return {"model": "sft_teacher_final", "version": 4, "changed_fields": sorted(body)}


def test_update_sends_only_given_fields_with_current_version(monkeypatch):
    monkeypatch.setattr(cli, "Platform", EditPlatform)
    assert cli.main(BASE + ["--update", "sft_teacher_final", "--concurrency", "32", "--no-vision"]) == 0
    path, body, method = FakePlatform.calls[-1]
    assert path == "/api/models/sft_teacher_final" and method == "PATCH"
    assert body == {"expected_version": 3, "max_parallel_requests": 32, "supports_vision": False}


def test_update_key_rotation_never_on_argv_and_nothing_to_change(monkeypatch):
    monkeypatch.setattr(cli, "Platform", EditPlatform)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "sk-new")
    assert cli.main(BASE + ["--update", "sft_teacher_final", "--ask-key"]) == 0
    assert FakePlatform.calls[-1][1] == {"expected_version": 3, "api_key": "sk-new"}
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "")
    assert cli.main(BASE + ["--update", "sft_teacher_final", "--ask-key"]) == 2
    assert cli.main(BASE + ["--update", "missing", "--concurrency", "2"]) == 1
