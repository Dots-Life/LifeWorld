"""Trusted startup checks stay outside the ordinary shell isolation boundary."""

import os
import pwd
import shlex
import subprocess
import sys

import pytest

from harbor_cua.native_setup import native_launch_argv, native_source_check


@pytest.mark.parametrize("valid", [True, False])
def test_source_check_runs_in_primary_and_failures_prevent_harness(tmp_path, valid):
    source = tmp_path / "client.py"
    source.write_text("print('client')")
    installed = tmp_path / "installed.py"
    installed.write_text(source.read_text() if valid else "different")
    installed.chmod(0o444)
    marker = tmp_path / "check.json"
    checked = native_source_check(
        source, str(installed), owner=pwd.getpwuid(os.getuid()).pw_name
    )
    identity = (
        "import os,json;from pathlib import Path;"
        f"Path({str(marker)!r}).write_text(json.dumps({{'pid':os.getpid()}}))"
    )
    shell = (
        "import os;assert 'DESKTOP_MODEL_API_KEY' not in os.environ;"
        "assert 'OPENAI_API_KEY' not in os.environ"
    )
    harness = (
        "import os,json;from pathlib import Path;"
        f"assert json.loads(Path({str(marker)!r}).read_text())['pid']==os.getpid();"
        "assert os.environ['DESKTOP_MODEL_API_KEY']=='fixture';print('harness-ran')"
    )
    argv = native_launch_argv(
        [sys.executable, "-c", harness],
        [shlex.join([sys.executable, "-c", shell])],
        checks=[checked, identity],
    )
    result = subprocess.run(
        argv,
        env={
            **os.environ,
            "DESKTOP_MODEL_API_KEY": "fixture",
            "OPENAI_API_KEY": "fixture",
        },
        capture_output=True,
        text=True,
    )
    if valid:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "harness-ran"
    else:
        assert result.returncode != 0
        assert "harness-ran" not in result.stdout
        assert not marker.exists()
