import base64
import json
import logging
import re
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from harbor.environments.cua import shell as vm_shell
from harbor.environments.lifeworld.environment import (
    DesktopApp,
    LifeWorldCuaEnvironment,
    _browser_argv,
    _desktop_apps,
    _engine_task_package_relative,
)
from harbor.models.environment_type import EnvironmentType
from harbor.models.trial.outcome import WorldEngineFaultError


def test_desktop_apps_default_to_complete_catalog():
    apps = _desktop_apps(None)

    assert len(apps) == 16
    assert {app.app_id for app in apps} >= {"visa", "insurance", "reno"}
    assert all(not app.domain.endswith(".localhost") for app in apps)
    assert all(app.icon == f"application-{app.app_id}" for app in apps)


def test_desktop_apps_accept_task_specific_selection():
    apps = _desktop_apps('[{"id":"visa","name":"签通"},"insurance"]')

    assert [(app.app_id, app.name) for app in apps] == [
        ("visa", "签通"),
        ("insurance", "安盾"),
    ]


def test_desktop_apps_accept_explicit_custom_package_metadata():
    apps = _desktop_apps(
        '[{"id":"community-notices","name":"邻里通","domain":"linlitong.cn"}]'
    )

    assert apps == (
        DesktopApp(
            "community-notices",
            "邻里通",
            "linlitong.cn",
            "application-community-notices",
        ),
    )


def test_engine_task_package_must_be_a_private_task_subdirectory():
    assert _engine_task_package_relative("/task/lifeworld-engine") == "lifeworld-engine"
    with pytest.raises(ValueError):
        _engine_task_package_relative("/home/user/lifeworld-engine")
    with pytest.raises(ValueError):
        _engine_task_package_relative("/task")


@pytest.mark.parametrize("value", ['["unknown"]', "{}", '["visa","visa"]'])
def test_desktop_apps_reject_invalid_configuration(value):
    with pytest.raises(ValueError):
        _desktop_apps(value)


def test_lifeworld_values_are_scrubbed_from_agent_environment():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._persistent_env = {
        "LIFEWORLD_DESKTOP_APPS": '["visa"]',
        "LIFEWORLD_SEED": "42",
        "LIFEWORLD_DATASET_ROOT": "/controller/formal-data",
        "LIFEWORLD_DATASET_BINDINGS": '{"dataset://sample@r1":"/controller/sample"}',
        "SAFE_APPLICATION_SETTING": "visible",
    }

    environment._scrub_agent_environment()

    assert environment._persistent_env == {"SAFE_APPLICATION_SETTING": "visible"}
    assert environment.envs == {"SAFE_APPLICATION_SETTING": "visible"}


@pytest.mark.asyncio
async def test_native_computer_is_ready_before_harbor_installs_the_harness(monkeypatch):
    events = []

    def record(name):
        async def run(*args, **kwargs):
            events.append(name)

        return run

    monkeypatch.setattr(
        "harbor.environments.lifeworld.local_carrier.LocalHostCarrier.start", record("carrier")
    )
    monkeypatch.setattr(
        "harbor.environments.lifeworld.environment.require_pdf_extractors", lambda: None
    )
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._runtime_ingress = None
    environment._host_carrier = SimpleNamespace(start=record("carrier"))
    environment._engine = SimpleNamespace(
        start=record("engine"), stop=record("engine-stop")
    )
    environment._native_carrier = SimpleNamespace(
        provision=record("bundle"),
        start=AsyncMock(
            return_value=(SimpleNamespace(terminal=False), SimpleNamespace())
        ),
        close=record("native-stop"),
    )
    carrier = environment._native_carrier
    monkeypatch.setattr(
        "harbor.environments.lifeworld.native_carrier.NativeCarrier", lambda _: carrier
    )
    environment._configure_native_products = record("products")
    environment._assert_gateway_reachable = record("gateway")
    environment._install_app_launchers = record("launchers")
    environment._lock_down_guest = record("lockdown")
    environment._materialize_agent_filesystem = record("filesystem")
    environment._prepare_file_artifacts = record("artifact-initial")
    environment._assert_unprivileged_guest = record("unprivileged")
    environment._assert_cua_display = record("display")
    environment._assert_cua_bridge = record("bridge")
    environment._assert_desktop_clients_ready = record("clients")
    environment._show_desktop = record("desktop")
    environment._prewarm_browser = record("browser")

    await environment.start(force_build=False)
    assert environment._native is not None
    assert environment._persona_transfer is not None
    # This is Harbor's actual ordering: setup must use the already booted OS.
    events.append("harness-setup")
    await environment.before_agent()

    assert events == [
        "carrier",
        "bundle",
        "engine",
        "products",
        "gateway",
        "launchers",
        "filesystem",
        "artifact-initial",
        "unprivileged",
        "display",
        "bridge",
        "clients",
        "browser",
        "harness-setup",
    ]
    assert not hasattr(environment, "_prepare_guest_workspace")
    assert not hasattr(environment, "_install_desktop_app_gateway")


@pytest.mark.asyncio
async def test_gateway_probe_avoids_app_requests_that_can_deadlock_startup():
    success = SimpleNamespace(return_code=0, stdout="", stderr="")
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(
        public_base_url="http://gateway.example:30123",
        pod_ip=None,
        config=SimpleNamespace(public_port=8080, privileged_port=8079),
    )
    environment._desktop_apps = (
        DesktopApp("visa", "签通", "qiantong.cn", "folder-documents"),
    )
    environment._app_interfaces = {
        app.app_id: environment._interfaces for app in environment._desktop_apps
    }
    environment._gui_apps = (
        environment._desktop_apps if "gui" in environment._interfaces else ()
    )
    environment._cli_apps = (
        environment._desktop_apps if "cli" in environment._interfaces else ()
    )
    environment.exec = AsyncMock(return_value=success)

    await environment._assert_gateway_reachable()

    command = environment.exec.await_args.args[0]
    assert "http://192.168.254.1/gui" not in command
    assert "Host: qiantong.cn" not in command
    assert "session/bootstrap" in command
    assert "X-App-Session" not in command
    assert "token=" not in command
    assert " & p0=$!" in command
    assert environment.exec.await_args.kwargs["timeout_sec"] == 45


@pytest.mark.asyncio
async def test_gateway_probe_retries_one_transient_native_timeout(monkeypatch):
    import harbor.environments.lifeworld.environment as module

    environment = object.__new__(LifeWorldCuaEnvironment)
    environment.logger = logging.getLogger("test.gateway-retry")
    environment._assert_gateway_reachable = AsyncMock(side_effect=[TimeoutError, None])
    sleep = AsyncMock()
    monkeypatch.setattr(module.asyncio, "sleep", sleep)

    await environment._assert_gateway_with_retry()

    assert environment._assert_gateway_reachable.await_count == 2
    sleep.assert_awaited_once_with(1)


