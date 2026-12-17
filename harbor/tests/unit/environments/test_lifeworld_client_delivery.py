import base64
import hashlib
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import zipfile

import pytest

from harbor.environments.lifeworld.client_delivery import (
    configuration_path,
    desktop_bridge_ports,
    install_desktop,
    launch_argv,
    validate_selection,
)
from harbor.environments.lifeworld.environment import DesktopApp

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "client_installer", ROOT / "adapters/lifeworld/desktop_apps/install_client.py"
)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def artifact(*, extra=None):
    manifest = {
        "id": "native",
        "kind": "native",
        "adapter": "python-tk",
        "target": "linux-x86_64",
        "dependencies": ["python-3.10", "tk-8.6"],
        "capabilities": [],
        "entrypoint": "main.py",
        "files": ["main.py", "icon.svg"],
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in {
            "client.json": json.dumps(manifest),
            "payload/main.py": "raise RuntimeError('must never execute during installation')",
            "payload/icon.svg": "<svg/>",
            **(extra or {}),
        }.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o100444 << 16
            archive.writestr(info, content)
    raw = output.getvalue()
    selected = {
        "variant": "native",
        "kind": "native",
        "adapter": "python-tk",
        "target": "linux-x86_64",
        "dependencies": ["python-3.10", "tk-8.6"],
        "artifact_digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
    }
    return raw, selected


def test_installer_decodes_only_declared_files_without_executing_python():
    raw, selected = artifact()
    manifest, files = installer.decode_artifact(base64.b64encode(raw), selected)
    assert manifest["adapter"] == "python-tk"
    assert set(files) == {"main.py", "icon.svg"}
    assert b"raise RuntimeError" in files["main.py"]
    with pytest.raises(ValueError, match="digest"):
        installer.decode_artifact(base64.b64encode(raw + b"changed"), selected)
    for extra in (
        {"payload/../outside.py": "private"},
        {"payload/backend.py": "private"},
    ):
        raw, selected = artifact(extra=extra)
        with pytest.raises(ValueError):
            installer.decode_artifact(base64.b64encode(raw), selected)


def test_identity_target_and_launch_contract_reject_arbitrary_commands():
    _, selected = artifact()
    assert validate_selection(selected) == selected
    assert installer.CONFIG_ROOT == Path("/etc/app-connector/clients")
    assert (
        configuration_path("user", "shorebridge_translation")
        == "/etc/app-connector/clients/shorebridge_translation.json"
    )
    assert launch_argv("user", "neutral_file_desk") == [
        "/usr/bin/python3",
        "/usr/local/lib/product-clients/client_runtime.py",
        "/etc/app-connector/clients/neutral_file_desk.json",
    ]
    for changed in (
        {"target": "windows-x86_64"},
        {"adapter": "bash"},
        {"command": "curl secret"},
        {"dependencies": []},
    ):
        with pytest.raises(ValueError):
            validate_selection({**selected, **changed})
    with pytest.raises(ValueError):
        configuration_path("root/../user", "safe")


@pytest.mark.asyncio
async def test_controller_issues_only_task_selected_session_and_fails_missing_runtime():
    raw, selected = artifact()
    app = DesktopApp(
        "neutral_file_desk", "文件小桌", "files-desk.app", "icon", selected
    )
    environment = SimpleNamespace(
        _cua_user="user",
        _gui_apps=(app,),
        _client_profile_id="a" * 32,
        exec=AsyncMock(return_value=SimpleNamespace(return_code=1)),
        _engine=SimpleNamespace(request_privileged=AsyncMock()),
    )
    with pytest.raises(RuntimeError, match="client_runtime_unavailable"):
        await install_desktop(environment, app)
    environment._engine.request_privileged.assert_not_called()
    environment.exec.return_value = SimpleNamespace(return_code=0)
    environment._engine.request_privileged.return_value = {
        "gui_client": selected,
        "artifact": base64.b64encode(raw).decode(),
        "session": {"base_url": "http://files-desk.app", "token": "test-only"},
    }
    await install_desktop(environment, app)
    environment._engine.request_privileged.assert_awaited_once_with(
        "POST",
        "/client-installation",
        {"app_id": "neutral_file_desk", "gui_client": selected},
    )
    assert "install_client.py" in environment.exec.call_args.args[0]
    assert "apt-get" not in environment.exec.call_args.args[0]








def test_loopback_ports_are_controller_owned_stable_and_only_for_selected_webkit():
    def app(app_id, kind, adapter):
        return SimpleNamespace(
            app_id=app_id, gui_client={"kind": kind, "adapter": adapter}
        )

    apps = [
        app("z", "web_desktop", "gtk-webkit"),
        app("web", "website", "static"),
        app("native", "native", "python-tk"),
        app("a", "web_desktop", "gtk-webkit"),
    ]
    assert desktop_bridge_ports(apps) == {"a": 19000, "z": 19001}
    assert desktop_bridge_ports(reversed(apps)) == {"a": 19000, "z": 19001}
    assert desktop_bridge_ports([]) == {}
    with pytest.raises(ValueError, match="installations"):
        desktop_bridge_ports([apps[0], apps[0]])
    with pytest.raises(ValueError, match="adapter"):
        desktop_bridge_ports([app("bad", "web_desktop", "arbitrary")])


def test_webkit_probe_checks_real_loopback_request_and_response(monkeypatch):
    import socket

    directory = ROOT / "adapters/lifeworld/desktop_apps"
    monkeypatch.syspath_prepend(str(directory))
    runtime_spec = importlib.util.spec_from_file_location(
        "client_runtime_probe", directory / "client_runtime.py"
    )
    runtime = importlib.util.module_from_spec(runtime_spec)
    runtime_spec.loader.exec_module(runtime)
    for port in range(19900, 20000):
        with socket.socket() as check:
            try:
                check.bind(("127.0.0.1", port))
            except OSError:
                continue
        runtime.probe_loopback(port)
        with socket.socket() as occupied:
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            occupied.bind(("127.0.0.1", port))
            occupied.listen(1)
            with pytest.raises(OSError):
                runtime.probe_loopback(port)
        break
    else:
        pytest.fail("No free controlled loopback port for runtime probe")
    for bad in (0, True, 5000, 5001, 18911, 20000, "19000"):
        with pytest.raises(ValueError, match="loopback port"):
            runtime.probe_loopback(bad)
