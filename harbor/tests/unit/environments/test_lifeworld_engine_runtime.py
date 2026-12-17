import asyncio
import json
import threading
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock


import pytest

from harbor.environments.lifeworld.engine_runtime import (
    EngineHttpError,
    EngineExecTransportError,
    EnginePodFailedError,
    EngineRuntimeConfig,
    LifeWorldEngineRuntime,
    _resource_name,
)
from harbor.models.trial.outcome import WorldEngineFaultError


def _runtime(tmp_path):
    (tmp_path / "lifeworld-engine").mkdir()
    (tmp_path / "lifeworld-engine/task.json").write_text('{"projection":"engine"}')
    for app_id in ["visa", "insurance"]:
        app = tmp_path / "lifeworld-engine/apps" / app_id
        app.mkdir(parents=True)
        (app / "app.json").write_text(
            json.dumps(
                {
                    "schema_id": "lifeworld.app-package",
                    "app_id": app_id,
                    "client": {
                        "mode": "static",
                        "entrypoint": "index.html",
                        "assets": ["app.js", "style.css", "config.json"],
                    },
                }
            )
        )
    config = EngineRuntimeConfig.from_kwargs(
        {
            "engine_task_artifact_root": str(
                tmp_path.parent / (tmp_path.name + "-artifacts")
            ),
            "engine_image": "registry.example/engine:v0.1",
            "engine_namespace": "tests",
            "engine_service_type": "NodePort",
            "engine_gateway_host": "10.0.0.8",
            "engine_task_files": ["lifeworld-engine"],
            "engine_env": {"LIFEWORLD_TASK_PACKAGE": "/task/lifeworld-engine"},
            "engine_app_interfaces": {"visa": ["gui"], "insurance": ["gui"]},
            "engine_gui_apps": ["visa", "insurance"],
            "engine_gui_hosts": {
                "visa": "qiantong.cn",
                "insurance": "andun.cn",
            },
        }
    )
    return LifeWorldEngineRuntime(
        session_id="LifeWorld/Visa Trial_01",
        environment_dir=tmp_path,
        config=config,
        logger=logging.getLogger("test"),
    )


def _pod(runtime):
    with runtime.task_artifact() as artifact:
        return runtime.build_pod(artifact)


def test_resource_name_is_stable_dns_label():
    name = _resource_name("LifeWorld/Visa Trial_01")
    assert name == _resource_name("LifeWorld/Visa Trial_01")
    assert len(name) <= 63
    assert name.startswith("lw-lifeworld-visa-trial-01-")


def test_nested_product_clients_use_exact_declared_gui_paths(tmp_path):
    runtime = _runtime(tmp_path)
    manifest = tmp_path / "lifeworld-engine/apps/visa/app.json"
    app = json.loads(manifest.read_text())
    app["client"]["assets"].append("modules/original/client.js")
    manifest.write_text(json.dumps(app))
    config = runtime.render_gateway_config()
    visa = config.split("server_name qiantong.cn;", 1)[1].split("server_name", 1)[0]
    insurance = config.split("server_name andun.cn;", 1)[1].split("server_name", 1)[0]
    assert 'location = "/modules/original/client.js" {' in visa
    assert "/modules/original/client.js" not in insurance
    assert "location ^~ /modules/" not in config
    assert "location / { return 404; }" in visa



def test_gui_websites_expose_exact_site_protection_routes(tmp_path):
    """Protected websites redirect to /passport/login; the gateway allowlist
    must forward those exact routes or every protected site 404s (R199)."""
    from harbor.environments.lifeworld.engine_runtime import PASSPORT_PATHS

    config = _runtime(tmp_path).render_gateway_config()
    visa = config.split("server_name qiantong.cn;", 1)[1].split("server_name", 1)[0]
    for name in PASSPORT_PATHS:
        assert f"location = /passport/{name} {{" in visa
    assert "location ^~ /passport/" not in config
    assert "location / { return 404; }" in visa

def test_engine_image_is_required():
    with pytest.raises(ValueError, match="engine_image"):
        EngineRuntimeConfig.from_kwargs({})






























