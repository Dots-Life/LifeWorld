import json
import os
import subprocess
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "harbor/scripts/render_cua_job.py"


def _render_manual_job(tmp_path: Path, interface: str, **overrides: str) -> dict:
    suite = tmp_path / "suite"
    task = suite / "manual-demo"
    task.mkdir(parents=True)
    (task / ".lifeworld-controller.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.cua-controller-runtime",
                "app_interfaces": {"bank": [interface]},
                "agent_runtime": {
                    "working_directory": "Documents/Personal Affairs",
                    "allow_internet": False,
                    "world_deadline_at": None,
                },
                "guest_runtime": {
                    "user": "user",
                    "home_directory": "/home/user",
                    "working_directory": "/home/user/Documents/Personal Affairs",
                },
                "agent_filesystem": {
                    "schema_id": "lifeworld.agent-filesystem",
                    "base_pack": "cn-personal-desktop@2026-08",
                    "entries": [],
                },
            }
        ),
        encoding="utf-8",
    )
    (task / "task.toml").write_text(
        'schema_id = "1.1"\n\n[agent]\ntimeout_sec = 12345\nuser = "user"\n',
        encoding="utf-8",
    )
    output = tmp_path / f"manual-{interface}.yaml"
    env = os.environ.copy()
    for name in (
        "LIFEWORLD_MODEL_NAME",
        "LIFEWORLD_MODEL_BASE_URL",
        "LIFEWORLD_MODEL_API_KEY",
    ):
        env.pop(name, None)
    env.update(
        {
            "HARBOR_PYTHON": os.sys.executable,
            "LIFEWORLD_MODEL_BASE_URL": "http://world-models.test",
            "LIFEWORLD_NATIVE_BUNDLE_URL": "http://bundle.test/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tar.zst",
            "LIFEWORLD_NATIVE_BUNDLE_SHA256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "LIFEWORLD_NATIVE_CLOUD_PYTHON": os.sys.executable,
            "LIFEWORLD_CUA_IMAGE_ID": "m-test",
            "LIFEWORLD_CUA_USER_ID": "test-user",
            "LIFEWORLD_ENGINE_IMAGE": "registry.example/engine:test",
            "LIFEWORLD_ENGINE_TASK_ARTIFACT_ROOT": str(tmp_path / "task-artifacts"),
            "KUBECONFIG_PATH": str(tmp_path / "kubeconfig"),
            "LIFEWORLD_ENGINE_GATEWAY_HOST": "10.0.0.1",
            "LIFEWORLD_AGENT_TIMEOUT_SEC": "12345",
            "LIFEWORLD_INTERACTION_MODE": "manual",
            "LIFEWORLD_MANUAL_CONSOLE": interface,
            "LIFEWORLD_MANUAL_BIND_HOST": "0.0.0.0",
            "LIFEWORLD_MANUAL_PORT": "18890",
            "LIFEWORLD_MANUAL_PUBLIC_URL": "https://manual.example/{port}",
            "LIFEWORLD_MANUAL_SSH_TARGET": "developer@dsw-host",
            "LIFEWORLD_MANUAL_TIMEOUT_SEC": "7200",
            "LIFEWORLD_CUA_CONCURRENCY": "8",
        }
    )
    for name, value in overrides.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value

    subprocess.run(
        [
            os.sys.executable,
            RENDERER,
            "--output",
            output,
            "--suite",
            suite,
            "--harbor-root",
            "/opt/harbor",
        ],
        check=True,
        cwd=ROOT,
        env=env,
    )
    return yaml.safe_load(output.read_text(encoding="utf-8"))


def test_manual_renderer_supports_gui_without_model_credentials(tmp_path):
    job = _render_manual_job(tmp_path, "gui")

    assert job["interaction"] == {
        "mode": "manual",
        "interface": "gui",
        "bind_host": "0.0.0.0",
        "port": 18890,
        "public_url": "https://manual.example/{port}",
        "ssh_target": "developer@dsw-host",
        "timeout_sec": 7200.0,
        "shell_working_directory": "/home/user/Documents/Personal Affairs",
        "shell_timeout_sec": 120,
        "screenshot_delay_sec": 0.0,
    }
    assert job["n_concurrent_trials"] == 1
    assert job["agents"] == [{"name": "oracle"}]
    environment = job["environment"]["kwargs"]
    assert environment["native_bundle"]["sha256"] == "a" * 64
    assert environment["require_desktop"] is True
    assert environment["cua_bridge_command"] == "/usr/local/bin/xdg-desktop-bridge"
    assert all("ANTHROPIC" not in json.dumps(value) for value in job["agents"])


def test_manual_renderer_supports_cli_through_the_same_job_contract(tmp_path):
    job = _render_manual_job(tmp_path, "cli")

    assert job["interaction"]["mode"] == "manual"
    assert job["interaction"]["interface"] == "cli"
    assert job["n_concurrent_trials"] == 1
    assert job["agents"] == [{"name": "oracle"}]


def test_engine_services_use_clusterip_behind_the_service_gateway(tmp_path):
    default = _render_manual_job(tmp_path / "default", "gui")["environment"]["kwargs"]
    assert default["engine_service_type"] == "NodePort"
    assert default["engine_service_gateway"] is None

    job = _render_manual_job(
        tmp_path / "gateway",
        "gui",
        LIFEWORLD_ENGINE_SERVICE_GATEWAY="http://203.0.113.74:30880",
        LIFEWORLD_ENGINE_GATEWAY_HOST=None,
    )
    environment = job["environment"]["kwargs"]
    assert environment["engine_service_type"] == "ClusterIP"
    assert environment["engine_service_gateway"] == "http://203.0.113.74:30880"
    from harbor.environments.lifeworld.engine_runtime import EngineRuntimeConfig

    config = EngineRuntimeConfig.from_kwargs(
        {**environment, "engine_app_interfaces": {"bank": ["gui"]},
         "engine_gui_apps": ["bank"], "engine_gui_hosts": {"bank": "qiantong.cn"}}
    )
    assert config.service_type == "ClusterIP"
    assert config.service_gateway == "http://203.0.113.74:30880"
