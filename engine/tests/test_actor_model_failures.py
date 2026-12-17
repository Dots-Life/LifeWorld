"""Transport failures retain model ownership across Actor execution modes."""

import urllib.error
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifeworld.actors.model import (
    ActorModelHTTPError,
    ActorModelResponseError,
    RuntimeActorModelClient,
)
from lifeworld.server import http_api
from tests.test_principal_package_actions import build


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("unreachable"),
        TimeoutError("timeout"),
        ConnectionResetError("reset"),
    ],
)
def test_actor_model_transport_fault_is_typed_after_bounded_retry(monkeypatch, error):
    monkeypatch.setattr("lifeworld.actors.model.time.sleep", lambda _: None)
    open_request = Mock(side_effect=error)
    monkeypatch.setattr("lifeworld.actors.model.urllib.request.urlopen", open_request)
    client = RuntimeActorModelClient(
        protocol="anthropic",
        base_url="https://model.invalid",
        model="test",
        api_key="fixture",
    )
    with pytest.raises(ActorModelHTTPError) as raised:
        client.run_turn({"turn_id": "test"}, None)
    assert raised.value.code == "actor_harness_transport_error"
    assert raised.value.failure()["owner"] == "model_service"
    assert open_request.call_count == 4
    assert open_request.call_args.kwargs["timeout"] == 30


@pytest.mark.parametrize("status", [401, 403, 409, 502, 503, 504])
def test_actor_rpc_distinguishes_permanent_rejection_from_transient_http(
    monkeypatch, status
):
    from io import BytesIO

    monkeypatch.setattr("lifeworld.actors.model.time.sleep", lambda _: None)

    def reject(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://model.invalid", status, "fixture", {}, BytesIO(b"fixture")
        )

    request = Mock(side_effect=reject)
    monkeypatch.setattr("lifeworld.actors.model.urllib.request.urlopen", request)
    client = RuntimeActorModelClient(
        protocol="anthropic",
        base_url="https://model.invalid",
        model="test",
        api_key="fixture",
    )
    with pytest.raises(ActorModelHTTPError) as raised:
        client.run_turn({"turn_id": "test"}, None)
    transient = status in {502, 503, 504}
    assert raised.value.code == (
        "actor_harness_transport_error" if transient else "actor_harness_http_error"
    )
    assert request.call_count == (4 if transient else 1)


@pytest.mark.parametrize("status", ["failed", "cancelled", "running"])
def test_closed_turn_rejection_preserves_owned_cause_and_rejects_invalid_state(
    monkeypatch, status
):
    from io import BytesIO
    import json

    from lifeworld.actors.model import ActorModelError

    # Exercise a multibyte terminal message longer than the generic HTTP
    # diagnostic prefix; truncation must not erase the typed receipt.
    message = "终止原因" * 250
    body = json.dumps(
        {
            "detail": {
                "code": "participant_turn_closed",
                "status": status,
                "error": {"code": "actor_harness_cancelled", "message": message},
            }
        },
        ensure_ascii=False,
    ).encode()
    opener = Mock(
        side_effect=urllib.error.HTTPError(
            "https://model.invalid", 409, "fixture", {}, BytesIO(body)
        )
    )
    monkeypatch.setattr("lifeworld.actors.model.urllib.request.urlopen", opener)
    client = RuntimeActorModelClient(
        protocol="anthropic",
        base_url="https://model.invalid",
        model="test",
        api_key="fixture",
    )
    with pytest.raises(ActorModelError) as raised:
        client.run_turn({"turn_id": "test"}, None)
    if status == "running":
        assert isinstance(raised.value, ActorModelResponseError)
    else:
        assert raised.value.code == "actor_harness_cancelled"
        assert str(raised.value) == message
    opener.assert_called_once()