@pytest.mark.asyncio
async def test_desktop_launchers_register_multiple_public_apps_without_starting_browser():
    success = SimpleNamespace(return_code=0, stdout="", stderr="")
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._browser_command = (
        "google-chrome",
        "--start-maximized",
        "--no-first-run",
        "{url}",
    )
    environment._desktop_apps = (
        DesktopApp("reno", "造家", "zaojia.cn", "application-reno"),
        DesktopApp("insurance", "安盾", "andun.cn", "application-insurance"),
    )
    environment._app_interfaces = {
        app.app_id: environment._interfaces for app in environment._desktop_apps
    }
    environment._gui_apps = (
        environment._desktop_apps if "gui" in environment._interfaces else ()
    )
    environment._cli_apps = (
        environment._desktop_apps if "cli" in environment._interfaces else ()
    )
    environment._engine = SimpleNamespace(
        public_base_url="http://gateway.example:30123"
    )
    environment._cua = SimpleNamespace(run_command=AsyncMock(return_value=success))
    environment.shell_dialect = vm_shell.for_os("linux", cua_user="user")

    environment._cua_user = "user"
    await environment._install_app_launchers()

    install = environment.cua.run_command.await_args.args[0]
    entries = [
        value
        for value in _decode_base64_payloads(install)
        if "[Desktop Entry]" in value
    ]
    assert "zaojia.desktop" in install
    assert "andun.desktop" in install
    assert "lifeworld-reno.desktop" not in install
    assert "private-session-token" not in install
    assert ".local/share/icons/hicolor/scalable/apps" in install
    assert "gtk-update-icon-cache" not in install
    assert "http://192.168.254.1/gui/assets/icons/reno.svg" in install
    assert "http://192.168.254.1/gui/assets/icons/insurance.svg" in install
    assert "curl --silent --show-error --fail" in install
    assert "Host: zaojia.cn" in install
    assert "Host: andun.cn" in install
    assert not any("<svg" in value for value in _decode_base64_payloads(install))
    assert any(
        "Name=造家" in entry
        and "Icon=application-reno" in entry
        and "https://zaojia.cn/" in entry
        for entry in entries
    )
    assert any(
        "Name=安盾" in entry
        and "Icon=application-insurance" in entry
        and "https://andun.cn/" in entry
        for entry in entries
    )


def prewarm_environment(tmp_path):
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._kwargs = {}
    environment._gui_apps = (
        DesktopApp("weather", "晴知", "qingzhi.cn", "application-weather"),
    )
    environment._browser_command = ("google-chrome", "--no-first-run", "{url}")
    environment._cua_user = "user"
    environment.trial_paths = SimpleNamespace(trial_dir=tmp_path)
    environment._seed_browser_sessions = AsyncMock()
    return environment


@pytest.mark.asyncio
async def test_browser_warms_blank_page_then_requires_closed_desktop(tmp_path):
    environment = prewarm_environment(tmp_path)
    receipt = '{"stage": "desktop_handoff_ready"}\n'
    environment.exec = AsyncMock(
        return_value=SimpleNamespace(return_code=0, stdout=receipt, stderr="")
    )
    await environment._prewarm_browser()
    environment.exec.assert_awaited_once()
    command = shlex.split(environment.exec.call_args.args[0])
    assert command[:3] == ["python3", "-I", "-c"]
    arguments = json.loads(command[-1])
    assert "{url}" in arguments["argv"]
    assert "--new-window" in arguments["argv"]
    assert "常用网站" not in command[-2]
    assert environment.exec.call_args.kwargs["timeout_sec"] == 600
    assert environment.exec.call_args.kwargs["unrestricted_work"] is True
    assert (tmp_path / "browser-prewarm.jsonl").read_text() == receipt
    # I-19: sign-in cookies are written after the setup browser closed.
    environment._seed_browser_sessions.assert_awaited_once()


@pytest.mark.asyncio
async def test_browser_prewarm_transport_timeout_fails_closed(tmp_path):
    environment = prewarm_environment(tmp_path)
    environment.exec = AsyncMock(side_effect=TimeoutError("host deadline"))
    with pytest.raises(RuntimeError, match="host budget"):
        await environment._prewarm_browser()
    environment.exec.assert_awaited_once()


@pytest.mark.asyncio
async def test_browser_prewarm_keeps_native_transport_classification(tmp_path):
    """R133: a native 502 surfaced as 'host budget' and hid the real fault."""
    from harbor.environments.lifeworld.native_client import NativeGuestError

    environment = prewarm_environment(tmp_path)
    fault = NativeGuestError(
        "native bridge /process/p/release-output returned HTTP 502"
    )
    environment.exec = AsyncMock(side_effect=fault)
    with pytest.raises(NativeGuestError) as raised:
        await environment._prewarm_browser()
    assert raised.value is fault
    assert "host budget" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        SimpleNamespace(return_code=1, stdout="", stderr="window still exists"),
        SimpleNamespace(
            return_code=0, stdout='{"stage":"browser_rendered"}', stderr=""
        ),
    ],
)
async def test_browser_render_without_desktop_handoff_fails_closed(tmp_path, result):
    environment = prewarm_environment(tmp_path)
    environment.exec = AsyncMock(return_value=result)
    with pytest.raises(RuntimeError, match="prewarm"):
        await environment._prewarm_browser()
    assert not (tmp_path / "browser-prewarm.jsonl").exists()


@pytest.mark.asyncio
async def test_presentation_is_required_before_harness_handoff():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._native = object()
    environment._native_carrier = SimpleNamespace(close=AsyncMock())
    environment._engine = SimpleNamespace(stop=AsyncMock())
    environment._surface_presented = False
    with pytest.raises(RuntimeError, match="surface was not prepared"):
        await environment.before_agent()
    environment._native_carrier.close.assert_not_awaited()
    environment._engine.stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_cua_display_accepts_physical_screen_dimensions():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._kwargs = {}
    environment.exec = AsyncMock(
        return_value=SimpleNamespace(return_code=0, stdout="", stderr="")
    )
    environment._cua = SimpleNamespace(
        command=AsyncMock(
            return_value={
                "success": True,
                "size": {"width": 1920, "height": 1080},
            }
        )
    )

    await environment._assert_cua_display()


@pytest.mark.asyncio
async def test_cua_display_rejects_invalid_dimensions():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._kwargs = {}
    environment.exec = AsyncMock(
        return_value=SimpleNamespace(return_code=0, stdout="", stderr="")
    )
    environment._cua = SimpleNamespace(
        command=AsyncMock(
            return_value={
                "success": True,
                "size": {"width": 0, "height": 1080},
            }
        )
    )

    with pytest.raises(RuntimeError, match="invalid size"):
        await environment._assert_cua_display()


def _decode_base64_payloads(command: str) -> list[str]:
    payloads = re.findall(r"printf %s ([A-Za-z0-9+/=]+) \\?\| base64 -d", command)
    return [base64.b64decode(payload).decode() for payload in payloads]


