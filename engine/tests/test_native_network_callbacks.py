"""Real libslirp socket-failure recovery through the native device callback."""

import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize(
    "probe,expected",
    [
        ("native_network_socket_exhaustion.c", "traffic recovers"),
        ("native_network_poll_capacity.c", "zero control syscalls"),
    ],
)
def test_native_network_socket_lifecycle(tmp_path, probe, expected):
    source = os.environ.get("LIFEWORLD_TEST_USFSTL_SOURCE")
    if source is None or shutil.which("cc") is None:
        pytest.skip(
            "requires cc, pinned libslirp headers/library and LIFEWORLD_TEST_USFSTL_SOURCE"
        )
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads(
        (root / "experiments/unified_time/network-source.json").read_text()
    )
    library = ctypes.CDLL("libslirp.so.0")
    library.slirp_version_string.restype = ctypes.c_char_p
    assert library.slirp_version_string().decode() == manifest["slirp_version"]
    revision = subprocess.check_output(
        ["git", "-C", source, "rev-parse", "HEAD"], text=True
    ).strip()
    assert revision == manifest["commit"]
    program = tmp_path / "network-callback-test"
    subprocess.run(
        [
            "cc",
            "-O2",
            "-ffunction-sections",
            "-fdata-sections",
            "-Wl,--gc-sections",
            "-I" + str(Path(source) / "include"),
            str(root / "tests/probes" / probe),
            "-lslirp",
            "-o",
            str(program),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    completed = subprocess.run(
        [str(program)], capture_output=True, text=True, timeout=10
    )
    assert completed.returncode == 0, completed.stderr
    assert expected in completed.stdout
