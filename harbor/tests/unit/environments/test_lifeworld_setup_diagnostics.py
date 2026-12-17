import asyncio
import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.environments.lifeworld.setup_diagnostics import (
    capture_runtime_terminal,
    capture_setup_failure,
)


@pytest.mark.asyncio
async def test_failed_boot_preserves_carrier_status_before_environment_assignment(
    tmp_path,
):
    status = {"state": "failed", "failure": "native guest startup exceeded 600s"}
    environment = SimpleNamespace(
        trial_paths=SimpleNamespace(trial_dir=tmp_path),
        _native=None,
        _native_carrier=SimpleNamespace(
            launched=True,
            client=SimpleNamespace(status=AsyncMock(return_value=status)),
            diagnostic_logs=AsyncMock(
                return_value={"startup_failure": "boot evidence"}
            ),
        ),
    )
    await capture_setup_failure(environment, TimeoutError(status["failure"]))
    evidence = tmp_path / "native-setup-failure"
    assert json.loads((evidence / "native-status.json").read_text()) == status
    assert not (evidence / "browser.json").exists()
    assert not (evidence / "desktop.png").exists()


@pytest.mark.asyncio
async def test_failed_guest_still_preserves_other_startup_evidence(tmp_path):
    environment = SimpleNamespace(
        trial_paths=SimpleNamespace(trial_dir=tmp_path),
        _native=SimpleNamespace(status=AsyncMock(return_value={"state": "failed"})),
        _cua=SimpleNamespace(
            command=AsyncMock(return_value={"image_data": base64.b64encode(b"png")})
        ),
        exec=AsyncMock(side_effect=RuntimeError("guest unavailable")),
        _native_carrier=SimpleNamespace(
            launched=True,
            diagnostic_logs=AsyncMock(return_value={"host": "original native failure"}),
        ),
    )
    try:
        raise TimeoutError("page readiness deadline")
    except TimeoutError as error:
        await capture_setup_failure(environment, error)
    evidence = tmp_path / "native-setup-failure"
    assert "page readiness deadline" in (evidence / "exception.txt").read_text()
    assert (evidence / "desktop.png").read_bytes() == b"png"
    assert json.loads((evidence / "host-logs.json").read_text()) == {
        "host": "original native failure"
    }
    assert json.loads((evidence / "capture.json").read_text())["browser.json"] == {
        "status": "unavailable",
        "error": "RuntimeError",
    }


async def test_terminal_capture_survives_lost_bridge_without_executing_guest(tmp_path):
    environment = SimpleNamespace(
        trial_paths=SimpleNamespace(trial_dir=tmp_path),
        _native=SimpleNamespace(status=AsyncMock(side_effect=ConnectionError("lost"))),
        exec=AsyncMock(side_effect=AssertionError("ended guest cannot execute")),
        _cua=SimpleNamespace(
            command=AsyncMock(side_effect=AssertionError("ended guest cannot capture"))
        ),
        _native_carrier=SimpleNamespace(
            launched=True,
            diagnostic_logs=AsyncMock(return_value={"kernel": "first failure"}),
        ),
    )
    await capture_runtime_terminal(environment)
    evidence = tmp_path / "native-runtime-terminal"
    assert json.loads((evidence / "host-logs.json").read_text()) == {
        "kernel": "first failure"
    }
    assert (
        json.loads((evidence / "capture.json").read_text())["native-status.json"][
            "status"
        ]
        == "unavailable"
    )
    environment.exec.assert_not_called()
    environment._cua.command.assert_not_called()


@pytest.mark.asyncio
async def test_capture_precedes_cleanup_and_cleanup_cannot_replace_setup_error(
    monkeypatch,
):
    from harbor.environments.lifeworld import setup_diagnostics

    order = []
    original = TimeoutError("native boot deadline")

    async def capture(environment, error):
        assert error is original
        order.append("evidence")

    async def close():
        order.append("close")
        raise RuntimeError("cleanup failed")

    async def stop(**kwargs):
        order.append("stop")

    monkeypatch.setattr(setup_diagnostics, "capture_setup_failure", capture)
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._native_carrier = SimpleNamespace(
        start=AsyncMock(side_effect=original), close=close
    )
    environment._engine = SimpleNamespace(stop=stop)
    with pytest.raises(TimeoutError) as raised:
        await environment._prepare_native_computer()
    assert raised.value is original
    assert order == ["evidence", "close", "stop"]
    assert raised.value.__notes__ == ["Setup cleanup failed: RuntimeError"]


async def test_failed_command_logs_are_read_outside_a_stuck_guest(tmp_path):
    from harbor.environments.lifeworld.setup_diagnostics import capture_native_state

    error = TimeoutError("window query timed out")
    error.native_log_id = "owned-command"
    env = SimpleNamespace(
        trial_paths=SimpleNamespace(trial_dir=tmp_path),
        _native=SimpleNamespace(
            status=AsyncMock(return_value={}),
            read_evidence=AsyncMock(return_value=b"browser_waiting\n"),
        ),
        _native_carrier=None,
    )
    await capture_native_state(env, "failure", error=ExceptionGroup("startup", [error]))
    assert (
        tmp_path / "failure/failed-command-stdout.txt"
    ).read_text() == "browser_waiting\n"
    assert env._native.read_evidence.await_count == 2


@pytest.mark.asyncio
async def test_diagnostic_capture_is_bounded_when_native_call_ignores_cancel(
    tmp_path, monkeypatch
):
    from harbor.environments.lifeworld import setup_diagnostics

    release = asyncio.Event()

    async def stuck_capture(*args, **kwargs):
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    environment = SimpleNamespace(
        trial_paths=SimpleNamespace(trial_dir=tmp_path),
        _native=SimpleNamespace(status=AsyncMock(return_value={})),
        _cua=SimpleNamespace(command=AsyncMock(side_effect=stuck_capture)),
        exec=AsyncMock(return_value=SimpleNamespace(return_code=0)),
        _native_carrier=None,
    )
    monkeypatch.setattr(setup_diagnostics, "_CAPTURE_TIMEOUT_SEC", 0.01)
    began = time.monotonic()
    await setup_diagnostics.capture_setup_failure(environment, TimeoutError("setup"))
    assert time.monotonic() - began < 0.5

    outcome = json.loads((tmp_path / "native-setup-failure/capture.json").read_text())
    assert outcome["desktop.png"] == {
        "status": "unavailable",
        "error": "TimeoutError",
    }
    release.set()
    await asyncio.sleep(0)