def test_desktop_apps_rejects_empty_installation():
    with pytest.raises(ValueError, match="at least one app"):
        _desktop_apps("[]")


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_agent_execution_hooks_start_and_stop_desktop_recording(
    tmp_path, monkeypatch, broken
):
    from unittest.mock import MagicMock

    from harbor.environments.lifeworld.desktop_recording import (
        DesktopRecordingConfig,
    )

    recorder = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    if broken:
        recorder.start.side_effect = OSError("recording disk unavailable")
        recorder.stop.side_effect = RuntimeError("encoder unavailable")
    factory = MagicMock(return_value=recorder)
    monkeypatch.setattr(
        "harbor.environments.lifeworld.environment.DesktopRecordingController",
        factory,
    )
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._desktop_recording_config = DesktopRecordingConfig(enabled=True)
    environment._desktop_recorder = None
    environment._participant_services = []
    environment._cua = SimpleNamespace()
    environment.trial_paths = SimpleNamespace(
        media_dir=tmp_path / "media", trial_dir=tmp_path, agent_dir=tmp_path / "agent"
    )
    environment._native_carrier = None
    environment.session_id = "visa__abc123"
    environment.logger = MagicMock()

    await environment.before_agent_execution()
    await environment.after_agent_execution()

    assert factory.call_args.kwargs["output_dir"] == tmp_path / "media" / "desktop"
    assert factory.call_args.kwargs["session_id"] == "visa__abc123"
    recorder.start.assert_awaited_once()
    recorder.stop.assert_awaited_once()
    assert environment._desktop_recorder is None
    audit = json.loads((tmp_path / "agent" / "native-wakeup-audit.jsonl").read_text())
    assert audit["state"] == "NATIVE_SCHEDULE_AUDIT_UNAVAILABLE"
    assert audit["coverage"] == "not_observed"


def test_agent_trajectory_projection_replaces_binary_and_unbounded_values():
    from harbor.agents.lifeworld.events import project

    projected = project(
        {
            "screenshot": {
                "type": "base64",
                "media_type": "image/png",
                "data": "YWJj",
            },
            "stdout": "x" * 9000,
            "api_token": "do-not-store",
        }
    )

    assert projected["screenshot"] == {
        "type": "binary_observation",
        "media_type": "image/png",
        "encoded_characters": 4,
        "sha256": "35d95694d3f160215db293c7899daa5907837838fb4b8119ed713e32446c1266",
    }
    assert projected["stdout"]["type"] == "large_text_observation"
    assert projected["stdout"]["characters"] == 9000
    assert len(projected["stdout"]["prefix"]) == 2048
    assert len(projected["stdout"]["suffix"]) == 512
    assert projected["api_token"] == "[REDACTED]"


def test_projected_trajectory_batches_stay_within_post_limit():
    from harbor.environments.lifeworld.environment import (
        _MAX_TRAJECTORY_POST_BYTES,
        _trajectory_event_batches,
    )

    events = [
        {"external_event_id": f"event-{index}", "payload": "x" * 90000}
        for index in range(6)
    ]
    batches = _trajectory_event_batches(events)

    assert [event for batch in batches for event in batch] == events
    assert len(batches) > 1
    assert all(
        len(
            json.dumps(
                {"events": batch}, ensure_ascii=False, separators=(",", ":")
            ).encode()
        )
        <= _MAX_TRAJECTORY_POST_BYTES
        for batch in batches
    )


def test_lifeworld_artifact_json_is_published_atomically(tmp_path, monkeypatch):
    from harbor.environments.lifeworld.environment import _atomic_write_json

    import os

    syncs = []
    fsync = os.fsync

    def track_fsync(descriptor):
        syncs.append(descriptor)
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", track_fsync)
    target = tmp_path / "verifier" / "evidence.json"
    _atomic_write_json(target, {"状态": "完整", "count": 2})
    assert len(syncs) == 2, (
        "authoritative evidence still flushes its file and directory"
    )

    assert json.loads(target.read_text()) == {"状态": "完整", "count": 2}
    assert target.read_text() == '{"状态":"完整","count":2}\n'
    assert list(target.parent.glob(".*.tmp")) == []


def test_lifeworld_declares_host_verification_and_canonical_trajectory():
    environment = object.__new__(LifeWorldCuaEnvironment)

    assert environment.verifier_requires_uploaded_agent_logs is False
    from harbor.environments.lifeworld.runtime_capabilities import (
        CAPABILITY_CATALOG_SCHEMA_ID,
        load_capability_catalog,
    )

    assert environment.runtime_capability_catalog() == CAPABILITY_CATALOG_SCHEMA_ID
    provided = environment.runtime_capabilities()
    catalog = frozenset(load_capability_catalog().capabilities)
    assert provided <= catalog
    # This environment installs Apps as real graphical products, so it provides
    # app.gui and deliberately not app.mcp. The two are mutually exclusive: a
    # trial that offered both would give the agent a structured shortcut past
    # the GUI it is meant to be operating.
    assert "app.gui" in provided
    assert "app.mcp" not in provided
    assert catalog - provided == {
        "app.mcp",
        "app.client.native",
        "app.client.web_desktop",
    }
    assert environment.type() is EnvironmentType.LIFEWORLD_LOCAL


def _trajectory_environment(tmp_path, receipts):
    import asyncio

    from harbor.agents.lifeworld.events import EVENTS_FILENAME

    rows = [
        {
            "external_event_id": f"event-{index}",
            "observed_at": f"2026-09-01T08:30:0{index}+08:00",
            "kind": "assistant_message",
            "data": {"text": f"第{index}步"},
        }
        for index in range(3)
    ]
    (tmp_path / EVENTS_FILENAME).write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    )
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._trajectory_offsets = {}
    environment._trajectory_deferred = {}
    environment._trajectory_sync_lock = asyncio.Lock()
    environment._trajectory_request_timeout_sec = 120
    environment._engine = SimpleNamespace(
        started=True, request_privileged=AsyncMock(side_effect=receipts)
    )
    return environment


def _posted_ids(environment):
    return [
        [event["external_event_id"] for event in call.args[2]["events"]]
        for call in environment._engine.request_privileged.await_args_list
    ]


@pytest.mark.asyncio
async def test_deferred_observations_are_resent_after_the_world_commits(tmp_path):
    environment = _trajectory_environment(
        tmp_path,
        [
            {"accepted": 1, "high_water_sequence": 1, "deferred": 2},
            {"accepted": 2, "high_water_sequence": 3, "deferred": 0},
            {"accepted": 0, "high_water_sequence": 3, "deferred": 0},
        ],
    )

    assert await environment.sync_agent_trajectory(tmp_path) == 1
    assert environment._trajectory_deferred
    assert await environment.sync_agent_trajectory(tmp_path) == 2
    assert not environment._trajectory_deferred
    assert await environment.sync_agent_trajectory(tmp_path) == 0
    assert _posted_ids(environment) == [
        ["event-0", "event-1", "event-2"],
        ["event-1", "event-2"],
    ]


