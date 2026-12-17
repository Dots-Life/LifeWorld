import json
import os
import re
import runpy
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _write_suite_case(
    task_root: Path,
    *,
    working_directory: str = "Documents/Personal Affairs",
    user: str = "user",
) -> None:
    task_root.mkdir(parents=True, exist_ok=True)
    home = f"/home/{user}"
    (task_root / ".lifeworld-controller.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.cua-controller-runtime",
                "app_interfaces": {"bank": ["gui"]},
                "agent_runtime": {
                    "working_directory": working_directory,
                    "allow_internet": False,
                    "world_deadline_at": None,
                },
                "guest_runtime": {
                    "user": user,
                    "home_directory": home,
                    "working_directory": f"{home}/{working_directory}",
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
    (task_root / "task.toml").write_text(
        f'schema_id = "1.1"\n\n[agent]\ntimeout_sec = 12345\nuser = "{user}"\n',
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("missing_projection", "invalid CUA controller metadata fields"),
        ("identity_drift", "does not match task.toml"),
        ("working_directory_drift", "is not derived from task user"),
    ],
)
def test_renderer_rejects_guest_runtime_projection_drift(tmp_path, mutation, message):
    suite = tmp_path / "suite"
    task_root = suite / "example-task"
    _write_suite_case(task_root)
    controller_path = task_root / ".lifeworld-controller.json"
    controller = json.loads(controller_path.read_text(encoding="utf-8"))
    if mutation == "missing_projection":
        controller.pop("guest_runtime")
    elif mutation == "identity_drift":
        controller["guest_runtime"]["user"] = "other_user"
    elif mutation == "working_directory_drift":
        controller["guest_runtime"]["working_directory"] = "/home/user/Documents/Wrong"
    else:
        raise AssertionError(mutation)
    controller_path.write_text(json.dumps(controller), encoding="utf-8")

    renderer = runpy.run_path(str(ROOT / "harbor/scripts/render_cua_job.py"))
    with pytest.raises(SystemExit, match=message):
        renderer["resolve_suite_guest_runtime"](suite)


def test_renderer_rejects_suite_without_explicit_guest_contract(tmp_path):
    suite = tmp_path / "suite"
    suite.mkdir()
    renderer = runpy.run_path(str(ROOT / "harbor/scripts/render_cua_job.py"))
    with pytest.raises(SystemExit, match="contains no controller runtime contracts"):
        renderer["resolve_suite_guest_runtime"](suite)


def test_engine_image_builder_prints_content_tag_without_mutating_state():
    builder = ROOT / "harbor/scripts/build_engine_image.sh"
    state_path = ROOT / "harbor/.engine_image"
    before = state_path.read_bytes() if state_path.exists() else None
    env = os.environ.copy()
    env.pop("LIFEWORLD_DESKTOP_RECORDING", None)
    for name in ("TAG", "REGISTRY", "FORCE_BUILD"):
        env.pop(name, None)
    c_env = env | {"LC_ALL": "C"}
    zh_env = env | {"LC_ALL": "zh_CN.UTF-8"}

    result = subprocess.run(
        ["bash", builder, "--print-image"],
        check=True,
        cwd=ROOT,
        env=c_env,
        capture_output=True,
        text=True,
    )

    relative_result = subprocess.run(
        ["bash", "harbor/scripts/build_engine_image.sh", "--print-image"],
        check=True,
        cwd=ROOT,
        env=zh_env,
        capture_output=True,
        text=True,
    )

    assert re.fullmatch(r".+:engine-[0-9a-f]{12}\n", result.stdout)
    assert relative_result.stdout == result.stdout
    after = state_path.read_bytes() if state_path.exists() else None
    assert after == before


def test_rendered_acquire_command_is_self_contained(tmp_path):
    output = tmp_path / "job.yaml"
    suite = tmp_path / "suite"
    suite.mkdir()
    task_root = suite / "example-task"
    _write_suite_case(task_root)
    env = os.environ.copy()
    env.pop("LIFEWORLD_DESKTOP_RECORDING", None)
    env.update(
        {
            "HARBOR_PYTHON": os.sys.executable,
            "LIFEWORLD_NATIVE_BUNDLE_URL": "http://bundle.test/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tar.zst",
            "LIFEWORLD_NATIVE_BUNDLE_SHA256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "LIFEWORLD_NATIVE_CLOUD_PYTHON": str(tmp_path / "cloud-sdk/bin/python"),
            "LIFEWORLD_CUA_IMAGE_ID": "m-test",
            "LIFEWORLD_CUA_USER_ID": "test-user",
            "LIFEWORLD_ENGINE_IMAGE": "registry.example/engine:test",
            "LIFEWORLD_ENGINE_TASK_ARTIFACT_ROOT": str(tmp_path / "task-artifacts"),
            "KUBECONFIG_PATH": str(tmp_path / "kubeconfig"),
            "LIFEWORLD_ENGINE_GATEWAY_HOST": "10.0.0.1",
            "LIFEWORLD_MODEL_NAME": "test-model",
            "LIFEWORLD_MODEL_BASE_URL": "http://model.test",
            "LIFEWORLD_AGENT_TIMEOUT_SEC": "12345",
            "MAX_THINKING_TOKENS": "31999",
            "LIFEWORLD_CUA_GUEST_USER": "must-not-override-task-user",
            "LIFEWORLD_CUA_AGENT_WORKDIR": "/home/wrong/Documents",
            "LIFEWORLD_CUA_EXCLUDED_INSTANCE_IDS_JSON": '["i-quarantined"]',
        }
    )

    subprocess.run(
        [
            os.sys.executable,
            ROOT / "harbor/scripts/render_cua_job.py",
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

    job = yaml.safe_load(output.read_text())
    assert job["artifacts"] == [
        {"source": "/home/user/Documents", "destination": "pc/Documents"},
        {"source": "/home/user/Downloads", "destination": "pc/Downloads"},
    ]
    environment_kwargs = job["environment"]["kwargs"]
    command = environment_kwargs["acquire_command"]
    assert "browser_start_minimized" not in environment_kwargs
    browser_command = environment_kwargs["browser_command"]
    assert browser_command[-1] == "--app={url}"
    assert {
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-translate",
    } <= set(browser_command)
    assert environment_kwargs["native_bundle"]["sha256"] == "a" * 64
    assert environment_kwargs["cua_user"] == "user"
    assert "guest_allow_internet" not in environment_kwargs
    assert environment_kwargs["engine_env"] == {"LIFEWORLD_TIMEZONE": "Asia/Shanghai"}
    assert environment_kwargs["default_exec_timeout_sec"] == 12345
    assert environment_kwargs["desktop_recording"] == {
        "enabled": False,
        "required": False,
        "fps": 6,
        "max_width": 1280,
        "crf": 30,
        "stop_timeout_sec": 30,
        "terminal_panel": True,
        "terminal_width": 720,
        "terminal_columns": 82,
        "terminal_rows": 32,
        "composition_timeout_sec": 1800,
    }
    assert environment_kwargs["excluded_instance_ids"] == ["i-quarantined"]
    assert "reset_guest_home" not in environment_kwargs
    assert "engine_gui_path" not in environment_kwargs
    assert "engine_task_files" not in environment_kwargs
    assert job["agents"][0]["kwargs"]["working_directory"] == (
        "/home/user/Documents/Personal Affairs"
    )
    assert job["agents"][0]["kwargs"]["sandbox_marker"] is False
    assert job["agents"][0]["kwargs"]["max_thinking_tokens"] == 31999
    assert job["agents"][0]["override_timeout_sec"] == 12345
    assert job["agents"][0]["env"]["ANTHROPIC_AUTH_TOKEN"] == (
        "${LIFEWORLD_MODEL_API_KEY}"
    )
    assert job["agents"][0]["env"]["DESKTOP_SCREENSHOT_DELAY_MS"] == ("6000")
    assert command[0] == env["LIFEWORLD_NATIVE_CLOUD_PYTHON"]
    assert command[0] != env["HARBOR_PYTHON"]
    assert environment_kwargs["native_cloud_python"] == command[0]
    assert "--agent-workdir" not in command
    assert command[1].endswith("/environments/ecs/prepare_instance.py")
    assert "--osworld-dir" not in command
    assert not any("placeholder-user" in item for item in command)
    disk_size_flag = command.index("--system-disk-size-gb")
    assert command[disk_size_flag + 1] == "500"


def test_rendered_job_uses_unique_name_for_existing_directory(tmp_path):
    output = tmp_path / "job.yaml"
    suite = tmp_path / "suite"
    suite.mkdir()
    _write_suite_case(suite / "example-task")
    jobs_dir = tmp_path / "jobs"
    (jobs_dir / "lifeworld-cua-demo").mkdir(parents=True)
    env = os.environ.copy()
    env.update(
        {
            "HARBOR_PYTHON": os.sys.executable,
            "LIFEWORLD_NATIVE_BUNDLE_URL": "http://bundle.test/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tar.zst",
            "LIFEWORLD_NATIVE_BUNDLE_SHA256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "LIFEWORLD_NATIVE_CLOUD_PYTHON": os.sys.executable,
            "LIFEWORLD_CUA_IMAGE_ID": "m-test",
            "LIFEWORLD_CUA_USER_ID": "test-user",
            "LIFEWORLD_ENGINE_IMAGE": "registry.example/engine:test",
            "LIFEWORLD_ENGINE_TASK_ARTIFACT_ROOT": str(tmp_path / "task-artifacts"),
            "KUBECONFIG_PATH": str(tmp_path / "kubeconfig"),
            "LIFEWORLD_ENGINE_GATEWAY_HOST": "10.0.0.1",
            "LIFEWORLD_MODEL_NAME": "test-model",
            "LIFEWORLD_MODEL_BASE_URL": "http://model.test",
            "LIFEWORLD_AGENT_TIMEOUT_SEC": "12345",
            "MAX_THINKING_TOKENS": "31999",
            "LIFEWORLD_JOB_NAME": "lifeworld-cua-demo",
            "LIFEWORLD_CUA_RUN_ID": "lifeworld-cua-demo",
            "LIFEWORLD_JOBS_DIR": str(jobs_dir),
        }
    )

    subprocess.run(
        [
            os.sys.executable,
            ROOT / "harbor/scripts/render_cua_job.py",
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

    config = yaml.safe_load(output.read_text())
    assert config["job_name"].startswith("lifeworld-cua-demo-")
    assert config["environment"]["kwargs"]["run_id"] == config["job_name"]
    assert "guest_allow_internet" not in config["environment"]["kwargs"]
    assert config["jobs_dir"] == str(jobs_dir.resolve())


def test_engine_image_ships_the_verifier_truth_catalog():
    """The Engine cannot project a typed truth without its catalog corpus.

    truth_catalog.py resolves the corpus by walking up for
    contracts/lifeworld/verifier-truths. The image used to copy only
    lifeworld/, so the Engine started fine and then faulted the first time a
    Task asked for a typed truth -- mid-trial, on the cluster, which is the
    worst place to discover a packaging gap.
    """
    builder = (ROOT / "harbor/scripts/build_engine_image.sh").read_text(
        encoding="utf-8"
    )
    catalog_relative = "contracts/lifeworld/verifier-truths/corpus.json"

    assert (ROOT / catalog_relative).is_file()
    # Staged into the build context, copied into the image, and hashed into the
    # tag -- a catalog edit must produce a different image, not silently reuse
    # the published one.
    assert '"$HERE/stage_engine_sources.py" "$ENGINE_ROOT" "$CTX"' in builder
    assert "COPY contracts/ /engine/contracts/" in builder
    identity = runpy.run_path(str(ROOT / "harbor/scripts/engine_source_identity.py"))
    assert {"lifeworld", "contracts"} <= set(identity["SOURCE_DIRECTORIES"])


def test_a_catalog_edit_changes_the_engine_image_tag(tmp_path):
    """Fail-closed counter-case: the tag must not ignore contract artifacts."""
    import shutil

    fixture = tmp_path / "engine"
    for name in ("lifeworld", "worldengine_sdk", "contracts"):
        (fixture / name).mkdir(parents=True)
    for name in (
        "harbor/scripts/build_engine_image.sh",
        "harbor/scripts/engine_source_identity.py",
        "harbor/scripts/stage_engine_sources.py",
        "harbor/scripts/check_engine_image.py",
    ):
        target = fixture / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    builder = fixture / "harbor/scripts/build_engine_image.sh"
    catalog = fixture / "contracts/corpus.json"
    catalog.write_text("{}\n")
    env = os.environ.copy()
    for name in ("TAG", "REGISTRY", "FORCE_BUILD"):
        env.pop(name, None)
    env["LC_ALL"] = "C"

    def _tag() -> str:
        return subprocess.run(
            ["bash", builder, "--print-image"],
            check=True,
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        ).stdout

    original = catalog.read_bytes()
    before = _tag()
    try:
        catalog.write_bytes(original + b"\n")
        after = _tag()
    finally:
        catalog.write_bytes(original)

    assert after != before
    assert _tag() == before


@pytest.mark.parametrize("domain_ingress", [False, True])
def test_nex_job_renders_without_ecs_checkout_or_credentials(tmp_path, domain_ingress):
    suite = tmp_path / "suite"
    _write_suite_case(suite / "native-case")
    output = tmp_path / "nex.yaml"
    env = {
        "PATH": os.environ["PATH"],
        "LIFEWORLD_CUA_RESOURCE": "nexsandbox",
        "LIFEWORLD_NEX_NETWORK_POLICY": "lifeworld-approved-policy",
        "LIFEWORLD_NEX_IMAGE": "registry.invalid/carrier@sha256:" + "a" * 64,
        "LIFEWORLD_NEX_TRANSPORT_IMAGE": "registry.invalid/transport@sha256:"
        + "c" * 64,
        "LIFEWORLD_NEX_IMAGE_ARCHIVE_JSON": json.dumps(
            {"sha256": "d" * 64, "image_id": "sha256:" + "a" * 64}
        ),
        "LIFEWORLD_NATIVE_BUNDLE_URL": "http://bundle.invalid/pinned.tar.zst",
        "LIFEWORLD_NATIVE_BUNDLE_SHA256": "b" * 64,
        "LIFEWORLD_ENGINE_IMAGE": "registry.invalid/engine:pinned",
        "LIFEWORLD_ENGINE_TASK_ARTIFACT_ROOT": str(tmp_path / "artifacts"),
        "KUBECONFIG_PATH": str(tmp_path / "kubeconfig"),
        "LIFEWORLD_ENGINE_GATEWAY_HOST": "10.0.0.1",
        "LIFEWORLD_MODEL_NAME": "model-test",
        "LIFEWORLD_MODEL_BASE_URL": "http://models.invalid",
        "LIFEWORLD_CUA_EXCLUDED_INSTANCE_IDS_JSON": '["unused-ecs-id"]',
    }
    if domain_ingress:
        env.pop("LIFEWORLD_ENGINE_GATEWAY_HOST")
        env.update(
            {
                "LIFEWORLD_ENGINE_GATEWAY_URL_TEMPLATE": "https://runtime.corp.test/runs/{service_name}/products",
                "LIFEWORLD_ENGINE_NATIVE_GATEWAY_URL_TEMPLATE": "https://runtime.corp.test/runs/{service_name}/time",
                "LIFEWORLD_ENGINE_GATEWAY_HOST_MODE": "upstream",
                "LIFEWORLD_MODEL_BASE_URL": "https://runtime.corp.test/models",
            }
        )
    subprocess.run(
        [
            os.sys.executable,
            ROOT / "harbor/scripts/render_cua_job.py",
            "--output",
            output,
            "--suite",
            suite,
            "--harbor-root",
            tmp_path / "no-ecs-checkout",
        ],
        check=True,
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    config = yaml.safe_load(output.read_text())
    assert config["environment"]["import_path"].endswith(":LifeWorldNexEnvironment")
    kwargs = config["environment"]["kwargs"]
    assert kwargs["nex"]["image"] == env["LIFEWORLD_NEX_IMAGE"]
    assert kwargs["nex"]["image_archive"] == json.loads(
        env["LIFEWORLD_NEX_IMAGE_ARCHIVE_JSON"]
    )
    assert (
        kwargs["nex"]["network_policy_reference"] == env["LIFEWORLD_NEX_NETWORK_POLICY"]
    )
    if domain_ingress:
        assert kwargs["engine_gateway_host"] is None
        assert kwargs["engine_gateway_host_mode"] == "upstream"
        assert (
            kwargs["engine_gateway_url_template"]
            == env["LIFEWORLD_ENGINE_GATEWAY_URL_TEMPLATE"]
        )
        assert (
            kwargs["engine_native_gateway_url_template"]
            == env["LIFEWORLD_ENGINE_NATIVE_GATEWAY_URL_TEMPLATE"]
        )
    assert (
        not {
            "lease",
            "pool_name",
            "user_id",
            "run_id",
            "acquire_command",
            "native_cloud_python",
            "excluded_instance_ids",
        }
        & kwargs.keys()
    )
    assert kwargs["native_bundle"]["sha256"] == "b" * 64
    assert config["agents"][0]["override_timeout_sec"] == 36000


@pytest.mark.parametrize(
    "deadline",
    [
        None,
        "2026-10-12T12:00:00+08:00",
        "2026-11-13T10:00:00Z",
        "2026-10-12T12:00:00",
        "2026-02-30T12:00:00Z",
        True,
    ],
)
def test_renderer_validates_current_world_deadline_contract(tmp_path, deadline):
    root = tmp_path / "suite" / "task"
    _write_suite_case(root)
    path = root / ".lifeworld-controller.json"
    data = json.loads(path.read_text())
    data["agent_runtime"]["world_deadline_at"] = deadline
    path.write_text(json.dumps(data))
    renderer = runpy.run_path(str(ROOT / "harbor/scripts/render_cua_job.py"))
    if deadline is None or deadline in {
        "2026-10-12T12:00:00+08:00",
        "2026-11-13T10:00:00Z",
    }:
        assert renderer["resolve_suite_guest_runtime"](root.parent).user == "user"
    else:
        with pytest.raises(SystemExit, match="world_deadline_at"):
            renderer["resolve_suite_guest_runtime"](root.parent)
