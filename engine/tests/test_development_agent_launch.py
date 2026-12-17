"""Offline launch contract: package Agent tests never use the pool's oracle job."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.test_cua_demo_launch import _write_suite_case

ROOT = Path(__file__).resolve().parents[1]
HARBOR = (
    Path(os.environ["HARBOR_ROOT"])
    if os.environ.get("HARBOR_ROOT")
    else (ROOT.parents[2] if len(ROOT.parents) > 2 else ROOT.parent) / "dots-harbor"
)
HARBOR_PYTHON = Path(os.environ.get("HARBOR_PYTHON") or HARBOR / ".venv/bin/python")


@pytest.mark.parametrize("custom", [False, True])
def test_agent_renderer_keeps_real_agent_model_and_recording(tmp_path, custom):
    suite = tmp_path / "suite"
    _write_suite_case(suite / "example")
    output = tmp_path / "agent.yaml"
    env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
    env.update(
        {
            "HARBOR_PYTHON": str(HARBOR_PYTHON),
            "LIFEWORLD_INTERACTION_MODE": "agent",
            "LIFEWORLD_MODEL_NAME": "fixture-model",
            "LIFEWORLD_MODEL_BASE_URL": "http://model.test:20153",
            "LIFEWORLD_NATIVE_BUNDLE_URL": "http://bundle.test/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tar.zst",
            "LIFEWORLD_NATIVE_BUNDLE_SHA256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "LIFEWORLD_NATIVE_CLOUD_PYTHON": str(HARBOR_PYTHON),
            "LIFEWORLD_CUA_IMAGE_ID": "fixture-image",
            "LIFEWORLD_CUA_USER_ID": "fixture-user",
            "LIFEWORLD_ENGINE_IMAGE": "engine:fixture",
            "LIFEWORLD_ENGINE_TASK_ARTIFACT_ROOT": str(tmp_path / "task-artifacts"),
            "LIFEWORLD_ENGINE_GATEWAY_HOST": "10.0.0.1",
            "KUBECONFIG_PATH": str(tmp_path / "kubeconfig"),
            "LIFEWORLD_AGENT_TIMEOUT_SEC": "900",
            "LIFEWORLD_DESKTOP_RECORDING": "1",
            "PYTHONPATH": str(HARBOR / "src"),
        }
    )
    if custom:
        config = tmp_path / "custom-agent.json"
        config.write_text(
            json.dumps(
                {
                    "import_path": "harbor.agents.lifeworld.claude:LifeWorldClaude",
                    "env": {
                        "ANTHROPIC_API_KEY": "${MODEL_TEST_KEY}",
                        "ANTHROPIC_BASE_URL": "http://model.test:20153",
                    },
                    "kwargs": {"max_turns": 10},
                }
            )
        )
        env["LIFEWORLD_AGENT_CONFIG_FILE"] = str(config)
    subprocess.run(
        [
            str(HARBOR_PYTHON),
            str(ROOT / "harbor/scripts/render_cua_job.py"),
            "--output",
            str(output),
            "--suite",
            str(suite),
            "--harbor-root",
            str(HARBOR),
        ],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )
    job = yaml.safe_load(output.read_text())
    assert job["interaction"] == {"mode": "agent"}
    agent = job["agents"][0]
    assert agent["import_path"] == "harbor.agents.lifeworld.claude:LifeWorldClaude"
    assert agent["model_name"] == "fixture-model"
    assert agent["override_timeout_sec"] == 900
    assert (
        agent["kwargs"]["working_directory"] == "/home/user/Documents/Personal Affairs"
    )
    assert agent["env"]["ANTHROPIC_API_KEY"] == (
        "${MODEL_TEST_KEY}" if custom else "${LIFEWORLD_MODEL_API_KEY}"
    )
    assert job["environment"]["kwargs"]["engine_task_artifact_root"] == str(
        tmp_path / "task-artifacts"
    )
    assert "engine_task_secret_max_bytes" not in job["environment"]["kwargs"]
    assert job["environment"]["kwargs"]["native_bundle"]["sha256"] == "a" * 64
    assert job["environment"]["kwargs"]["desktop_recording"]["enabled"]


def test_pool_runner_renders_separate_agent_job_without_cloud_resources(tmp_path):
    (tmp_path / "VERSION").write_text((ROOT / "VERSION").read_text())
    here = tmp_path / "harbor"
    here.mkdir()
    (here / "scripts").mkdir()
    runner = here / "scripts/run_human_ops_pool.sh"
    runner.write_text((ROOT / "harbor/scripts/run_human_ops_pool.sh").read_text())
    (here / "scripts/service_owner.sh").write_text(
        (ROOT / "harbor/scripts/service_owner.sh").read_text()
    )
    (here / "scripts/build_engine_image.sh").write_text(
        '#!/bin/sh\nprintf "engine:fixture\\n"\n'
    )
    (
        here / "scripts/model_gateway.sh"
    ).write_text("""start_model_gateway() { export LIFEWORLD_MODEL_GATEWAY_STATE="$HERE/gateway"; }