@pytest.mark.parametrize("profile", ["default", "reviewer"])
@pytest.mark.parametrize("override, expected", [(None, 4800), ("900", 900)])
def test_actor_timeout_profile_reaches_http_transport(
    monkeypatch, profile, override, expected
):
    from lifeworld.actors.model import actor_model_profile_env_prefix

    prefix = actor_model_profile_env_prefix(profile)
    for key, value in {
        "PROTOCOL": "anthropic",
        "BASE_URL": "https://model.invalid",
        "MODEL": "test",
        "API_KEY": "fixture",
    }.items():
        monkeypatch.setenv(f"{prefix}_{key}", value)
    if override is None:
        monkeypatch.delenv(f"{prefix}_TIMEOUT_SEC", raising=False)
    else:
        monkeypatch.setenv(f"{prefix}_TIMEOUT_SEC", override)
    open_request = Mock(side_effect=TimeoutError("fixture"))
    monkeypatch.setattr("lifeworld.actors.model.urllib.request.urlopen", open_request)
    client = RuntimeActorModelClient.from_env(profile)
    assert client.timeout_sec == expected
    with pytest.raises(ActorModelHTTPError):
        client.run_turn({"turn_id": "test"}, None)
    assert open_request.call_args.kwargs["timeout"] == min(30, expected)


@pytest.mark.parametrize("timeout", [0, -1, True, "600"])
def test_invalid_actor_timeout_fails_before_request(timeout):
    with pytest.raises(ValueError, match="timeout_sec must be a positive integer"):
        RuntimeActorModelClient(
            protocol="anthropic",
            base_url="https://model.invalid",
            model="test",
            api_key="fixture",
            timeout_sec=timeout,
        )


def test_actor_timeout_zero_means_no_deadline(monkeypatch):
    monkeypatch.setenv("LIFEWORLD_ACTOR_LLM_PROTOCOL", "anthropic")
    monkeypatch.setenv("LIFEWORLD_ACTOR_LLM_BASE_URL", "https://model.invalid")
    monkeypatch.setenv("LIFEWORLD_ACTOR_LLM_MODEL", "test")
    monkeypatch.setenv("LIFEWORLD_ACTOR_LLM_API_KEY", "fixture")
    monkeypatch.setenv("LIFEWORLD_ACTOR_LLM_TIMEOUT_SEC", "0")
    client = RuntimeActorModelClient.from_env()
    rpc = Mock(
        side_effect=[
            {"status": "running", "calls": []},
            {"status": "completed", "calls": [], "result": {"text": "ok"}},
        ]
    )
    monkeypatch.setattr(client, "_rpc", rpc)

    assert client.run_turn({"turn_id": "turn"}, None) == {"text": "ok"}
    assert client.timeout_sec is None
    assert rpc.call_args_list[0].args == (
        "POST",
        "/turns",
        {"turn_id": "turn", "timeout_sec": None},
        None,
    )


@pytest.mark.parametrize("error_type", [ActorModelHTTPError, ActorModelResponseError])
def test_privileged_ask_failure_is_a_trusted_typed_error(
    tmp_path, monkeypatch, error_type
):
    from lifeworld.core.world_state_store import WorldStateStore
    from tests.test_user_channel_http import state_for, user_channel

    world, _, runtime = build()
    failure = error_type("actor model failed")
    failed = Mock(side_effect=failure)
    monkeypatch.setattr(runtime, "ask", failed)
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    state = state_for(world, store)
    state._save = Mock()
    try:
        with user_channel(monkeypatch, state) as request:
            status, payload = request(
                "/ask_user", {"message": "请确认", "request_id": "request-1"}
            )
            assert status == 200
            assert payload["failure"] == failure.failure()
            state._save.assert_not_called()
            failed.assert_called_once_with(
                "resident",
                "请确认",
                request_id="request-1",
                _event_type="UserMessageDelivered",
            )
    finally:
        store.close()


