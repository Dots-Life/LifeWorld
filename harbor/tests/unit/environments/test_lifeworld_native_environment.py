from types import SimpleNamespace
import json
from unittest.mock import AsyncMock

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.environments.lifeworld.native_client import (
    NativeGuestClient,
    NativeGuestError,
)
from harbor.environments.lifeworld.native_transfer import NativePersonaTransfer


@pytest.mark.asyncio
@pytest.mark.parametrize("matching", [True, False])
async def test_bootstrap_publishes_only_the_acknowledged_initial_input(
    tmp_path, matching
):
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._runtime_ingress = None
    handoff = {
        "world_start_ns": 100,
        "world_ready_ns": 150,
        "world_initial_input_ns": 200 if matching else 199,
        "initial_input_receipt": 7,
    }
    environment.trial_paths = SimpleNamespace(trial_dir=tmp_path)
    environment.session_id = "trial"
    environment._native = SimpleNamespace(
        complete_bootstrap=AsyncMock(),
        status=AsyncMock(
            return_value={
                "run_id": "run",
                "epoch_ns": 0,
                "now_ns": 200,
                "handoff": handoff,
            }
        ),
    )
    receipt = SimpleNamespace(world_time_ns=200, receipt=7)
    path = tmp_path / "native-bootstrap.json"
    if matching:
        await environment.complete_native_bootstrap("process", receipt)
        assert json.loads(path.read_text())["handoff"] == handoff
    else:
        with pytest.raises(RuntimeError, match="differs from the input receipt"):
            await environment.complete_native_bootstrap("process", receipt)
        assert not path.exists()
    environment._native.complete_bootstrap.assert_awaited_once_with("process", receipt)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["provision", "prepare"])
async def test_native_timeout_reaches_trial_teardown_without_reacquiring(
    monkeypatch, failure_stage
):
    from harbor.environments.lifeworld.local_carrier import LocalHostCarrier as EcsEnvironment
    from harbor.environments.lifeworld import environment as environment_module
    from harbor.environments.lifeworld import native_carrier
    from harbor.models.trial.outcome import EvaluatorFaultError
    from harbor.trial.trial import Trial

    acquire = AsyncMock()
    monkeypatch.setattr(EcsEnvironment, "start", acquire)
    monkeypatch.setattr(environment_module, "require_pdf_extractors", lambda: None)
    carrier = SimpleNamespace(provision=AsyncMock())
    monkeypatch.setattr(native_carrier, "NativeCarrier", lambda _: carrier)
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._kwargs = {}
    environment._runtime_ingress = None
    environment._host_carrier = SimpleNamespace(start=acquire)
    environment._engine = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    environment._prepare_native_computer = AsyncMock()
    error = TimeoutError("native setup operation exceeded its host deadline")
    operation = (
        carrier.provision
        if failure_stage == "provision"
        else environment._prepare_native_computer
    )
    operation.side_effect = error
    trial = SimpleNamespace(
        _environment=environment,
        _environment_build_timeout_sec=None,
        config=SimpleNamespace(environment=SimpleNamespace(force_build=False)),
    )

    with pytest.raises(EvaluatorFaultError) as raised:
        await Trial._start_environment_with_retry(trial)

    assert raised.value.__cause__ is error
    assert raised.value.failure.code == "native_computer_setup_failed"
    # A transport/setup fault may be retried, but only by a new Trial after
    # canonical teardown: this lifetime must never reacquire a carrier.
    assert raised.value.failure.retryable is True
    environment._engine.stop.assert_awaited_once_with(delete=True)
    acquire.assert_awaited_once()
    operation.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_commands_can_reach_the_carrier_or_use_root():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._native = None
    with pytest.raises(RuntimeError, match="native guest"):
        await environment.exec("true")
    environment._native = SimpleNamespace()
    with pytest.raises(ValueError, match="guest user"):
        await environment.exec("true", user="root")


def test_model_address_is_resolved_only_to_the_guest_model_port(monkeypatch):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://10.0.0.1:19968")
    environment = object.__new__(LifeWorldCuaEnvironment)
    value = {
        "ANTHROPIC_BASE_URL": "http://10.0.0.1:19968",
        "OPENAI_API_BASE": "http://10.0.0.1:19968/v1",
        "ORDINARY_SETTING": "visible",
    }
    assert environment._native_environment(value) == {
        "ANTHROPIC_BASE_URL": "http://assistant.home.arpa:8000",
        "OPENAI_API_BASE": "http://assistant.home.arpa:8000/v1",
        "ORDINARY_SETTING": "visible",
    }
    assert value["ANTHROPIC_BASE_URL"] == "http://10.0.0.1:19968"