cleanup_model_proxy() { :; }
model_proxy_host() { printf '127.0.0.1\\n'; }
""")
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.json").write_text("{}")
    model = tmp_path / "model.env"
    model.write_text(
        "LIFEWORLD_MODEL_PROTOCOL=anthropic\nLIFEWORLD_MODEL_NAME=fixture-model\nLIFEWORLD_MODEL_BASE_URL=http://model.test\n"
    )
    credential = tmp_path / "credential.env"
    credential.write_text("LIFEWORLD_MODEL_API_KEY=fixture\n")
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.touch()
    harbor_root = tmp_path / "dots-harbor"
    (harbor_root / "src/harbor").mkdir(parents=True)
    binary = tmp_path / "bin"
    binary.mkdir()
    for name in ("aliyun", "pdfinfo", "pdftotext", "curl"):
        dependency = binary / name
        dependency.write_text("#!/bin/sh\nexit 0\n")
        dependency.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    python = binary / "record-python"
    python.write_text(f"""#!{os.sys.executable}
import json, os, sys
with open({str(calls)!r}, 'a') as out:
    out.write(json.dumps({{'args': sys.argv[1:], 'mode': os.environ.get('LIFEWORLD_INTERACTION_MODE'), 'timeout': os.environ.get('LIFEWORLD_AGENT_TIMEOUT_SEC')}}) + '\\n')
""")
    python.chmod(0o755)
    config = tmp_path / "pool.env"
    config.write_text(
        "\n".join(
            [
                f"HARBOR_ROOT={harbor_root}",
                f"HARBOR_PYTHON={python}",
                f"LIFEWORLD_MANUAL_TASK_PACKAGE={task}",
                "LIFEWORLD_MODEL_NAME=fixture-model",
                "LIFEWORLD_MODEL_PROTOCOL=anthropic",
                "LIFEWORLD_MODEL_BASE_URL=http://model.test",
                f"LIFEWORLD_MODEL_CREDENTIAL_ENV={credential}",
                f"KUBECONFIG_PATH={kubeconfig}",
                "LIFEWORLD_ENGINE_GATEWAY_HOST=10.0.0.1",
                "LIFEWORLD_ENGINE_AUTO_BUILD=0",
                "LIFEWORLD_ENGINE_IMAGE=engine:fixture",
                f"LIFEWORLD_ENGINE_TASK_ARTIFACT_ROOT={tmp_path / 'task-artifacts'}",
                "LIFEWORLD_AGENT_TIMEOUT_SEC=86400",
                "dsw_host=http://dsw.test",
                "JUPYTER_NAME=fixture",
            ]
        )
        + "\n"
    )
    env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
    env["PATH"] = str(binary) + os.pathsep + env["PATH"]
    subprocess.run(
        ["bash", str(runner), "--config", str(config), "--slots", "0"],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )
    observed = [json.loads(row) for row in calls.read_text().splitlines()]
    renders = [row for row in observed if row["args"][0].endswith("render_cua_job.py")]
    assert len(renders) == 2
    assert renders[0]["mode"] == "manual"
    assert renders[1]["mode"] == "agent"
    assert renders[0]["timeout"] == "86400"
    # The selected Task timeout is preserved for both generated templates.
    assert renders[1]["timeout"] == "86400"
    launch = observed[-1]
    assert launch["args"][:2] == ["-m", "harbor.human_ops.launch"]
    argument = launch["args"].index("--development-agent-job-config")
    agent_path = launch["args"][argument + 1]
    assert agent_path.endswith(".agent.generated.yaml")
    assert agent_path == renders[1]["args"][renders[1]["args"].index("--output") + 1]