@pytest.mark.parametrize("error_type", [ActorModelHTTPError, ActorModelResponseError])
def test_background_model_counter_survives_failure_journal_truncation_and_restore(
    error_type,
):
    world, _, runtime = build()
    registration = runtime.registry.registrations()[0]
    key = (registration.policy.manifest.policy_id, registration.actor.actor_id)
    future = Future()
    future.set_exception(error_type("actor model failed"))
    runtime._inflight[key] = future
    runtime._ready = [(key, future)]
    runtime.commit_ready()
    first = runtime.failure_ledger[0]
    assert first["status"] == "MODEL_SERVICE_FAULTED"
    assert first["owner"] == "model_service"
    assert not world.ctx.kernel.faulted
    for _ in range(60):
        runtime._record_failure(
            policy_id=key[0],
            actor_id=key[1],
            trigger=None,
            error_code="policy_failed",
            status="ACTOR_POLICY_FAILED",
            phase="actor_inference",
            owner="actor_policy",
        )
    assert runtime.evidence()["model_service_failure_count"] == 1
    assert runtime.failure_count == 61
    _, _, restored = build()
    restored.restore(runtime.snapshot())
    assert restored.evidence()["model_service_failure_count"] == 1
    assert restored.failure_count == 61


@pytest.mark.parametrize("error_type", [ActorModelHTTPError, ActorModelResponseError])
def test_public_contact_error_does_not_expose_model_or_evaluator_internals(
    monkeypatch, error_type
):
    state = SimpleNamespace(
        world=SimpleNamespace(
            actor_runtime=SimpleNamespace(
                ask=Mock(side_effect=error_type("actor model failed"))
            )
        ),
        persona_id="resident",
        sync=Mock(),
        _save=Mock(),
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    handler = object.__new__(http_api.PublicHandler)
    monkeypatch.setattr(
        "lifeworld.gui.static_client.serve_client_api", lambda *_args, **_kwargs: False
    )
    monkeypatch.setattr(
        "lifeworld.gui.client_sessions.serve_desktop_api",
        lambda *_args, **_kwargs: False,
    )
    handler.path = "/ask_user"
    handler._read_body = lambda: {"message": "请确认", "request_id": "request-1"}
    handler._json = Mock()
    handler.do_POST()
    payload, status = handler._json.call_args.args
    assert status == 503
    assert payload == {"error": "The contact service is temporarily unavailable."}


def test_policy_failure_is_visible_to_health_without_advancing_world(monkeypatch):
    world, _, runtime = build()
    registration = runtime.registry.registrations()[0]
    runtime._record_failure(
        policy_id=registration.policy.manifest.policy_id,
        actor_id=registration.actor.actor_id,
        trigger=None,
        error=ValueError("missing business_actions"),
        error_code="actor_policy_failed",
        status="ACTOR_POLICY_FAILED",
        phase="actor_inference",
        owner="actor_policy",
    )
    state = SimpleNamespace(world=world, sync=Mock(), coordinator=Mock())
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    handler = object.__new__(http_api.PrivilegedHandler)
    handler.path, handler._json = "/runtime-health", Mock()
    before = world.clock.seconds()
    handler.do_GET()
    payload = handler._json.call_args.args[0]
    assert payload["ok"] is False and payload["incident"] is None
    assert payload["actors"] == runtime.failure_health()
    assert payload["actors"]["failure_count"] == 1
    assert payload["actors"]["model_service_failure_count"] == 0
    assert payload["actors"]["failures"][0]["message"] == "missing business_actions"
    assert world.clock.seconds() == before
    state.sync.assert_not_called()
    state.coordinator.lifecycle.assert_not_called()


def test_rpc_deadline_is_negotiated_and_transport_failure_cancels(monkeypatch):
    client = RuntimeActorModelClient(
        protocol="anthropic",
        base_url="http://fixture.invalid",
        model="fixture",
        api_key="secret",
        timeout_sec=900,
    )
    rpc = Mock(
        side_effect=[
            {"status": "running", "calls": []},
            ActorModelHTTPError("lost poll"),
            {"status": "cancelled"},
        ]
    )
    monkeypatch.setattr(client, "_rpc", rpc)
    monkeypatch.setattr("lifeworld.actors.model.time.monotonic", lambda: 10)
    with pytest.raises(ActorModelHTTPError, match="lost poll"):
        client.run_turn({"turn_id": "turn"}, None)
    assert rpc.call_args_list[0].args == (
        "POST",
        "/turns",
        {"turn_id": "turn", "timeout_sec": 900},
        945,
    )
    assert rpc.call_args_list[-1].args == ("DELETE", "/turns/turn", None, 45)


def test_failed_participant_keeps_committed_action_and_retires_later_events():
    from lifeworld.actors.model import ActorModelError
    from lifeworld.actors.protocol import ActorEventView

    world, package, runtime = build()
    original = runtime.model.run_turn

    def fail_after_commit(request, execute):
        original(request, execute)
        raise ActorModelError("turn timed out", code="actor_harness_timeout")

    runtime.model.run_turn = fail_after_commit
    with pytest.raises(ActorModelError, match="turn timed out"):
        runtime.ask("resident", "请确认。", request_id="first")
    registration = runtime.registry.registrations()[0]
    assert len(package.state["records"]["responses"]) == 1
    assert runtime.failure_count == 1
    assert runtime.failure_ledger[0]["world_mutated"]
    assert (
        registration.state["participant_turn"]["failure"]["error_code"]
        == "actor_harness_timeout"
    )
    runtime._enqueue_event(
        registration,
        ActorEventView(
            "CommunicationMessageDelivered",
            {},
            world.clock.seconds(),
            world.clock.iso(),
            "later",
        ),
    )
    runtime.commit_ready()
    with pytest.raises(ActorModelError, match="turn timed out"):
        runtime.ask("resident", "请再确认。", request_id="second")
    assert len(runtime.model.calls) == 1
    assert runtime.failure_count == 1
    assert not runtime.has_pending_inference()
    _, _, restored = build()
    restored.restore(runtime.snapshot())
    with pytest.raises(ActorModelError, match="turn timed out"):
        restored.ask("resident", "恢复后再确认。", request_id="third")
    assert restored.failure_count == 1


@pytest.mark.parametrize("count", [2, 3])
@pytest.mark.parametrize("other", [None, "model", "policy", "cancelled", "unretained"])
def test_controller_retirement_health_r189_contract(monkeypatch, count, other):
    world, _, runtime = build()
    # R189 H064/H083 retained ledger shape, without business or model data.
    failures = [dict(owner="controller", status="CANCELLED", error_code="actor_trial_cancelled") for _ in range(count)]
    total, model = count, 0
    if other:
        total += 1
        if other == "model":
            model = 1
            failures.append(dict(owner="model_service", status="MODEL_SERVICE_FAULTED", error_code="actor_harness_timeout"))
        elif other == "policy":
            failures.append(dict(owner="actor_policy", status="ACTOR_POLICY_FAILED", error_code="actor_policy_failed"))
        elif other == "cancelled":
            failures.append(dict(owner="controller", status="CANCELLED", error_code="actor_harness_cancelled"))
    health = dict(failure_count=total, model_service_failure_count=model, failures=failures)
    monkeypatch.setattr(runtime, "failure_health", lambda: health)
    state = SimpleNamespace(world=world, sync=Mock(), coordinator=Mock())
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    handler = object.__new__(http_api.PrivilegedHandler)
    handler.path, handler._json = "/runtime-health", Mock()
    before = world.clock.seconds()
    handler.do_GET()
    payload = handler._json.call_args.args[0]
    assert payload["ok"] is (other is None)
    assert payload["actors"] == health
    assert world.clock.seconds() == before
    state.coordinator.lifecycle.assert_not_called()