@pytest.mark.parametrize("suffix", ["", "/", "/v1", "/v1/"])
def test_native_config_endpoint_preserves_api_path(monkeypatch, suffix):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://10.0.0.1:19968/")
    environment = object.__new__(LifeWorldCuaEnvironment)
    assert environment.guest_model_base_url("http://10.0.0.1:19968" + suffix) == (
        "http://assistant.home.arpa:8000" + suffix
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://other.test:19968/v1",
        "http://10.0.0.1:19968/private",
        "http://10.0.0.1:19968.evil.test/v1",
        "http://10.0.0.1:19968/v1?key=private",
    ],
)
def test_native_config_rejects_an_unbound_model_endpoint(monkeypatch, url):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://10.0.0.1:19968")
    environment = object.__new__(LifeWorldCuaEnvironment)
    with pytest.raises(ValueError, match="bound native model service"):
        environment.guest_model_base_url(url)


@pytest.mark.asyncio
async def test_terminal_files_use_snapshot_without_guest_exec():
    native = SimpleNamespace(
        terminal=True,
        snapshot_file=AsyncMock(return_value={"file": {"status": "missing"}}),
    )
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._native = native
    environment.exec = AsyncMock(side_effect=AssertionError("guest must stay frozen"))
    assert await NativePersonaTransfer(environment).snapshot_file(
        "/home/user/output.pdf", 1024
    ) == {"status": "missing"}
    environment.exec.assert_not_called()


@pytest.mark.parametrize("field", ["file", "archive"])
def test_snapshot_receipt_must_prove_ordered_actual_freeze(field):
    cut = {
        "observed_exit_ns": 100,
        "users_frozen_ns": 101,
        "filesystem_frozen_ns": 102,
        "receipt_world_time_ns": 103,
        "finalization_world_time_ns": 103,
        "receipt": 7,
    }
    NativeGuestClient._validate_snapshot({field: {}, "cut": cut}, field)
    cut["users_frozen_ns"] = 99  # Explicit force-close freezes before primary exit.
    NativeGuestClient._validate_snapshot({field: {}, "cut": cut}, field)
    cut["users_frozen_ns"] = 104
    with pytest.raises(NativeGuestError, match="causally ordered"):
        NativeGuestClient._validate_snapshot({field: {}, "cut": cut}, field)


@pytest.mark.asyncio
async def test_carrier_cleanup_is_shared_by_failure_and_trial_teardown():
    import asyncio
    from harbor.environments.lifeworld.native_carrier import NativeCarrier

    carrier = NativeCarrier(SimpleNamespace(session_id="cleanup"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def close():
        entered.set()
        await release.wait()

    carrier.client = SimpleNamespace(
        close=AsyncMock(side_effect=close), aclose=AsyncMock()
    )
    first = asyncio.create_task(carrier.close())
    await entered.wait()
    first.cancel()
    second = asyncio.create_task(carrier.close())
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    await carrier.close()
    carrier.client.close.assert_awaited_once()
    carrier.client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_failure_is_captured_before_host_teardown(tmp_path):
    from unittest.mock import Mock
    from harbor.environments.lifeworld.native_carrier import NativeCarrier

    events = []
    carrier = NativeCarrier(
        SimpleNamespace(
            session_id="cleanup-error",
            trial_paths=SimpleNamespace(trial_dir=tmp_path),
            logger=Mock(),
        )
    )
    carrier.client = SimpleNamespace(
        close=AsyncMock(side_effect=NativeGuestError("guest close failed")),
        aclose=AsyncMock(),
    )
    carrier.launched = True

    async def logs():
        events.append("capture")
        return {"host": "ExceptionGroup: cleanup cause retained"}

    async def terminate(*args):
        assert (tmp_path / "native-close-diagnostics.json").is_file()
        events.append("terminate")

    carrier.diagnostic_logs = logs
    carrier.command = terminate
    with pytest.raises(NativeGuestError, match="guest close failed"):
        await carrier.close()
    assert events == ["capture", "terminate"]
    assert (tmp_path / "native-close-diagnostics.json").stat().st_mode & 0o077 == 0
    carrier.client.aclose.assert_awaited_once()


def test_guest_machine_identity_is_personal():
    """v3.6 F-11: hostnames come from the owner or a common laptop model."""
    from harbor.environments.lifeworld.guest_identity import personal_hostname

    assert personal_hostname("Alice Tan") == "alice-laptop"
    for owner in ("陈慕川", None, ""):
        name = personal_hostname(owner, seed="trial-1")
        assert name == personal_hostname(owner, seed="trial-1")
        assert "lifeworld" not in name and "workstation" not in name
        assert name.replace("-", "").isalnum()


def test_guest_is_configured_with_the_persona_hostname():
    """v3.6 F-11: r198 guests keep X11 working after the rename (FamilyWild)."""
    from types import SimpleNamespace

    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from harbor.environments.lifeworld.guest_identity import personal_hostname

    env = SimpleNamespace(_persona_display_name="Alice Tan", _client_profile_id="p1")
    assert LifeWorldCuaEnvironment._guest_hostname(env) == "alice-laptop"
    env = SimpleNamespace(_persona_display_name="陈慕川", _client_profile_id="p1")
    name = LifeWorldCuaEnvironment._guest_hostname(env)
    assert name == personal_hostname("陈慕川", seed="p1") and name != "ubuntu"
