from __future__ import annotations

import json
from uuid import uuid4

import pytest

from harbor.environments.lifeworld.model_gateway import (
    collect_gateway_records,
    principal_service,
    sync_gateway_usage,
)
from harbor.models.trial.outcome import EvidenceFaultError, ModelServiceFaultError
from lifeworld.model_service.configuration import model_digest
from lifeworld.model_service.dump import (
    append_event,
    identity_for_token,
    register_identity,
    write_json,
)


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://localhost:4000")
    write_json(
        tmp_path / "models.json",
        [
            {
                "model_name": "opus",
                "model_info": {"supported_endpoints": ["/v1/messages"]},
            }
        ],
    )
    write_json(
        tmp_path / "provenance.json", {"service": "litellm", "revision": "fixture"}
    )
    model = json.loads((tmp_path / "models.json").read_text())[0]
    write_json(
        tmp_path / "availability.json",
        {"opus": {"digest": model_digest(model), "protocols": ["anthropic"]}},
    )
    register_identity(tmp_path, trial="trial", principal="agent", model="opus")
    return tmp_path


def request(root, state, usage=None):
    identity = {"trial": "trial", "principal": "agent", "model": "opus"}
    request_id = str(uuid4())
    append_event(
        root,
        identity,
        request_id,
        "request",
        raw={"model": "opus"},
        route="/v1/messages",
    )
    append_event(
        root,
        identity,
        request_id,
        "provider_request",
        request={"model": "opus", "messages": [{"role": "user", "content": "hello"}]},
        litellm_call_id="call",
    )
    if state != "pending":
        append_event(root, identity, request_id, state, usage=usage)
    return request_id


def test_private_identity_cannot_switch_model_or_service(state):
    original = {
        "model": "opus",
        "protocol": "anthropic",
        "base_url": "http://localhost:4000/v1",
    }
    result = principal_service(original, trial="trial", role="agent", interface="cli")
    assert result["api_key"] == result["auth_token"]
    assert identity_for_token(state, result["api_key"]) == {
        "trial": "trial",
        "principal": "agent",
        "model": "opus",
    }
    with pytest.raises(ValueError, match="bypasses"):
        principal_service(
            {**original, "base_url": "https://elsewhere.invalid"},
            trial="trial",
            role="agent",
            interface="cli",
        )
    with pytest.raises(ValueError, match="no declared"):
        principal_service(
            {**original, "protocol": "openai"},
            trial="trial",
            role="agent",
            interface="cli",
        )