@pytest.mark.asyncio
async def test_final_drain_waits_for_the_world_cut_then_fails_closed(
    tmp_path, monkeypatch
):
    import harbor.environments.lifeworld.environment as module

    monkeypatch.setattr(module, "_TRAJECTORY_DRAIN_POLL_SEC", 0)
    committed = _trajectory_environment(
        tmp_path,
        [
            {"accepted": 2, "high_water_sequence": 2, "deferred": 1},
            {"accepted": 1, "high_water_sequence": 3, "deferred": 0},
        ],
    )
    assert await committed.drain_agent_trajectory(tmp_path) == 3

    monkeypatch.setattr(module, "_TRAJECTORY_DRAIN_TIMEOUT_SEC", 0)
    stalled = _trajectory_environment(
        tmp_path, [{"accepted": 0, "high_water_sequence": 0, "deferred": 3}]
    )
    with pytest.raises(WorldEngineFaultError) as caught:
        await stalled.drain_agent_trajectory(tmp_path)
    assert caught.value.failure.code == "agent_trajectory_not_committed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "receipt",
    [
        {"accepted": 3},
        {"accepted": 0, "deferred": 4},
        {"accepted": 0, "deferred": True},
    ],
)
async def test_trajectory_receipt_is_strict(tmp_path, receipt):
    environment = _trajectory_environment(tmp_path, [receipt])
    with pytest.raises(WorldEngineFaultError) as caught:
        await environment.sync_agent_trajectory(tmp_path)
    assert caught.value.failure.code == "agent_trajectory_receipt_invalid"
    assert environment._trajectory_offsets == {}


@pytest.mark.asyncio
async def test_ingress_timeout_does_not_advance_or_automatically_replay(tmp_path):
    environment = _trajectory_environment(tmp_path, [WorldEngineFaultError("deadline")])
    with pytest.raises(WorldEngineFaultError, match="deadline"):
        await environment.sync_agent_trajectory(tmp_path)
    assert not environment._trajectory_offsets
    environment._engine.request_privileged.assert_awaited_once()
    assert (
        environment._engine.request_privileged.await_args.kwargs["timeout_sec"] == 120
    )


@pytest.mark.asyncio
async def test_drain_passes_remaining_deadline_to_request(tmp_path, monkeypatch):
    import harbor.environments.lifeworld.environment as module

    environment = _trajectory_environment(
        tmp_path, [{"accepted": 3, "high_water_sequence": 3, "deferred": 0}]
    )
    monkeypatch.setattr(module, "_TRAJECTORY_DRAIN_TIMEOUT_SEC", 1)
    assert await environment.drain_agent_trajectory(tmp_path) == 3
    timeout = environment._engine.request_privileged.await_args.kwargs["timeout_sec"]
    assert 0 < timeout <= 1


@pytest.mark.parametrize("value", [None, True, 0, -1, 601, float("inf"), "120"])
def test_ingress_timeout_configuration_is_bounded(value):
    with pytest.raises(ValueError, match="agent_trajectory_timeout_sec"):
        LifeWorldCuaEnvironment(agent_trajectory_timeout_sec=value)


