"""Model editing: versioned replacement, history, key rotation, hot swap."""
import asyncio
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from lifeworld.model_service import register
from lifeworld.model_service import user_models as um
from lifeworld.model_service.configuration import model_digest
from lifeworld.model_service.registry import (
    append_registry,
    bind_registry,
    initialize_registry,
    model_version,
    read_registry,
    registered_snapshot,
    replace_registry,
    version_record,
)
from lifeworld.model_service.dump import write_json

FORM = {"alias": "teacher", "api_base": "http://10.0.0.1:18000/v1",
        "upstream_model": "example-model", "max_input_tokens": 524288}


def receipt(row):
    protocols = sorted({{"/v1/messages": "anthropic", "/v1/chat/completions": "openai",
                         "/v1/responses": "responses"}[e]
                        for e in row["model_info"]["supported_endpoints"]})
    return {"digest": model_digest(row), "protocols": protocols,
            "native_pdf": False, "unavailable_reason": None}


def operator_model():
    return {
        "model_name": "operator-flash",
        "litellm_params": {"model": "custom_openai/flash", "api_base": "http://maas/v1",
                           "api_key": "os.environ/OPERATOR_SECRET_KEY",
                           "max_parallel_requests": 8},
        "model_info": {"max_input_tokens": 65536, "max_output_tokens": 8192,
                       "supported_endpoints": ["/v1/chat/completions"]},
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "registry"
    op = operator_model()
    initialize_registry(root, [op], {op["model_name"]: receipt(op)})
    operator = tmp_path / "models.env"
    operator.write_text("OPERATOR_SECRET_KEY=operator-private-value\n")
    operator.chmod(0o600)
    user = tmp_path / "user-models.env"
    monkeypatch.setenv("LIFEWORLD_MODEL_CREDENTIAL_ENV", str(operator))
    monkeypatch.setenv("LIFEWORLD_USER_MODEL_CREDENTIAL_ENV", str(user))
    probes = []

    def fake_preflight(model, credentials, evidence):
        evidence.mkdir(parents=True, mode=0o700)
        probes.append({"model": model, "credentials": Path(credentials).read_text()})
        return receipt(model)

    monkeypatch.setattr(register, "preflight", fake_preflight)
    kwargs = dict(registry_root=root, operator_credentials=operator, user_credentials=user, workers=4)
    return SimpleNamespace(root=root, operator=operator, user=user, probes=probes, kwargs=kwargs)


def register_teacher(env, key="sk-original"):
    form = {**FORM, **({"api_key": key} if key else {})}
    return um.register_user_model(form, actor="alice", **env.kwargs)


def test_any_staff_user_edits_and_history_records_actor(env):
    register_teacher(env)
    out = um.update_user_model({"alias": "teacher", "expected_version": 1,
                                "max_parallel_requests": 16, "api_base": "http://10.0.0.2:18000/v1"},
                               actor="bob", **env.kwargs)
    assert out["version"] == 2 and set(out["changed_fields"]) == {"api_base", "max_parallel_requests"}
    snapshot = read_registry(env.root)
    meta = version_record(snapshot, "teacher")
    assert meta["registered_by"] == "alice" and meta["updated_by"] == "bob"
    assert [(h["version"], h["actor"]) for h in meta["history"]] == [(1, "alice"), (2, "bob")]
    row = next(r for r in snapshot["models"] if r["model_name"] == "teacher")
    assert row["litellm_params"]["api_base"] == "http://10.0.0.2:18000/v1"
    assert meta["history"][-1]["digest"] == model_digest(row)
    assert "sk-original" not in (env.root / "current.json").read_text()


def test_stale_version_is_rejected_without_publishing(env):
    register_teacher(env)
    um.update_user_model({"alias": "teacher", "expected_version": 1, "max_parallel_requests": 16},
                         actor="bob", **env.kwargs)
    before = (env.root / "current.json").read_bytes()
    with pytest.raises(ValueError, match="v2"):
        um.update_user_model({"alias": "teacher", "expected_version": 1, "max_parallel_requests": 32},
                             actor="carol", **env.kwargs)
    assert (env.root / "current.json").read_bytes() == before
    row = read_registry(env.root)["models"][-1]
    with pytest.raises(ValueError, match="version changed"):
        replace_registry(env.root, row, receipt(row), expected_version=1, actor="x", changed_fields=["x"])


def test_failed_preflight_publishes_nothing_and_keeps_key(env, monkeypatch):
    register_teacher(env)
    before = (env.root / "current.json").read_bytes()
    keys = env.user.read_text()

    def fail(*_):
        raise ValueError("protocol unavailable")

    monkeypatch.setattr(register, "preflight", fail)
    with pytest.raises(ValueError, match="protocol unavailable"):
        um.update_user_model({"alias": "teacher", "expected_version": 1, "api_key": "sk-new"},
                             actor="bob", **env.kwargs)
    assert (env.root / "current.json").read_bytes() == before
    assert env.user.read_text() == keys


def test_blank_key_keeps_and_new_key_rotates(env):
    register_teacher(env)
    variable = um.key_variable("teacher")
    um.update_user_model({"alias": "teacher", "expected_version": 1, "max_parallel_requests": 8},
                         actor="bob", **env.kwargs)
    assert f'{variable}="sk-original"' in env.probes[-1]["credentials"]
    values = dotenv_values(stream=io.StringIO(env.user.read_text()), interpolate=False)
    assert values[variable] == "sk-original"
    out = um.update_user_model({"alias": "teacher", "expected_version": 2, "api_key": "sk-rotated"},
                               actor="carol", **env.kwargs)
    assert out["changed_fields"] == ["api_key"] and "sk-rotated" not in json.dumps(out)
    values = dotenv_values(stream=io.StringIO(env.user.read_text()), interpolate=False)
    assert values[variable] == "sk-rotated"
    assert os.stat(env.user).st_mode & 0o077 == 0
    view = um.public_view(read_registry(env.root)["models"][-1], None,
                          version_record(read_registry(env.root), "teacher"))
    assert "sk-rotated" not in json.dumps(view) and "sk-original" not in json.dumps(view)
    assert view["version"] == 3
    assert view["history"][-1]["changed_fields"] == ["api_key"]


def test_operator_credential_is_kept_never_exposed_or_overwritten(env):
    secret = env.operator.read_text()
    out = um.update_user_model({"alias": "operator-flash", "expected_version": 1,
                                "max_output_tokens": 4096}, actor="bob", **env.kwargs)
    row = next(r for r in read_registry(env.root)["models"] if r["model_name"] == "operator-flash")
    assert row["litellm_params"]["api_key"] == "os.environ/OPERATOR_SECRET_KEY"
    assert "operator-private-value" not in json.dumps(out)
    assert "operator-private-value" not in (env.root / "current.json").read_text()
    assert env.operator.read_text() == secret
    assert not env.user.exists() or "operator-private-value" not in env.user.read_text()
    # A new key switches the operator model to its own user key variable.
    um.update_user_model({"alias": "operator-flash", "expected_version": 2, "api_key": "sk-user"},
                         actor="bob", **env.kwargs)
    row = next(r for r in read_registry(env.root)["models"] if r["model_name"] == "operator-flash")
    assert row["litellm_params"]["api_key"] == "os.environ/" + um.key_variable("operator-flash")
    assert env.operator.read_text() == secret


def test_legacy_records_are_version_one_and_aliases_cannot_be_removed(env, tmp_path):
    snapshot = read_registry(env.root)
    assert "versions" not in snapshot and model_version(snapshot, "operator-flash") == 1
    row = snapshot["models"][0]
    changed = json.loads(json.dumps(row))
    changed["litellm_params"]["max_parallel_requests"] = 2
    out = replace_registry(env.root, changed, receipt(changed), expected_version=1,
                           actor="bob", changed_fields=["max_parallel_requests"])
    history = version_record(out, "operator-flash")["history"]
    assert [h["version"] for h in history] == [1, 2] and history[0]["digest"] == model_digest(row)
    # A schema-valid tamper that redefines without a new version is refused.
    state = tmp_path / "gateway"
    state.mkdir()
    write_json(state / "models.json", [row])
    bind_registry_ok = True
    try:
        bind_registry(state, env.root)
    except ValueError:
        bind_registry_ok = False
    assert not bind_registry_ok  # startup definitions must match the registry


def test_gateway_snapshot_accepts_new_version_but_not_silent_redefinition(env, tmp_path):
    op = read_registry(env.root)["models"][0]
    state = tmp_path / "gateway"
    state.mkdir()
    write_json(state / "models.json", [op])
    bind_registry(state, env.root)
    registered_snapshot(state)
    changed = json.loads(json.dumps(op))
    changed["litellm_params"]["max_parallel_requests"] = 3
    replace_registry(env.root, changed, receipt(changed), expected_version=1, actor="bob",
                     changed_fields=["max_parallel_requests"])
    assert registered_snapshot(state)["models"][0] == changed
    tampered = read_registry(env.root)
    tampered["revision"] += 1
    tampered["models"][0]["litellm_params"]["max_parallel_requests"] = 5
    tampered["availability"]["operator-flash"] = receipt(tampered["models"][0])
    write_json(env.root / "current.json", tampered)
    with pytest.raises(ValueError, match="change or remove"):
        registered_snapshot(state)


@pytest.mark.asyncio
async def test_ensure_model_swaps_deployment_on_digest_change(env, tmp_path, monkeypatch):
    from lifeworld.model_service import hotload

    op = read_registry(env.root)["models"][0]
    state = tmp_path / "gateway"
    state.mkdir()
    write_json(state / "models.json", [op])
    bind_registry(state, env.root)

    class Router:
        def __init__(self):
            self.model_list = []

        def get_model_names(self):
            return [r["model_name"] for r in self.model_list]

        def add_deployment(self, deployment):
            self.model_list.append(deployment.model_dump() if hasattr(deployment, "model_dump") else dict(deployment))

        def delete_deployment(self, id):
            self.model_list = [r for r in self.model_list if r["model_info"]["id"] != id]

    import sys
    import types

    import litellm.proxy

    # ensure_model only uses these two proxy globals; avoid importing the
    # full proxy server (its optional dependencies) in this unit test.
    proxy_server = types.ModuleType("litellm.proxy.proxy_server")
    router = Router()
    proxy_server.llm_router = router
    proxy_server.llm_model_list = [json.loads(json.dumps(op))]
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", proxy_server)
    monkeypatch.setattr(litellm.proxy, "proxy_server", proxy_server, raising=False)
    first = await hotload.ensure_model(state, "operator-flash")
    assert first["version"] == 1 and len(router.model_list) == 1
    assert router.model_list[0]["litellm_params"]["api_key"] == "operator-private-value"
    await hotload.ensure_model(state, "operator-flash")
    assert len(router.model_list) == 1  # unchanged digest: no reload
    changed = json.loads(json.dumps(op))
    changed["litellm_params"]["api_base"] = "http://maas-2/v1"
    replace_registry(env.root, changed, receipt(changed), expected_version=1, actor="bob",
                     changed_fields=["api_base"])
    second = await hotload.ensure_model(state, "operator-flash")
    assert second["version"] == 2 and second["digest"] == model_digest(changed)
    assert [r["model_info"]["id"] for r in router.model_list] == ["lifeworld-" + model_digest(changed) + "-v2"]
    assert router.model_list[0]["litellm_params"]["api_base"] == "http://maas-2/v1"
    assert [r["litellm_params"]["api_base"] for r in proxy_server.llm_model_list
            if r["model_name"] == "operator-flash"] == ["http://maas-2/v1"]


@pytest.mark.asyncio
async def test_admission_applies_an_edited_concurrency_limit(env, tmp_path, monkeypatch):
    from lifeworld.model_service import admission
    from lifeworld.model_service.admission import Admission, Ticket

    op = read_registry(env.root)["models"][0]
    state = tmp_path / "gateway"
    state.mkdir()
    write_json(state / "models.json", [op])
    bind_registry(state, env.root)
    owner = Admission({"operator-flash": 8}, registry_state=state)
    held = Ticket("operator-flash", False)
    await owner.acquire(held)
    changed = json.loads(json.dumps(op))
    changed["litellm_params"]["max_parallel_requests"] = 1
    replace_registry(env.root, changed, receipt(changed), expected_version=1, actor="bob",
                     changed_fields=["max_parallel_requests"])
    monkeypatch.setattr(admission, "_REFRESH_SEC", 0.0)
    waiting = asyncio.create_task(owner.acquire(Ticket("operator-flash", False)))
    await asyncio.sleep(0.05)
    assert owner.limits["operator-flash"] == 1 and not waiting.done()  # held lease kept
    await owner.release(held)
    await asyncio.wait_for(waiting, 1)


def test_provider_stop_sequences_is_editable_and_recorded(tmp_path, monkeypatch):
    """v3.6 I-3: the end-token stop is set through a normal preflighted edit."""
    from lifeworld.model_service import user_models

    existing = {
        "model_name": "eval-model",
        "litellm_params": {"model": "custom_openai/example-model", "api_base": "http://h:1/v1",
                           "api_key": "os.environ/X", "max_parallel_requests": 8},
        "model_info": {"max_input_tokens": 524288, "max_output_tokens": 131072,
                       "supported_endpoints": ["/v1/chat/completions"]},
    }
    form = user_models.form_from_model(existing)
    assert form["provider_stop_sequences"] == []
    edited = user_models._edited_definition(
        existing, {"provider_stop_sequences": ["<|endofassistant|>"]}, rotate=False)
    assert edited["model_info"]["provider_stop_sequences"] == ["<|endofassistant|>"]
    assert edited["litellm_params"]["api_key"] == "os.environ/X"
    assert user_models._changed_fields(existing, edited, False) == ["provider_stop_sequences"]
    cleared = user_models._edited_definition(edited, {"provider_stop_sequences": []}, rotate=False)
    assert "provider_stop_sequences" not in cleared["model_info"]
