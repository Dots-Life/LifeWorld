"""Pinned binary corrections must reject upstream drift before image sealing."""

import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def correction():
    path = Path(__file__).parents[1] / "harbor/native_guest/claude_background_patch.py"
    spec = importlib.util.spec_from_file_location("claude_background_patch", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fixture_manifest():
    return {
        "schema_id": "lifeworld.native_claude_correction",
        "engine_version": "lifeworld-v2.7",
        "id": "explicit-test-fixture",
        "upstream_version": "fixture",
        "upstream_binary_sha256": hashlib.sha256(b"prefix OLD suffix").hexdigest(),
        "patched_binary_sha256": hashlib.sha256(b"prefix NEW suffix").hexdigest(),
        "replacements": [{"before": "OLD", "after": "NEW", "count": 1}],
    }


def test_binary_correction_is_exact_and_idempotent(correction, fixture_manifest):
    output, receipt = correction.apply_patch_bytes(
        b"prefix OLD suffix", fixture_manifest
    )
    assert output == b"prefix NEW suffix"
    assert receipt["binary_size"] == len(output)
    assert correction.apply_patch_bytes(output, fixture_manifest) == (output, receipt)


@pytest.mark.parametrize("drift", ["binary", "length", "count", "output", "format"])
def test_binary_correction_fails_closed(correction, fixture_manifest, drift):
    manifest = copy.deepcopy(fixture_manifest)
    binary = b"prefix OLD suffix"
    if drift == "binary":
        binary += b"unexpected newer vendor build"
    elif drift == "length":
        manifest["replacements"][0]["after"] = "different length"
    elif drift == "count":
        manifest["replacements"][0]["count"] = 2
    elif drift == "output":
        manifest["patched_binary_sha256"] = "0" * 64
    else:
        manifest["engine_version"] = "unsupported"
    with pytest.raises(ValueError):
        correction.apply_patch_bytes(binary, manifest)


def test_build_lock_checks_implementation_manifest_and_binary_identity(correction):
    root = Path(__file__).parents[1]
    source = json.loads((root / "harbor/native_guest/sources.json").read_text())[
        "harnesses"
    ]["claude"]
    manifest = correction.load_pinned_manifest(source)
    assert (
        manifest["patched_binary_sha256"]
        == source["correction"]["patched_binary_sha256"]
    )
    for key in (
        "implementation_sha256",
        "manifest_sha256",
        "patched_binary_sha256",
        "id",
    ):
        changed = copy.deepcopy(source)
        changed["correction"][key] = "unapproved change"
        with pytest.raises(ValueError):
            correction.load_pinned_manifest(changed)


def test_native_drain_retains_agent_workflow_and_eof_waits():
    """Execute the exact patched JS predicate against the native task taxonomy."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("native JavaScript predicate check requires Node")
    manifest = json.loads(
        (
            Path(__file__).parents[1]
            / "harbor/native_guest/claude-background-patch.json"
        ).read_text()
    )
    replacement = manifest["replacements"][0]
    script = """
    const assert = require('node:assert/strict');
    const tasks = ['local_bash', 'local_agent', 'local_workflow', 'in_process_teammate']
      .map(type => ({type,status:'running',isBackgrounded:true}));
    const K6 = tasks;
    const IS8 = tasks => tasks.filter(q => q.status === 'running');
    const IX = q => ['running', 'pending'].includes(q.status) && q.isBackgrounded !== false;
    const NJ = q => q.type === 'in_process_teammate';
    const sG = q => q.type === 'local_bash';
    """
    script += "let G=true;const original=" + replacement["before"] + ";"
    script += "const closed=" + replacement["after"] + ";"
    script += (
        "assert.deepEqual(closed,original);G=false;const open="
        + replacement["after"]
        + ";"
    )
    script += "assert.deepEqual(open.map(q=>q.type),['local_agent','local_workflow']);"
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


@pytest.fixture
def native_search_snapshot(tmp_path):
    """Exercise the pinned vendor generator after the current build correction."""
    node = shutil.which("node")
    if not node:
        pytest.skip("native shell snapshot check requires Node")
    root = Path(__file__).parents[1]
    source = (root / "tests/fixtures/claude_native_search_snapshot.js").read_text()
    manifest = json.loads(
        (root / "harbor/native_guest/claude-background-patch.json").read_text()
    )
    for replacement in manifest["replacements"]:
        source = source.replace(replacement["before"], replacement["after"])
    script = (
        """
    const jv$ = require('node:path');
    const cP = () => true, a$ = () => 'linux', WKH = () => '/fixture';
    const PU6 = 'CLAUDE_CODE_EXECPATH', g4 = args => JSON.stringify(args[0]);
    const cG5 = ['.git','.svn','.hg','.bzr','.jj','.sl'];
    """
        + source
        + "\nprocess.stdout.write(lG5());"
    )
    generated = subprocess.run(
        [node, "-e", script], check=True, capture_output=True, text=True
    ).stdout
    snapshot = tmp_path / "snapshot.sh"
    snapshot.write_text(generated)
    # An installed native binary makes the old generator take its real native
    # override branch, rather than succeeding through its missing-binary path.
    native = tmp_path / "claude"
    native.write_text("#!/bin/sh\nprintf 'native-search:%s\\n' \"$*\"\nexit 73\n")
    native.chmod(0o755)
    return snapshot, {
        "PATH": os.environ["PATH"],
        "LANG": "C",
        "CLAUDE_CODE_EXECPATH": str(native),
    }


def test_native_shell_uses_system_grep_with_exact_arguments(
    native_search_snapshot, tmp_path
):
    snapshot, env = native_search_snapshot
    directory = tmp_path / ".git"
    directory.mkdir()
    document = directory / "file with spaces.txt"
    document.write_text("ordinary data\nneedle-17\n")
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; grep -rnE -- "^needle-[0-9]+$" "$2"',
            "_",
            str(snapshot),
            str(directory),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result
    assert result.stdout == f"{document}:2:needle-17\n"
    assert result.stderr == ""


def test_native_shell_clears_captured_grep_overrides(native_search_snapshot):
    snapshot, env = native_search_snapshot
    result = subprocess.run(
        [
            "bash",
            "-c",
            (
                "grep() { echo stale-native-override; return 73; }; "
                'alias grep="false"; source "$1"; '
                "if declare -F grep || alias grep 2>/dev/null; then exit 74; fi; "
                'printf "needle\\n" | grep -n needle'
            ),
            "_",
            str(snapshot),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result
    assert result.stdout == "1:needle\n"


def test_native_shell_keeps_other_native_search_tools(native_search_snapshot):
    snapshot, env = native_search_snapshot
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; find . -name needle', "_", str(snapshot)],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 73
    assert result.stdout.startswith(
        "native-search:-S dfs -regextype findutils-default "
    )


def test_native_shell_reports_grep_read_error(native_search_snapshot):
    snapshot, env = native_search_snapshot
    path = Path("/proc/1/timerslack_ns")
    try:
        path.read_bytes()
    except PermissionError:
        pass
    except OSError as error:
        pytest.skip(f"proc read-error fixture unavailable: {error}")
    else:
        pytest.skip("host permits the proc read-error fixture")
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; grep -l needle "$2"',
            "_",
            str(snapshot),
            str(path),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 2, result
    assert str(path) in result.stderr
    assert result.stdout == ""
