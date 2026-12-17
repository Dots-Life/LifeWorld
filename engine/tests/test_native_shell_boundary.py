import os
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "harbor/native_guest/shell_sandbox.c"


def test_shell_launcher_removes_model_and_service_credentials(tmp_path):
    binary = tmp_path / "shell-sandbox"
    subprocess.run(
        [
            "cc",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-DLW_TEST_MODE",
            "-DLW_TARGET_UID=0",
            '-DLW_REAL_BASH="/bin/sh"',
            '-DLW_REAL_DASH="/bin/sh"',
            '-DLW_WORK_CLI="/nonexistent"',
            str(SOURCE),
            "-o",
            str(binary),
        ],
        check=True,
    )
    environment = {
        **os.environ,
        "ANTHROPIC_API_KEY": "private",
        "DESKTOP_MODEL_API_KEY": "private",
        "LIFEWORLD_ACTOR_LLM_API_KEY": "private",
        "LIFEWORLD_MODEL_AUTH_TOKEN": "private",
        "LIFEWORLD_MODEL_BASE_URL": "http://127.0.0.1:8000",
        "NEX_API_KEY": "private",
        "CODEX_HOME": "/home/user/.config/Codex",
        "CODEX_THREAD_ID": "019d944c-9f25-7a02-9a14-6b7444062b97",
        "CODEX_SANDBOX": "private",
        "CODEX_API_KEY": "private",
        "SAFE_VALUE": "visible",
    }
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'printf "%s|%s|%s|%s|%s|%s|%s|%s|%s|%s\\n" '
            '"${ANTHROPIC_API_KEY-unset}" '
            '"${DESKTOP_MODEL_API_KEY-unset}" '
            '"${LIFEWORLD_ACTOR_LLM_API_KEY-unset}" '
            '"${LIFEWORLD_MODEL_AUTH_TOKEN-unset}" '
            '"${NEX_API_KEY-unset}" '
            '"${CODEX_SANDBOX-unset}" '
            '"${CODEX_API_KEY-unset}" '
            '"${CODEX_HOME-unset}" '
            '"${CODEX_THREAD_ID-unset}" '
            '"$SAFE_VALUE"',
        ],
        executable=binary,
        env=environment,
        text=True,
        capture_output=True,
        check=True,
    )
    assert (
        result.stdout
        == "unset|unset|unset|unset|unset|unset|unset|/home/user/.config/Codex|019d944c-9f25-7a02-9a14-6b7444062b97|visible\n"
    )


def test_trusted_controller_shell_keeps_its_parent_cgroup():
    source = SOURCE.read_text()
    assert '"/proc/self/cgroup"' in source
    assert 'LW_TRUSTED_CGROUP "0::/user.slice/user-1000.slice"' in source
    assert "if (!in_trusted_controller() && enter_work_cli() != 0)" in source


def test_world_readable_launcher_names_no_platform_identity():
    source = SOURCE.read_text().lower()
    for term in ("lifeworld", "harbor", "nex_"):
        assert term not in source