def test_new_registered_alias_uses_one_snapshot_without_rebinding_existing_identity(
    tmp_path, monkeypatch
):
    from lifeworld.model_service import registry

    state = tmp_path / "gateway"
    state.mkdir()
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(state))
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://localhost:4000")
    old = {
        "model_name": "original",
        "litellm_params": {
            "model": "anthropic/original",
            "api_key": "os.environ/FIXTURE_MODEL_KEY",
        },
        "model_info": {"supported_endpoints": ["/v1/messages"]},
    }

    def receipt(model):
        return {
            "digest": model_digest(model),
            "protocols": ["anthropic"],
            "native_pdf": False,
        }

    write_json(state / "models.json", [old])
    write_json(state / "availability.json", {"original": receipt(old)})
    root = tmp_path / "registry"
    registry.initialize_registry(root, [old], {"original": receipt(old)})
    registry.bind_registry(state, root)
    base = {
        "model": "original",
        "protocol": "anthropic",
        "base_url": "http://localhost:4000/v1",
    }
    frozen = principal_service(base, trial="old", role="agent", interface="cli")
    added = {
        **old,
        "model_name": "note",
        "litellm_params": {**old["litellm_params"], "model": "anthropic/note"},
    }
    registry.append_registry(root, added, receipt(added))
    original_reader = registry.read_registry
    reads = []

    def observed_read(path):
        reads.append(path)
        return original_reader(path)

    monkeypatch.setattr(registry, "read_registry", observed_read)
    current = principal_service(
        {**base, "model": "note"}, trial="new", role="agent", interface="cli"
    )
    assert len(reads) == 1
    assert identity_for_token(state, current["api_key"])["model"] == "note"
    assert identity_for_token(state, frozen["api_key"])["model"] == "original"
    rebound = principal_service(base, trial="old", role="agent", interface="cli")
    assert {
        key: value
        for key, value in rebound.items()
        if key not in {"api_key", "auth_token"}
    } == {
        key: value
        for key, value in frozen.items()
        if key not in {"api_key", "auth_token"}
    }
    assert "model_registry_revision" not in current
    write_json(state / "provenance.json", {"service": "litellm", "revision": "startup"})
    historical = tmp_path / "old-judge-gateway"
    historical.mkdir()
    original_provenance = {"service": "litellm", "revision": "historical"}
    write_json(historical / "provenance.json", original_provenance)
    register_identity(historical, trial="new", principal="judge", model="historical")
    append_event(
        state,
        {"trial": "new", "principal": "agent", "model": "note"},
        str(uuid4()),
        "request",
        raw={"model": "note"},
        route="/v1/messages",
    )
    output = tmp_path / "trial-output/model-gateway"
    with pytest.raises(EvidenceFaultError, match="Unfinished"):
        collect_gateway_records("new", output, judge_gateway_states=(historical,))
    exported = json.loads((output / "provenance.json").read_text())
    assert exported["model_registry"]["revision"] == 2
    assert {row["model_name"] for row in exported["models"]} == {"original", "note"}
    assert (
        exported["judge_continuation_sources"][0]["provenance"] == original_provenance
    )


def test_actor_native_configuration_is_checked_before_issuing_credentials(
    state, monkeypatch
):
    def unexpected_token(*args, **kwargs):
        pytest.fail("invalid native model must not receive a new credential")

    monkeypatch.setattr(
        "lifeworld.model_service.dump.register_identity", unexpected_token
    )
    with pytest.raises(ValueError, match="declared limits and capabilities"):
        principal_service(
            {
                "model": "opus",
                "protocol": "anthropic",
                "base_url": "http://localhost:4000/v1",
            },
            trial="trial",
            role="actor:default",
            interface="cli",
        )


def test_actor_and_agent_bind_the_same_catalog_model_settings(state):
    model = json.loads((state / "models.json").read_text())[0]
    model["model_info"].update(
        max_input_tokens=200000,
        max_output_tokens=16000,
        harness_capabilities={
            "supports_vision": True,
            "send_reasoning_content": True,
            "force_string_serializer": False,
        },
    )
    write_json(state / "models.json", [model])
    write_json(
        state / "availability.json",
        {"opus": {"digest": model_digest(model), "protocols": ["anthropic"]}},
    )
    original = {
        "model": "opus",
        "protocol": "anthropic",
        "base_url": "http://localhost:4000/v1",
    }
    main = principal_service(original, trial="trial", role="agent", interface="cli")
    actor = principal_service(
        original, trial="trial", role="actor:default", interface="cli"
    )
    assert main["native_model_settings"] == actor["native_model_settings"]
    assert json.loads(actor["native_model_settings"])["max_output_tokens"] == 16000
    assert main["api_key"] != actor["api_key"]


def test_cancellation_and_failure_are_evidence_not_missing_zero_usage(state):
    request(
        state,
        "success",
        {
            "input_tokens": 5,
            "cache_read_tokens": 20,
            "cache_creation_tokens": 10,
            "output_tokens": 7,
        },
    )
    request(state, "cancelled")
    request(state, "failure")
    output = state / "trial-artifacts"
    with pytest.raises(ModelServiceFaultError, match="no verified recovery"):
        collect_gateway_records("trial", output)
    value = sync_gateway_usage("trial", output / "model-usage.json")
    assert value["output_tokens"] == 7
    assert value["input_tokens"] == 5
    assert value["unknown_requests"] == 2
    assert value["usage_complete"] is False
    assert value["cost_usd"] is None
    assert json.loads((output / "manifest.json").read_text())["requests"] == 3