def test_engine_gui_apps_are_required_and_valid():
    with pytest.raises(ValueError, match="app_interfaces"):
        EngineRuntimeConfig.from_kwargs({"engine_image": "engine:v0.1"})
    with pytest.raises(ValueError, match="engine_gui_apps|app_interfaces"):
        EngineRuntimeConfig.from_kwargs(
            {
                "engine_image": "engine:v0.1",
                "engine_app_interfaces": {"../visa": ["gui"]},
                "engine_gui_apps": ["../visa"],
            }
        )


@pytest.mark.parametrize(
    "hosts",
    [
        None,
        {"visa": "qiantong.cn", "insurance": "andun.cn"},
        {"visa": "not a host"},
        {"visa": "visa.example"},
    ],
)
def test_engine_gui_hosts_must_exactly_bind_unique_public_hosts(hosts):
    kwargs = {
        "engine_image": "engine:v0.1",
        "engine_app_interfaces": {"visa": ["gui"]},
        "engine_gui_apps": ["visa"],
    }
    if hosts is not None:
        kwargs["engine_gui_hosts"] = hosts

    error = TypeError if hosts is None else ValueError
    with pytest.raises(error, match="engine_gui_hosts"):
        EngineRuntimeConfig.from_kwargs(kwargs)


def test_engine_gui_hosts_must_be_unique():
    with pytest.raises(ValueError, match="unique hosts"):
        EngineRuntimeConfig.from_kwargs(
            {
                "engine_image": "engine:v0.1",
                "engine_app_interfaces": {"visa": ["gui"], "insurance": ["gui"]},
                "engine_gui_apps": ["visa", "insurance"],
                "engine_gui_hosts": {
                    "visa": "qiantong.cn",
                    "insurance": "qiantong.cn",
                },
            }
        )


def test_gateway_host_binding_preserves_declared_app_order(tmp_path):
    config = EngineRuntimeConfig.from_kwargs(
        {
            "engine_task_artifact_root": str(tmp_path / "artifacts"),
            "engine_image": "engine:v0.1",
            "engine_app_interfaces": {"insurance": ["gui"], "visa": ["gui"]},
            "engine_gui_apps": ["insurance", "visa"],
            "engine_gui_hosts": {
                "visa": "qiantong.cn",
                "insurance": "andun.cn",
            },
        }
    )
    assert config.gui_hosts == (
        ("insurance", "andun.cn"),
        ("visa", "qiantong.cn"),
    )




def test_engine_runtime_rejects_invalid_timezone():
    with pytest.raises(ValueError, match="invalid LifeWorld timezone"):
        EngineRuntimeConfig.from_kwargs(
            {
                "engine_image": "engine:v0.1",
                "engine_app_interfaces": {"visa": ["gui"]},
                "engine_gui_apps": ["visa"],
                "engine_gui_hosts": {"visa": "qiantong.cn"},
                "engine_env": {"LIFEWORLD_TIMEZONE": "Mars/Olympus"},
            }
        )






def _cli_runtime(tmp_path):
    (tmp_path / "persona.json").write_text('{"persona_id":"test"}')
    config = EngineRuntimeConfig.from_kwargs(
        {
            "engine_task_artifact_root": str(
                tmp_path.parent / (tmp_path.name + "-artifacts")
            ),
            "engine_image": "registry.example/engine:v0.1",
            "engine_namespace": "tests",
            "engine_service_type": "NodePort",
            "engine_gateway_host": "10.0.0.8",
            "engine_task_files": ["persona.json"],
            "engine_app_interfaces": {"visa": ["cli"], "insurance": ["cli"]},
            "engine_gui_apps": ["visa", "insurance"],
            "engine_gui_hosts": {
                "visa": "qiantong.cn",
                "insurance": "andun.cn",
            },
        }
    )
    return LifeWorldEngineRuntime(
        session_id="LifeWorld/Visa Trial_01",
        environment_dir=tmp_path,
        config=config,
        logger=logging.getLogger("test"),
    )