@pytest.mark.asyncio
async def test_real_curl_waits_for_checkpoint_slower_than_old_deadline(tmp_path):
    """Actual HTTP body/exit parsing must survive a commit taking over 15s."""
    import asyncio
    import os
    import signal
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread
    from harbor.environments.lifeworld.engine_runtime import (
        LifeWorldEngineRuntime,
        _PRIVILEGED_EXEC_RC_MARKER,
    )

    entered, release = Event(), Event()
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append(body)
            entered.set()
            assert release.wait(25)
            response = json.dumps(
                {"accepted": 3, "high_water_sequence": 3, "deferred": 0}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    serving = Thread(target=server.serve_forever, daemon=True)
    serving.start()
    engine = object.__new__(LifeWorldEngineRuntime)
    engine.config = SimpleNamespace(privileged_port=server.server_port)

    async def local_exec(command, *, body_bytes, timeout_sec, streaming):
        assert not streaming
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            # The controller releases the gate after the start sentinel.
            out, err = await asyncio.wait_for(
                process.communicate(b"GO\n" + (body_bytes or b"")), timeout_sec + 5
            )
        finally:
            if process.returncode is None:
                os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
        body, marker, code = out.decode().rpartition("\n" + _PRIVILEGED_EXEC_RC_MARKER)
        assert marker
        error = err.decode().replace("__LIFEWORLD_PRIVILEGED_EXEC_STARTED\n", "", 1)
        return body, error, int(code.strip())

    engine._exec_engine_command = local_exec
    environment = _trajectory_environment(tmp_path, [])
    environment._engine = SimpleNamespace(
        started=True, request_privileged=engine.request_privileged
    )
    operation = asyncio.create_task(environment.sync_agent_trajectory(tmp_path))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await asyncio.sleep(16)
        assert not operation.done(), "The old 15-second curl deadline aborts here"
        assert not environment._trajectory_offsets
        release.set()
        assert await asyncio.wait_for(operation, 5) == 3
        assert len(posts) == 1
        assert await environment.sync_agent_trajectory(tmp_path) == 0
    finally:
        release.set()
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        server.shutdown()
        server.server_close()
        serving.join(timeout=3)


@pytest.mark.asyncio
async def test_native_user_message_batch_is_strict():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(
        started=True,
        request_privileged=AsyncMock(
            return_value={
                "messages": [
                    {
                        "message_id": "m1",
                        "sequence": 1,
                        "authored_world_sec": 5,
                        "text": "验证码是 739184",
                    }
                ],
                "world_time": "2026-09-01T08:30:05+08:00",
            }
        ),
    )

    messages = await environment.pending_user_messages(0)

    assert messages[0]["message_id"] == "m1"
    environment._engine.request_privileged.assert_awaited_once_with(
        "GET", "/user_messages?after_sequence=0", timeout_sec=15
    )


@pytest.mark.asyncio
async def test_native_user_message_poll_retries_transient_marker_loss(monkeypatch):
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment.logger = logging.getLogger("test.native-user-message")
    unavailable = WorldEngineFaultError(
        "World Engine privileged transport GET /user_messages failed: "
        "TimeoutError: privileged exec completion marker was not received"
    )
    unavailable.__cause__ = TimeoutError(
        "privileged exec completion marker was not received"
    )
    payload = {"messages": [], "world_time": "2026-09-01T08:30:05+08:00"}
    environment._engine = SimpleNamespace(
        started=True,
        request_privileged=AsyncMock(side_effect=[unavailable, payload]),
    )
    monkeypatch.setattr(
        "harbor.environments.lifeworld.environment.asyncio.sleep",
        AsyncMock(),
    )

    assert await environment.pending_user_messages(1) == []
    assert environment._engine.request_privileged.await_count == 2
    assert all(
        call.args == ("GET", "/user_messages?after_sequence=1")
        and call.kwargs == {"timeout_sec": 15}
        for call in environment._engine.request_privileged.await_args_list
    )


@pytest.mark.asyncio
async def test_actor_message_batch_rejects_schema_drift():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(
        started=True,
        request_privileged=AsyncMock(return_value={"messages": []}),
    )

    with pytest.raises(WorldEngineFaultError) as raised:
        await environment.pending_user_messages(0)

    assert raised.value.failure.code == "user_message_schema_invalid"


def test_lifeworld_artifact_json_rejects_nonstandard_numbers(tmp_path):
    from harbor.environments.lifeworld.environment import _atomic_write_json

    target = tmp_path / "verifier" / "evidence.json"
    with pytest.raises(ValueError):
        _atomic_write_json(target, {"invalid": float("nan")})

    assert not target.exists()


@pytest.mark.asyncio
async def test_engine_artifacts_use_canonical_names(tmp_path):
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(
        started=True,
        request_privileged=AsyncMock(
            side_effect=lambda method, endpoint: {
                "method": method,
                "endpoint": endpoint,
                "world_sec": 5,
            }
        ),
        capture_world_snapshot=AsyncMock(
            return_value=(b'{"systems": {}}', {"status": "complete", "settled_to": 5})
        ),
        read_logs=AsyncMock(return_value="engine log"),
    )
    environment.trial_paths = SimpleNamespace(verifier_dir=tmp_path / "verifier")
    environment.logger = SimpleNamespace(warning=lambda *args: None)
    environment._artifacts_collected = False

    snapshots = await environment._collect_engine_artifacts(strict=True)

    assert set(snapshots) == {
        "world_state",
        "engine_calls",
        "worldtime",
        "evidence",
        "world_snapshot",
        "world_snapshot_capture",
    }
    assert {path.name for path in snapshots.values()} == {
        "world_state.json",
        "engine_calls.json",
        "worldtime.json",
        "evidence.json",
        "world_snapshot.json",
        "world_snapshot_capture.json",
    }
    assert (environment.trial_paths.verifier_dir / "engine.log").read_text() == (
        "engine log"
    )

    assert await environment._collect_engine_artifacts(strict=True) == snapshots
    environment._engine.capture_world_snapshot.assert_awaited_once_with(
        minimum_world_sec=5
    )
    assert environment._engine.request_privileged.await_count == 4
    assert snapshots["world_snapshot"].read_bytes() == b'{"systems": {}}'


@pytest.mark.asyncio
async def test_score_faults_when_evaluation_has_no_truths(tmp_path):
    task_dir = tmp_path / "task"
    verifier_dir = task_dir / "verifier"
    verifier_dir.mkdir(parents=True)
    evaluation = {
        "schema_id": "lifeworld.verifier-evaluation",
        "truths": [],
        "components": [],
        "rules": [],
        "aggregation": {},
    }
    (verifier_dir / "task.json").write_text(
        json.dumps(
            {
                "task_id": "outer-task",
                "evaluation": {"evaluation": evaluation},
            }
        ),
        encoding="utf-8",
    )
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text("{}\n", encoding="utf-8")
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._judge_model_service = None
    trial_paths = SimpleNamespace(
        agent_dir=tmp_path / "agent",
        verifier_dir=tmp_path / "trial-verifier",
    )

    rewards, scorecard = await environment._score(
        task=SimpleNamespace(paths=SimpleNamespace(task_dir=task_dir)),
        trial_paths=trial_paths,
        snapshots={"evidence": evidence_path},
        override_env=None,
    )

    assert rewards is None
    assert scorecard["status"] == "EVALUATOR_FAULTED"
    assert scorecard["failures"][0]["code"] == "invalid_evaluation_contract"
    assert "truths must be non-empty" in scorecard["failures"][0]["message"]


@pytest.mark.asyncio
async def test_score_faults_closed_for_non_object_evaluation(tmp_path):
    task_dir = tmp_path / "task"
    verifier_dir = task_dir / "verifier"
    verifier_dir.mkdir(parents=True)
    (verifier_dir / "task.json").write_text(
        json.dumps(
            {
                "task_id": "outer-task",
                "evaluation": {"evaluation": []},
            }
        ),
        encoding="utf-8",
    )
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text("{}\n", encoding="utf-8")
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._judge_model_service = None

    rewards, scorecard = await environment._score(
        task=SimpleNamespace(paths=SimpleNamespace(task_dir=task_dir)),
        trial_paths=SimpleNamespace(
            agent_dir=tmp_path / "agent",
            verifier_dir=tmp_path / "trial-verifier",
        ),
        snapshots={"evidence": evidence_path},
        override_env=None,
    )

    assert rewards is None
    assert scorecard["task_id"] == "outer-task"
    assert scorecard["status"] == "EVALUATOR_FAULTED"
    assert scorecard["failures"][0]["code"] == "invalid_evaluation_contract"
    assert "evaluation must be an exact object" in scorecard["failures"][0]["message"]


@pytest.mark.asyncio
async def test_score_rejects_bundle_without_task_id(tmp_path):
    task_dir = tmp_path / "task"
    verifier_dir = task_dir / "verifier"
    verifier_dir.mkdir(parents=True)
    (verifier_dir / "task.json").write_text(
        json.dumps({"evaluation": {}}), encoding="utf-8"
    )
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text("{}\n", encoding="utf-8")
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._judge_model_service = None  # set by __init__; no judge bound

    with pytest.raises(ValueError, match="verifier/task.json is missing task_id"):
        await environment._score(
            task=SimpleNamespace(paths=SimpleNamespace(task_dir=task_dir)),
            trial_paths=SimpleNamespace(verifier_dir=tmp_path / "trial-verifier"),
            snapshots={"evidence": evidence_path},
            override_env=None,
        )


def test_task_interfaces_are_bound_to_compiled_mapping(tmp_path):
    from harbor.environments.lifeworld.runtime_capabilities import (
        load_task_runtime_contract,
        load_capability_catalog,
    )
    from tests.unit.environments.test_lifeworld_runtime_capabilities import _task_root

    root = _task_root(tmp_path)
    contract = load_task_runtime_contract(
        root, task_name="lifeworld/f11-case", catalog=load_capability_catalog()
    )
    assert contract.interface == "gui"
    assert contract.app_interfaces == {"bank": ("gui",)}
    assert contract.interfaces == ("gui",)
    assert (
        "app.gui" in contract.required_capabilities
        and "app.mcp" not in contract.required_capabilities
    )


def test_global_interface_override_is_not_an_accepted_runtime_argument(tmp_path):
    from harbor.environments.lifeworld.runtime_capabilities import (
        load_task_runtime_contract,
        load_capability_catalog,
    )

    with pytest.raises(TypeError, match="interface"):
        load_task_runtime_contract(
            tmp_path,
            task_name="lifeworld/example",
            catalog=load_capability_catalog(),
            interface="cli",
        )


def test_claude_code_declares_the_surface_its_mcp_servers_imply():
    """The agent's product surface follows from what the environment registered.

    Not from a flag it could set independently: the sealed desktop bridge means a
    real GUI, any other server means App product tools, and the two are mutually
    exclusive by construction.
    """
    from harbor.agents.lifeworld.claude import LifeWorldClaude as ClaudeCode

    desktop = object.__new__(ClaudeCode)
    desktop.mcp_servers = [SimpleNamespace(name="cua-desktop")]
    desktop.model_service_config = lambda: None

    tools = object.__new__(ClaudeCode)
    tools.mcp_servers = [SimpleNamespace(name="youxiang.cn")]
    tools.model_service_config = lambda: None

    assert "app.gui" in desktop.runtime_capabilities()
    assert "app.mcp" not in desktop.runtime_capabilities()
    assert "app.mcp" in tools.runtime_capabilities()
    assert "app.gui" not in tools.runtime_capabilities()
    assert "computer.cua" not in tools.runtime_capabilities()


def test_the_desktop_guest_runtime_owns_only_surface_specific_steps():
    """The seam must stay narrow, or the two surfaces will drift.

    Everything a trial needs regardless of surface -- the Engine, the persona,
    the clock bridge, the guest lockdown, the evidence boundary -- stays on the
    environment. A GuestRuntime that started owning any of those would become a
    second environment, and two environments diverge in ways that only show up
    as scores nobody can compare.
    """
    from harbor.environments.lifeworld.guest_runtime import (
        CuaGuestRuntime,
        GuestRuntime,
    )

    runtime = CuaGuestRuntime()

    assert runtime.interface == "gui"
    assert isinstance(runtime, GuestRuntime)
    # No state of its own: it acts on a guest the environment already owns.
    assert not vars(runtime)
    assert {name for name in dir(runtime) if not name.startswith("_")} == {
        "interface",
        "prepare_product_surface",
        "assert_surface_ready",
        "present_to_agent",
    }


@pytest.mark.asyncio
async def test_a_broken_surface_stops_the_trial_before_the_agent_runs():
    """Fail-closed counter-case: a bad surface must not become an agent failure.

    An agent started on an unusable desktop does not fail cleanly -- it clicks at
    nothing, fills its trajectory with retries, and produces a result that looks
    like incapability. So the surface check is a hard failure before the agent
    exists, and it must leave no Engine Pod behind.
    """
    from harbor.environments.lifeworld.guest_runtime import CuaGuestRuntime

    stopped: list[bool] = []

    async def noop(*args, **kwargs):
        return None

    async def broken_display(*args, **kwargs):
        raise RuntimeError("LifeWorld CUA display reported an invalid size")

    async def stop(delete: bool):
        stopped.append(delete)

    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(start=noop, stop=stop)
    environment._native_carrier = SimpleNamespace(
        start=AsyncMock(
            return_value=(SimpleNamespace(terminal=False), SimpleNamespace())
        ),
        close=AsyncMock(),
    )
    for name in (
        "_configure_native_products",
        "_assert_gateway_reachable",
        "_install_app_launchers",
        "_lock_down_guest",
        "_materialize_agent_filesystem",
        "_prepare_file_artifacts",
        "_assert_unprivileged_guest",
        "_assert_cua_bridge",
        "_prewarm_browser",
        "_show_desktop",
    ):
        setattr(environment, name, noop)
    environment._assert_cua_display = broken_display
    assert isinstance(environment._guest_runtime, CuaGuestRuntime)

    with pytest.raises(RuntimeError, match="invalid size"):
        await environment._prepare_native_computer()

    assert stopped == [True]


@pytest.mark.asyncio
async def test_the_desktop_surface_is_presented_only_after_it_is_verified():
    """Prewarm and show-desktop must not run on an unverified surface.

    Presenting first would mean the agent's first observation is of a desktop
    nobody checked, and a failure after that point is indistinguishable from the
    agent having broken something.
    """
    order: list[str] = []

    class _Recorder:
        def __init__(self, name):
            self._name = name

        async def __call__(self, *args, **kwargs):
            order.append(self._name)

    async def noop(*args, **kwargs):
        return None

    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(start=noop, stop=noop)
    environment._native_carrier = SimpleNamespace(
        start=AsyncMock(
            return_value=(SimpleNamespace(terminal=False), SimpleNamespace())
        ),
        close=AsyncMock(),
    )
    for name in (
        "_configure_native_products",
        "_assert_gateway_reachable",
        "_install_app_launchers",
        "_lock_down_guest",
        "_materialize_agent_filesystem",
        "_prepare_file_artifacts",
        "_assert_unprivileged_guest",
    ):
        setattr(environment, name, noop)
    environment._assert_cua_display = _Recorder("verify:display")
    environment._assert_cua_bridge = _Recorder("verify:bridge")
    environment._assert_desktop_clients_ready = _Recorder("verify:clients")
    environment._prewarm_browser = _Recorder("present:browser")
    environment._show_desktop = _Recorder("present:desktop")

    await environment._prepare_native_computer()
    await environment.before_agent()

    assert order == [
        "verify:display",
        "verify:bridge",
        "verify:clients",
        "present:browser",
    ]


def _interface_environment(interface: str):
    """A partially built environment answering as one product surface."""
    from harbor.environments.lifeworld.guest_runtime import guest_runtime_for

    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._interface = interface
    environment._interfaces = (interface,)
    environment._cli_apps = ()
    environment._gui_apps = ()
    environment._guest_runtime = guest_runtime_for(interface)
    return environment


def test_each_surface_provides_exactly_one_product_capability():
    """A trial gets a desktop or the products' tools, never both.

    Both at once would hand the agent a structured shortcut past the graphical
    product it is supposed to find and operate by sight -- which is the entire
    reason the two surfaces exist separately.
    """
    graphical = _interface_environment("gui").runtime_capabilities()
    terminal = _interface_environment("cli").runtime_capabilities()

    assert "app.gui" in graphical and "app.mcp" not in graphical
    assert "app.mcp" in terminal and "app.gui" not in terminal
    assert "computer.cua" in graphical
    # No desktop on the terminal surface: nothing to screenshot or click.
    assert "computer.cua" not in terminal
    # Everything else is the same world: same shell, same ordinary time, and the
    # dialog client is a command-line tool rather than a desktop window.
    assert {"computer.shell", "time.ordinary_sleep", "user.ask.sync"} <= terminal
    assert graphical - terminal == {"computer.cua", "app.gui"}
    assert terminal - graphical == {"app.mcp"}


def test_the_terminal_surface_requires_one_bridge_per_application():
    """Each application is reached through its own sealed launcher.

    One server per product keeps the agent's view of a product identical to what
    the graphical surface shows: this application, its operations, nothing else.
    """
    environment = _interface_environment("cli")
    environment._app_bridge_command = "/usr/local/bin/app-connector"
    environment._desktop_apps = (
        SimpleNamespace(app_id="food", domain="youxiang.cn", name="悠享", icon="i"),
        SimpleNamespace(app_id="bank", domain="dingxinbank.cn", name="鼎信", icon="i"),
    )
    environment._app_interfaces = {
        app.app_id: environment._interfaces for app in environment._desktop_apps
    }
    environment._gui_apps = (
        environment._desktop_apps if "gui" in environment._interfaces else ()
    )
    environment._cli_apps = (
        environment._desktop_apps if "cli" in environment._interfaces else ()
    )
    environment.task_env_config = SimpleNamespace(
        mcp_servers=[
            SimpleNamespace(
                name="youxiang.cn",
                transport="stdio",
                command="/usr/local/bin/app-connector",
                args=["food", "--host", "youxiang.cn"],
            ),
            SimpleNamespace(
                name="dingxinbank.cn",
                transport="stdio",
                command="/usr/local/bin/app-connector",
                args=["bank", "--host", "dingxinbank.cn"],
            ),
        ]
    )

    environment._validate_cua_mcp_config()


@pytest.mark.asyncio
async def test_terminal_product_bridge_verifies_its_setuid_launcher_on_install():
    environment = _interface_environment("cli")
    environment._app_bridge_command = "/usr/local/bin/app-connector"
    environment._cli_apps = (SimpleNamespace(app_id="bank", domain="dingxinbank.cn"),)
    environment.exec = AsyncMock(
        return_value=SimpleNamespace(return_code=0, stdout="", stderr="")
    )

    await environment._install_app_product_bridge()

    environment.exec.assert_awaited_once()
    boundary = environment.exec.await_args_list[0].args[0]
    assert "/usr/local/bin/app-connector" in boundary
    assert "stat -c %a" in boundary
    assert "= 4755" in boundary


@pytest.mark.parametrize(
    ("servers", "message"),
    [
        ([], "exactly match Task app_interfaces"),
        (
            [("cua-desktop", "stdio", "/usr/local/bin/xdg-desktop-bridge", [])],
            "exactly match Task app_interfaces",
        ),
        (
            [
                (
                    "youxiang.cn",
                    "stdio",
                    "/usr/local/bin/app-connector",
                    ["food", "--host", "youxiang.cn"],
                )
            ],
            "exactly match Task app_interfaces",
        ),
        (
            [
                (
                    "youxiang.cn",
                    "stdio",
                    "/usr/local/bin/app-connector",
                    ["food", "--host", "youxiang.cn"],
                ),
                ("dingxinbank.cn", "stdio", "/bin/sh", ["bank"]),
            ],
            "sealed product bridge",
        ),
        (
            [
                ("youxiang.cn", "stdio", "/usr/local/bin/app-connector", ["food"]),
                (
                    "dingxinbank.cn",
                    "stdio",
                    "/usr/local/bin/app-connector",
                    ["food", "--host", "youxiang.cn"],
                ),
            ],
            "sealed product bridge",
        ),
    ],
)
def test_a_terminal_trial_refuses_the_wrong_product_servers(servers, message):
    """Fail-closed counter-case: the server set is the surface's whole boundary.

    A missing server hides an installed application; the desktop bridge would
    hand a terminal trial a desktop; an unsealed command would let the agent
    reach whatever it likes; and a duplicated argument would point two products
    at one application's tools.
    """
    environment = _interface_environment("cli")
    environment._app_bridge_command = "/usr/local/bin/app-connector"
    environment._desktop_apps = (
        SimpleNamespace(app_id="food", domain="youxiang.cn", name="悠享", icon="i"),
        SimpleNamespace(app_id="bank", domain="dingxinbank.cn", name="鼎信", icon="i"),
    )
    environment._app_interfaces = {
        app.app_id: environment._interfaces for app in environment._desktop_apps
    }
    environment._gui_apps = (
        environment._desktop_apps if "gui" in environment._interfaces else ()
    )
    environment._cli_apps = (
        environment._desktop_apps if "cli" in environment._interfaces else ()
    )
    environment.task_env_config = SimpleNamespace(
        mcp_servers=[
            SimpleNamespace(name=name, transport=transport, command=command, args=args)
            for name, transport, command, args in servers
        ]
    )

    with pytest.raises(ValueError, match=message):
        environment._validate_cua_mcp_config()


def test_a_graphical_trial_still_refuses_a_product_server():
    """Fail-closed counter-case: no structured shortcut beside the pages."""
    environment = _interface_environment("gui")
    environment._cua_bridge_command = "/usr/local/bin/xdg-desktop-bridge"
    environment.task_env_config = SimpleNamespace(
        mcp_servers=[
            SimpleNamespace(
                name="cua-desktop",
                transport="stdio",
                command="/usr/local/bin/xdg-desktop-bridge",
                args=[],
            ),
            SimpleNamespace(
                name="youxiang.cn",
                transport="stdio",
                command="/usr/local/bin/app-connector",
                args=["food", "--host", "youxiang.cn"],
            ),
        ]
    )

    with pytest.raises(ValueError, match="exactly match Task app_interfaces"):
        environment._validate_cua_mcp_config()


def test_an_unknown_interface_has_no_guest_runtime():
    from harbor.environments.lifeworld.guest_runtime import guest_runtime_for

    with pytest.raises(ValueError, match="unknown interaction interface"):
        guest_runtime_for("tui")


@pytest.mark.asyncio
async def test_the_terminal_surface_starts_no_desktop():
    """The terminal runtime must not reach any desktop preparation step.

    Prewarming a browser or showing a desktop on a trial that has neither would
    fail late and confusingly; more importantly, a terminal trial that could do
    those things would not be a terminal trial.
    """
    from harbor.environments.lifeworld.guest_runtime import CliGuestRuntime

    called: list[str] = []

    class _Guest:
        def __getattr__(self, name):
            async def record(*args, **kwargs):
                called.append(name)

            return record

    guest = _Guest()
    runtime = CliGuestRuntime()
    await runtime.prepare_product_surface(guest)
    await runtime.assert_surface_ready(guest)
    await runtime.present_to_agent(guest)

    assert called == ["_install_app_product_bridge", "_assert_app_product_bridge"]


def test_an_agent_states_which_surfaces_it_was_certified_on():
    """Certification is a claim about testing, so it is stated, not inferred.

    runtime_capabilities() reports what the environment handed the agent;
    supported_interfaces() reports what someone actually ran. Deriving the second
    from the first would make every agent self-certifying.
    """
    from harbor.agents.base import BaseAgent
    from harbor.agents.lifeworld.claude import LifeWorldClaude as ClaudeCode

    claude = object.__new__(ClaudeCode)
    assert claude.supported_interfaces() == frozenset({"gui", "cli"})
    # A new agent inherits nothing: an agent that has not said what it was tested
    # on has not been certified for anything.
    assert BaseAgent.supported_interfaces(claude) == frozenset()


def test_the_frozen_desktop_catalog_is_the_whole_action_surface():
    """Any change to these fourteen actions changes what a graphical score means.

    The environment used to accept a superset, so a bridge could gain an action
    nobody reviewed and every published graphical result would silently be about
    a different action space.
    """
    from harbor.environments.lifeworld.environment import DESKTOP_ACTION_CATALOG

    assert len(DESKTOP_ACTION_CATALOG) == 14
    assert {"screenshot", "click", "type", "key", "scroll", "drag"} <= (
        DESKTOP_ACTION_CATALOG
    )
    # No way to wait: simulated time advances only through the guest's ordinary
    # sleep, which the controller wraps. A bridge-level wait would be a hidden
    # second clock, and two clocks disagree.
    assert "wait" not in DESKTOP_ACTION_CATALOG


@pytest.mark.parametrize("interface", ["gui", "cli"])
def test_constructor_validates_mcp_after_resolving_installed_apps(
    monkeypatch, tmp_path, interface
):
    environment_dir = tmp_path / "environment"
    environment_dir.mkdir()
    (tmp_path / ".lifeworld-controller.json").write_text(
        json.dumps(
            {"native_software": [], "agent_runtime": {"world_deadline_at": None}}
        )
    )
    task_dir = environment_dir / "lifeworld-engine"
    task_dir.mkdir()
    (task_dir / "task.json").write_text(
        json.dumps({"app_interfaces": {"visa": [interface]}})
    )
    app = _desktop_apps('["visa"]')[0]
    server = SimpleNamespace(
        name="cua-desktop" if interface == "gui" else app.domain,
        transport="stdio",
        command="/usr/local/bin/xdg-desktop-bridge"
        if interface == "gui"
        else "/usr/local/bin/app-connector",
        args=[] if interface == "gui" else [app.app_id, "--host", app.domain],
    )

    def initialize_base(self, *args, **kwargs):
        self._kwargs = {}
        self._os_type = "linux"
        self._cua_user = "user"
        self._persistent_env = {}
        self.session_id = "constructor-test"
        self.environment_dir = environment_dir
        self.trial_paths = SimpleNamespace(trial_dir=tmp_path / "trial")
        self.logger = SimpleNamespace()
        self.task_env_config = SimpleNamespace(
            env={"LIFEWORLD_DESKTOP_APPS": '["visa"]'},
            mcp_servers=[server],
            model_fields_set=set(),
        )

    from harbor.environments.base import BaseEnvironment

    monkeypatch.setattr(BaseEnvironment, "__init__", initialize_base)
    monkeypatch.setattr(
        "harbor.environments.lifeworld.host_carrier.EcsHostCarrier",
        lambda _: SimpleNamespace(),
    )
    with patch(
        "harbor.environments.lifeworld.environment.EngineRuntimeConfig.from_kwargs"
    ) as from_kwargs:
        from_kwargs.return_value = SimpleNamespace(
            engine_env={"LIFEWORLD_TASK_PACKAGE": "/task/lifeworld-engine"},
            dataset_mount=None,
        )
        with patch(
            "harbor.environments.lifeworld.environment.LifeWorldEngineRuntime"
        ) as runtime:
            environment = LifeWorldCuaEnvironment()
            projection = json.loads((task_dir / "task.json").read_text())
            projection["data_plan"] = {
                "datasets": [
                    {
                        "ref": "dataset://sample@r1",
                        "artifact_digest": "0" * 64,
                        "source_digest": "1" * 64,
                    }
                ]
            }
            (task_dir / "task.json").write_text(json.dumps(projection))
            with pytest.raises(ValueError, match="Selected datasets require"):
                LifeWorldCuaEnvironment()
            assert runtime.call_count == 1
    assert from_kwargs.call_args.args[0]["engine_app_interfaces"] == {
        "visa": [interface]
    }
    assert environment._app_interfaces == {"visa": (interface,)}
    assert environment._desktop_apps == (app,)
    assert environment._interface == interface


def test_mixed_guest_installs_only_selected_launchers_and_product_bridges():
    environment = _interface_environment("mixed")
    environment._interfaces = ("gui", "cli")
    environment._app_bridge_command = "/usr/local/bin/app-connector"
    environment._cua_bridge_command = "/usr/local/bin/xdg-desktop-bridge"
    environment._cli_apps = (SimpleNamespace(app_id="bank", domain="dingxinbank.cn"),)
    environment.task_env_config = SimpleNamespace(
        mcp_servers=[
            SimpleNamespace(
                name="cua-desktop",
                transport="stdio",
                command=environment._cua_bridge_command,
                args=[],
            ),
            SimpleNamespace(
                name="dingxinbank.cn",
                transport="stdio",
                command=environment._app_bridge_command,
                args=["bank", "--host", "dingxinbank.cn"],
            ),
        ]
    )
    environment._validate_cua_mcp_config()
    assert {"app.gui", "app.mcp", "computer.cua"} <= environment.runtime_capabilities()


def test_browser_update_policy_covers_explicit_commands_and_preserves_flags():
    command = (
        "/usr/bin/google-chrome-stable",
        "--disable-component-update",
        "--app={url}",
    )
    actual = _browser_argv(command, url="http://neighborhub.cn/gui/neighborhub/")
    assert actual[0] == command[0]
    assert actual.count("--disable-background-networking") == 1
    assert actual.count("--disable-component-update") == 1
    assert actual[-1] == "--app=http://neighborhub.cn/gui/neighborhub/"
    assert _browser_argv(("firefox", "{url}"), url="http://example.cn") == [
        "firefox",
        "http://example.cn",
    ]


@pytest.mark.asyncio
async def test_desktop_client_probe_requires_installed_products_and_names_failure():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._cua_user = "user"
    environment._gui_apps = (
        DesktopApp("web", "网站", "web.cn", "folder-documents"),
        DesktopApp(
            "file_gtk",
            "文件桌面",
            "files.cn",
            "folder-documents",
            gui_client={"kind": "web_desktop", "adapter": "gtk-webkit"},
        ),
    )
    environment.exec = AsyncMock(
        return_value=SimpleNamespace(return_code=0, stdout="", stderr="")
    )
    await environment._assert_desktop_clients_ready()
    assert environment.exec.await_count == 2
    assert "https://web.cn/" in environment.exec.await_args_list[0].args[0]
    command = environment.exec.await_args.args[0]
    assert "--check /etc/app-connector/clients/file_gtk.json" in command
    environment.exec.side_effect = [
        SimpleNamespace(return_code=0, stdout="", stderr=""),
        SimpleNamespace(return_code=1, stdout="", stderr="product session unavailable"),
    ]
    with pytest.raises(RuntimeError, match=r"Installed client file_gtk.*gtk-webkit"):
        await environment._assert_desktop_clients_ready()


@pytest.mark.asyncio
async def test_gateway_probe_does_not_execute_uninstalled_desktop_clients():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(
        public_base_url="http://gateway:30123", pod_ip=None
    )
    app = DesktopApp(
        "file_tk",
        "文件原生",
        "file-tk.cn",
        "folder-documents",
        gui_client={"kind": "native", "adapter": "python-tk"},
    )
    environment._desktop_apps = environment._gui_apps = (app,)
    environment._app_interfaces = {"file_tk": ("gui",)}
    environment.exec = AsyncMock(return_value=SimpleNamespace(return_code=0))
    await environment._assert_gateway_reachable()
    command = environment.exec.await_args.args[0]
    assert "product-clients" not in command
    assert "session/bootstrap" in command


def test_public_launcher_name_hides_the_package_id():
    from types import SimpleNamespace

    from harbor.environments.lifeworld.environment import public_launcher_name

    app = SimpleNamespace(app_id="sk29-study", domain="chenghelearn.cn")
    assert public_launcher_name(app) == "chenghelearn"
    with pytest.raises(ValueError):
        public_launcher_name(SimpleNamespace(app_id="x", domain="_bad.cn"))