def test_pending_or_corrupt_evidence_is_owned_by_evidence(state):
    request(state, "pending")
    with pytest.raises(EvidenceFaultError, match="Unfinished"):
        collect_gateway_records("trial", state / "output")
    path = next((state / "dump").glob("*/*/events/00000000.json"))
    path.write_text("bad json\n")
    with pytest.raises(EvidenceFaultError, match="Cannot collect"):
        collect_gateway_records("trial", state / "output")


def test_all_unknown_usage_is_null_but_no_calls_is_zero(state):
    empty = sync_gateway_usage("trial", state / "empty-usage.json")
    assert empty["output_tokens"] == 0
    request(state, "cancelled")
    unknown = sync_gateway_usage("trial", state / "unknown-usage.json")
    assert unknown["output_tokens"] is None
    assert unknown["input_tokens"] is None
    assert unknown["unknown_requests"] == 1
    assert unknown["usage_complete"] is False


async def test_subprocess_export_preserves_artifacts_and_available_usage(state):
    from harbor.utils.evidence_executor import model_evidence_process

    request(state, "pending")
    output = state / "trial-artifacts" / "model-gateway"
    receipt = await model_evidence_process("trial", output, agent_timed_out=False)
    assert receipt["trial"] == "trial"
    assert receipt["usage"]["unknown_requests"] == 1
    assert receipt["usage_error"] is None
    assert receipt["failures"][0]["code"] == "model_trace_incomplete"
    assert receipt["failures"][0]["owner"] == "evidence"
    assert json.loads((output / "manifest.json").read_text())["requests"] == 1
    assert (output.parent / "model-usage.json").is_file()


@pytest.mark.parametrize(
    "provider,declared,verified,mode",
    [
        ("anthropic/opus", True, True, "native"),
        ("custom_openai/deepseek", True, True, "local"),
        ("anthropic/opus", True, False, "local"),
        ("anthropic/opus", False, True, "local"),
    ],
)
def test_native_pdf_requires_declaration_route_and_current_probe(
    state, provider, declared, verified, mode
):
    model = json.loads((state / "models.json").read_text())[0]
    model["litellm_params"] = {"model": provider}
    model["model_info"]["supports_pdf_input"] = declared
    write_json(state / "models.json", [model])
    write_json(
        state / "availability.json",
        {
            "opus": {
                "digest": model_digest(model),
                "protocols": ["anthropic"],
                "native_pdf": verified,
            }
        },
    )
    service = {
        "model": "opus",
        "protocol": "anthropic",
        "base_url": "http://localhost:4000",
    }
    result = principal_service(service, trial="trial", role="agent", interface="cli")
    assert result["pdf_input"] == mode


def test_export_releases_each_payload_before_reading_the_next(state, monkeypatch):
    import weakref
    from lifeworld.model_service import dump

    class Record(dict):
        pass

    def records(*_, **__):
        for number in range(3):
            record = Record(
                request_id=str(uuid4()),
                trial="trial",
                principal="agent",
                model="opus",
                raw={},
                started_at=number,
                state="failure",
                events=[],
                provider_attempts=[
                    {
                        "litellm_call_id": str(number),
                        "request": {"messages": [{"role": "user", "content": "hello"}]},
                    }
                ],
            )
            reference = weakref.ref(record)
            yield record
            del record
            assert reference() is None, "export retained the previous request payload"

    monkeypatch.setattr(dump, "iter_calls", records)
    with pytest.raises(ModelServiceFaultError, match="no verified recovery"):
        collect_gateway_records("trial", state / "output")
    assert (
        len(json.loads((state / "output/manifest.json").read_text())["request_ids"])
        == 3
    )