def test_a_terminal_gateway_publishes_tools_and_no_pages(tmp_path):
    """The applications are the same; only the way to reach them differs.

    Each product keeps its own hostname, so the tenancy boundary is unchanged --
    what changes is that the host serves tool routes instead of pages.
    """
    config = _cli_runtime(tmp_path).render_gateway_config()

    assert "server_name qiantong.cn;" in config
    assert "server_name andun.cn;" in config
    assert "location = /mcp/visa/tools" in config
    assert "location = /mcp/visa/call" in config
    assert "location = /mcp/insurance/tools" in config
    # No page anywhere: a terminal trial has nothing to load in a browser.
    assert "/gui/" not in config


def test_a_graphical_gateway_publishes_no_tool_routes(tmp_path):
    """Fail-closed counter-case: a desktop trial must have no structured shortcut.

    Serving tool routes beside the pages would let an agent call what it is
    supposed to have to find and operate by sight, which is the whole reason the
    two surfaces are separate.
    """
    config = _runtime(tmp_path).render_gateway_config()

    assert "/mcp/" not in config
    assert "location ^~ /gui/visa/" in config


def test_the_gateway_outwaits_the_clients_it_proxies_for(tmp_path):
    """The gateway must never be the first layer to give up on a wait.

    Sleep is the world's only fast-forward, and settling a long one costs real
    seconds -- advancing a day replays a day of scheduled events, some calling
    an actor's model synchronously. Every other layer is sized for that, but
    this route inherited nginx's 60s default: a `sleep 1d` the engine actually
    completed came back as HTTP 504. Advancing is not idempotent, so a retry
    after that false failure would move the world twice.
    """

    config = _runtime(tmp_path).render_gateway_config()

    # The clock client waits 300s; the gateway must allow at least as long.
    assert "proxy_buffering off;" in config
    assert "proxy_next_upstream off;" in config
    assert "proxy_read_timeout 300s;" in config
    assert "proxy_send_timeout 300s;" in config
    assert "x_assistant_capability" not in config
    assert "/ask_user" not in config


def test_a_gateway_publishes_exactly_one_surface(tmp_path):
    """Neither rendering may contain both, whichever way it is configured."""
    for runtime in (_runtime(tmp_path), _cli_runtime(tmp_path)):
        config = runtime.render_gateway_config()
        assert ("/gui/" in config) != ("/mcp/" in config)
        # Everything not named is refused: one default server plus one per app.
        assert config.count("location / { return 404; }") == 4


def test_an_unknown_gateway_interface_is_refused(tmp_path):
    with pytest.raises(ValueError, match="engine_interface is obsolete"):
        EngineRuntimeConfig.from_kwargs(
            {
                "engine_task_artifact_root": str(
                    tmp_path.parent / (tmp_path.name + "-artifacts")
                ),
                "engine_image": "registry.example/engine:v0.1",
                "engine_interface": "tui",
                "engine_app_interfaces": {"visa": ["gui"]},
                "engine_gui_apps": ["visa"],
                "engine_gui_hosts": {"visa": "qiantong.cn"},
            }
        )


def test_terminal_gateway_has_no_private_time_routes_on_product_port(tmp_path):
    runtime = _cli_runtime(tmp_path)
    config = runtime.render_gateway_config()
    public_default = config.split("listen 8082 default_server;", 1)[1].split(
        "listen 8083;", 1
    )[0]
    assert "/native-time/" not in public_default
    assert runtime.native_token not in public_default
    assert "/advance" not in config
    assert "/worldtime" not in config


def test_gateway_routes_each_app_and_both_selected_surfaces(tmp_path):
    from dataclasses import replace

    runtime = _runtime(tmp_path)
    runtime.config = replace(
        runtime.config, app_interfaces={"visa": ("gui",), "insurance": ("cli",)}
    )
    config = runtime.render_gateway_config()
    assert "/gui/visa/" in config and "/mcp/visa/" not in config
    assert "/mcp/insurance/tools" in config and "/gui/insurance/" not in config
    assert "/gui/assets/apps/visa/" in config
    runtime.config = replace(
        runtime.config, app_interfaces={"visa": ("gui", "cli"), "insurance": ("cli",)}
    )
    config = runtime.render_gateway_config()
    assert "/gui/visa/" in config and "/mcp/visa/tools" in config






