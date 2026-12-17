"""Check the sealed ext4 image, including inode times unavailable through utime."""
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


def test_image_inodes_do_not_expose_host_installation_date(tmp_path):
    if not all(shutil.which(tool) for tool in ("mkfs.ext4", "debugfs")):
        pytest.skip("requires ext4 image tools")
    source = Path(__file__).parents[1] / "harbor/native_guest/image_timestamps.py"
    spec = importlib.util.spec_from_file_location("image_timestamps", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "root"
    root.mkdir()
    (root / "directory").mkdir()
    (root / "directory/file.txt").write_text("ordinary data")
    (root / "link").symlink_to("/directory/file.txt")
    installed_at = 1788220800
    paths = module.normalize_tree(root, installed_at)
    image = tmp_path / "root.ext4"
    with image.open("wb") as stream:
        stream.truncate(16 * 1024**2)
    subprocess.run(["mkfs.ext4", "-q", "-F", "-d", str(root), str(image)], check=True,
                   env={**os.environ, "E2FSPROGS_FAKE_TIME": str(installed_at)})
    module.normalize_inode_times(image, paths, installed_at)
    for path in ("/", "/directory", "/directory/file.txt", "/link", "/lost+found"):
        value = subprocess.check_output(["debugfs", "-R", "stat " + path, str(image)], text=True)
        times = re.findall(r"(?:ctime|atime|mtime|crtime): 0x([0-9a-f]+)", value)
        assert len(times) == 4
        assert all(int(value, 16) <= installed_at for value in times)