def test_stream_failure_survives_late_success_callback(state):
    request_id = request(state, "success")
    identity = {"trial": "trial", "principal": "agent", "model": "opus"}
    append_event(
        state,
        identity,
        request_id,
        "stream_closed",
        delivery="failed",
        terminal=False,
        parse_complete=True,
        error={"type": "UnicodeDecodeError"},
    )
    append_event(state, identity, request_id, "success")
    output = state / "captured-interruption"
    with pytest.raises(ModelServiceFaultError, match=request_id):
        collect_gateway_records("trial", output)
    audit = json.loads((output / "delivery-audit.json").read_text())
    assert audit["unresolved"][0]["principal"] == "agent"
    assert audit["unresolved"][0]["error"]["type"] == "UnicodeDecodeError"
    assert (output.parent / "sidecar/agent.jsonl").is_file()


def test_only_identical_later_success_proves_request_recovery(state):
    failed = request(state, "failure")
    recovered = request(state, "success")
    output = state / "recovery"
    collect_gateway_records("trial", output)
    audit = json.loads((output / "delivery-audit.json").read_text())
    assert not audit["unresolved"]
    assert audit["recovered"][0]["failed"]["request_id"] == failed
    assert audit["recovered"][0]["recovered_by_request_id"] == recovered


@pytest.mark.parametrize(
    "invalid", [None, "unjoined", "wrong_owner", "wrong_trial", "early_join"]
)
def test_operator_model_cancellation_requires_exact_join_receipt(tmp_path, invalid):
    import json
    from harbor.environments.lifeworld.model_gateway import _controller_termination

    receipt = {
        "trial": "owned-trial",
        "principal": "agent",
        "reason": "controller_cancelled",
        "requested_at": 10.0,
        "controller_joined_at": 12.0,
    }
    if invalid == "unjoined":
        receipt["controller_joined_at"] = None
    if invalid == "wrong_owner":
        receipt["principal"] = "actor"
    if invalid == "wrong_trial":
        receipt["trial"] = "other-trial"
    if invalid == "early_join":
        receipt["controller_joined_at"] = 9.0
    (tmp_path / "controller-termination.json").write_text(json.dumps(receipt))
    if invalid:
        with pytest.raises(ValueError):
            _controller_termination("owned-trial", tmp_path)
    else:
        assert _controller_termination("owned-trial", tmp_path) == receipt


def test_scoped_service_carries_selected_model_token_budgets(state):
    model = json.loads((state / "models.json").read_text())[0]
    model["model_info"].update(max_input_tokens=524288, max_output_tokens=131072)
    write_json(state / "models.json", [model])
    write_json(
        state / "availability.json",
        {
            "opus": {"digest": model_digest(model), "protocols": ["anthropic"]},
        },
    )
    result = principal_service(
        {
            "model": "opus",
            "protocol": "anthropic",
            "base_url": "http://localhost:4000",
        },
        trial="trial",
        role="agent",
        interface="cli",
    )
    assert json.loads(result["model_token_limits"]) == {
        "context_window": 524288,
        "max_output_tokens": 131072,
    }


@pytest.mark.asyncio
async def test_reprovisioned_trial_exports_each_participant_owner_receipt(state):
    """A capacity re-provision reuses the Trial name with fresh credentials.

    Each provisioning is its own participant owner, yet both owners export
    under the Trial and yield valid controller termination receipts.
    """
    from types import SimpleNamespace

    from harbor.environments.lifeworld.model_gateway import _participant_terminations
    from lifeworld.model_service.participants import (
        ParticipantSessions,
        authenticate,
        export_participant_evidence,
    )

    service = ParticipantSessions(state / "participants")
    for _ in range(2):
        token = register_identity(
            state, trial="trial", principal="actor:default", model="opus"
        )
        identity, _ = await authenticate(
            SimpleNamespace(headers={"authorization": "Bearer " + token})
        )
        await service.close(identity)
    output = state / "export"
    export_participant_evidence(state, "trial", output)
    receipts = _participant_terminations("trial", output)
    assert len(receipts) == 2
    assert all(
        {k: r[k] for k in ("trial", "principal", "model")}
        == {"trial": "trial", "principal": "actor:default", "model": "opus"}
        for r in receipts
    )