def test_product_api_routes_are_app_fixed_and_catalogue_is_not_published(tmp_path):
    config = _runtime(tmp_path).render_gateway_config()

    assert "location = /app-api/visa/call" in config
    assert "location = /app-api/insurance/call" in config
    for host, app_id, other in [
        ("qiantong.cn", "visa", "insurance"),
        ("andun.cn", "insurance", "visa"),
    ]:
        server = config.split(f"server_name {host};", 1)[1].split("server {", 1)[0]
        for endpoint in ("call", "file-upload", "file-read"):
            assert f"location = /app-api/{endpoint} {{" in server
            assert f"location = /app-api/{app_id}/{endpoint} {{" in server
            assert f"location = /app-api/{other}/{endpoint} {{" not in server
        assert "proxy_set_header Host $host;" in server
        assert "location / { return 404; }" in server
    assert "/app-api/operations" not in config


@pytest.mark.parametrize("value", [65532, -1, "0", None, False])
def test_incompatible_package_host_identity_is_rejected_before_provision(value):
    with pytest.raises(ValueError, match="engine_run_as_user must be 0"):
        EngineRuntimeConfig.from_kwargs(
            {"engine_image": "image", "engine_run_as_user": value}
        )


def test_gateway_static_paths_follow_each_app_manifest(tmp_path):
    runtime = _runtime(tmp_path)
    p = tmp_path / "lifeworld-engine/apps/insurance/app.json"
    app = json.loads(p.read_text())
    app["client"]["assets"] = ["build/insurance.js", "assets/icon.svg"]
    p.write_text(json.dumps(app))
    config = runtime.render_gateway_config()
    visa = config.split("server_name qiantong.cn;", 1)[1].split("server {", 1)[0]
    insurance = config.split("server_name andun.cn;", 1)[1].split("server {", 1)[0]
    assert 'location = "/app.js" {' in visa
    assert 'location = "/style.css" {' in visa
    assert 'location = "/config.json" {' in visa
    assert 'location = "/index.html" {' in visa
    assert 'location = "/app.js" {' not in insurance
    assert 'location = "/build/insurance.js" {' in insurance
    assert 'location = "/assets/icon.svg" {' in insurance
    assert "location ^~ /assets/" not in config
    assert "location / { return 404; }" in visa
    assert "location / { return 404; }" in insurance


def test_gui_gateway_rejects_missing_or_mismatched_manifest(tmp_path):
    runtime = _runtime(tmp_path)
    p = tmp_path / "lifeworld-engine/apps/visa/app.json"
    app = json.loads(p.read_text())
    app["app_id"] = "insurance"
    p.write_text(json.dumps(app))
    with pytest.raises(ValueError, match="identity"):
        runtime.render_gateway_config()
    p.unlink()
    with pytest.raises(FileNotFoundError):
        runtime.render_gateway_config()


@pytest.mark.parametrize(
    "nodes",
    [None, "node-038", [""], ["node bad"], ["NODE"], ["a" * 64], ["node", "node"], [1]],
)
def test_invalid_node_exclusions_fail_closed(tmp_path, nodes):
    runtime = _runtime(tmp_path)
    kwargs = {
        "engine_image": runtime.config.image,
        "engine_app_interfaces": {"visa": ["gui"]},
        "engine_gui_apps": ["visa"],
        "engine_gui_hosts": {"visa": "qiantong.cn"},
        "engine_excluded_nodes": nodes,
    }
    with pytest.raises(ValueError, match="engine_excluded_nodes"):
        EngineRuntimeConfig.from_kwargs(kwargs)












