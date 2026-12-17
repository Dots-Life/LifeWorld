import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from harbor.environments.lifeworld.carrier_devices import prepare_devices


def kernel(tmp_path):
    root = tmp_path / "sys"
    for name, value in {
        "devices/virtual/misc/loop-control/dev": "10:237",
        "class/misc/tun/dev": "10:200",
        "block/loop0/dev": "7:0",
        "block/loop1/dev": "7:1",
    }.items():
        path = root / name
        path.parent.mkdir(parents=True)
        path.write_text(value)
    return root


def test_missing_nodes_use_kernel_identity_and_existing_nodes_are_preserved(
    tmp_path, monkeypatch
):
    sys = kernel(tmp_path)
    dev = tmp_path / "dev"
    nodes = {}
    created = []
    original = Path.lstat

    def lstat(path):
        return nodes[path] if path in nodes else original(path)

    def mknod(path, mode, number):
        created.append(path)
        nodes[path] = SimpleNamespace(st_mode=mode, st_rdev=number)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(os, "mknod", mknod)
    expected = ["loop-control", "net/tun", "loop0", "loop1"]
    assert prepare_devices(dev=dev, sys=sys) == expected
    assert prepare_devices(dev=dev, sys=sys) == expected
    assert len(created) == 4
    assert nodes[dev / "net/tun"].st_rdev == os.makedev(10, 200)
    assert nodes[dev / "loop1"].st_mode == stat.S_IFBLK | 0o600


@pytest.mark.parametrize("symlink", [False, True])
def test_existing_file_or_symlink_is_never_replaced(tmp_path, symlink):
    sys = kernel(tmp_path)
    dev = tmp_path / "dev"
    dev.mkdir()
    victim = tmp_path / "untouched"
    victim.write_text("preserve")
    target = dev / "loop-control"
    if symlink:
        target.symlink_to(victim)
    else:
        target.write_text("wrong-device")
    with pytest.raises(RuntimeError, match="identity mismatch"):
        prepare_devices(dev=dev, sys=sys)
    assert victim.read_text() == "preserve"


def test_missing_kernel_support_fails_without_creating_devices(tmp_path):
    with pytest.raises(RuntimeError, match="kernel has no loop"):
        prepare_devices(dev=tmp_path / "dev", sys=tmp_path / "sys")
    assert not (tmp_path / "dev").exists()
