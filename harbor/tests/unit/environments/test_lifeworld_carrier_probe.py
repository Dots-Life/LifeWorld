"""Capability scratch must not consume the native disk or weaken its gate."""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from harbor.environments.lifeworld import carrier_probe


@pytest.fixture
def probe_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(carrier_probe.os, "geteuid", lambda: 0)
    monkeypatch.setattr(carrier_probe.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(carrier_probe.shutil, "which", lambda tool: "/bin/" + tool)
    monkeypatch.setattr(
        carrier_probe.subprocess, "check_output", lambda *a, **k: "tmpfs\n"
    )
    original_temporary_directory = tempfile.TemporaryDirectory
    directories = []

    def temporary_directory(*, prefix, dir):
        assert dir == Path("/dev/shm")
        result = original_temporary_directory(prefix=prefix, dir=tmp_path)
        directories.append(Path(result.name))
        return result

    monkeypatch.setattr(
        carrier_probe.tempfile, "TemporaryDirectory", temporary_directory
    )
    return directories


def test_capacity_refers_to_native_storage_and_scratch_is_retired(
    monkeypatch, probe_tools
):
    storage_paths = []
    disk_usage_type = type(shutil.disk_usage("/"))

    def capacity(path):
        storage_paths.append(path)
        return disk_usage_type(100 * 2**30, 10 * 2**30, 90 * 2**30)

    commands = []

    def command(arguments, **kwargs):
        commands.append(arguments[0])
        if arguments[0] == "mkfs.ext4":
            assert Path(arguments[-1]).stat().st_size == 16 * 2**20
        return subprocess.CompletedProcess(arguments, 0)

    monkeypatch.setattr(carrier_probe.shutil, "disk_usage", capacity)
    monkeypatch.setattr(carrier_probe.subprocess, "run", command)
    result = carrier_probe.probe()
    assert result["free_bytes"] == 90 * 2**30
    assert result["probe_filesystem"] == "tmpfs"
    assert result["readonly_ext4"] and result["network_namespace"]
    assert storage_paths == ["/var/lib"]
    assert commands == ["mkfs.ext4", "unshare"]
    assert len(probe_tools) == 1 and not probe_tools[0].exists()


@pytest.mark.parametrize("failure", ["mkfs.ext4", "unshare"])
def test_failed_capability_stays_failed_and_removes_scratch(
    monkeypatch, probe_tools, failure
):
    def command(arguments, **kwargs):
        if arguments[0] == failure:
            raise subprocess.TimeoutExpired(arguments[0], kwargs["timeout"])
        return subprocess.CompletedProcess(arguments, 0)

    monkeypatch.setattr(carrier_probe.subprocess, "run", command)
    with pytest.raises(subprocess.TimeoutExpired):
        carrier_probe.probe()
    assert len(probe_tools) == 1 and not probe_tools[0].exists()


def test_missing_memory_filesystem_cannot_fall_back_to_disk(monkeypatch, probe_tools):
    monkeypatch.setattr(
        carrier_probe.subprocess, "check_output", lambda *a, **k: "overlayfs\n"
    )
    with pytest.raises(RuntimeError, match="requires tmpfs"):
        carrier_probe.probe()
    assert not probe_tools