@pytest.mark.asyncio
async def test_docker_gateway_streams_large_config_over_stdin(tmp_path, monkeypatch):
    """Multi-app tasks can produce >128 KiB nginx configs (exceeding Linux MAX_ARG_STRLEN).

    DockerEngineRuntime must stream the config into container tmpfs via docker exec stdin
    instead of passing LIFEWORLD_GATEWAY_CONFIG in the process environment.
    """
    from contextlib import nullcontext
    from harbor.environments.lifeworld.docker_engine_runtime import DockerEngineRuntime

    (tmp_path / "persona.json").write_text('{"persona_id":"test"}')
    config = EngineRuntimeConfig.from_kwargs(
        {
            "engine_task_artifact_root": str(
                tmp_path.parent / (tmp_path.name + "-artifacts")
            ),
            "engine_image": "registry.example/engine:v0.1",
            "engine_task_files": ["persona.json"],
            "engine_app_interfaces": {"visa": ["gui"]},
            "engine_gui_apps": ["visa"],
            "engine_gui_hosts": {"visa": "qiantong.cn"},
        }
    )
    runtime = DockerEngineRuntime(
        session_id="docker-large-gw",
        environment_dir=tmp_path,
        config=config,
        logger=logging.getLogger("test"),
    )
    assert "LIFEWORLD_GATEWAY_CONFIG" not in runtime._gateway_run_args()

    large_nginx = "events {}\n" + ("# padding\n" * 20_000)
    assert len(large_nginx.encode("utf-8")) > 150_000

    calls = []

    async def fake_docker(*args, stdin=None, timeout=60, check=True):
        calls.append((args, stdin))
        if args[:2] == ("run", "--detach") and runtime.name in args:
            return "a" * 64 + "\n", "", 0
        return "", "", 0

    async def fake_unpack(_artifact):
        return None

    monkeypatch.setattr(runtime, "_docker", fake_docker)
    monkeypatch.setattr(runtime, "_unpack_task", fake_unpack)
    monkeypatch.setattr(runtime, "engine_environment", lambda: ({}, None))
    monkeypatch.setattr(runtime, "task_artifact", lambda: nullcontext(object()))
    monkeypatch.setattr(runtime, "render_gateway_config", lambda: large_nginx)

    await runtime._create_containers()

    assert len(calls) == 3
    gw_run_args, gw_run_stdin = calls[1]
    assert gw_run_args[:2] == ("run", "--detach") and runtime.gateway_name in gw_run_args
    assert gw_run_stdin is None
    gw_exec_args, gw_exec_stdin = calls[2]
    assert gw_exec_args[:3] == ("exec", "-i", runtime.gateway_name)
    assert gw_exec_stdin == large_nginx.encode("utf-8")





def test_environment_factory_only_exposes_local_backends_and_supports_import_path():
    from harbor.environments.factory import _ENVIRONMENT_IMPORTS
    from harbor.models.environment_type import EnvironmentType

    assert set(EnvironmentType) == {EnvironmentType.DOCKER, EnvironmentType.LIFEWORLD_LOCAL}
    assert set(_ENVIRONMENT_IMPORTS) == {EnvironmentType.DOCKER, EnvironmentType.LIFEWORLD_LOCAL}


@pytest.mark.asyncio
async def test_request_privileged_handles_transport_errors_without_name_error(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    runtime._token = "secret"
    runtime._started = True

    async def boom(*_args, **_kwargs):
        raise RuntimeError("transient docker exec error")

    monkeypatch.setattr(runtime, "_exec_engine_command", boom)
    with pytest.raises(RuntimeError, match="transient docker exec error"):
        await runtime.request_privileged("POST", "/non-idempotent", body={})

    class WebSocketBadStatusException(Exception):
        def __init__(self, status_code):
            super().__init__(f"HTTP {status_code}")
            self.status_code = status_code

    async def auth_fail(*_args, **_kwargs):
        raise WebSocketBadStatusException(403)

    monkeypatch.setattr(runtime, "_exec_engine_command", auth_fail)
    with pytest.raises(EngineExecTransportError, match="HTTP 403"):
        await runtime.request_privileged("GET", "/health")
