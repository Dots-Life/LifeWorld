import base64
import struct

import pytest

from lifeworld.time_runtime.snapshot import HEADER, merge_cow, read_file


def test_frozen_reader_rejects_links_special_files_and_unreadable_paths(tmp_path):
    home = tmp_path / "home/user"
    home.mkdir(parents=True)
    file = home / "report.txt"
    file.write_bytes(b"complete report")
    assert (
        base64.b64decode(read_file(tmp_path, "/home/user/report.txt", 100)["data"])
        == file.read_bytes()
    )
    assert read_file(tmp_path, "/home/user/report.txt", 2)["status"] == "too_large"
    assert read_file(tmp_path, "/home/user/missing.txt", 10)["status"] == "missing"
    (home / "linked").symlink_to("/etc/passwd")
    assert read_file(tmp_path, "/home/user/linked", 1024)["status"] == "unsafe_path"
    file.chmod(0o000)
    assert read_file(tmp_path, "/home/user/report.txt", 100)["status"] == "unreadable"
    with pytest.raises(ValueError):
        read_file(tmp_path, "/home/user/../../etc/passwd", 100)


def test_cow_merges_written_sectors_and_rejects_wrong_backing(tmp_path):
    backing = tmp_path / "rootfs.ext4"
    backing.write_bytes(b"a" * (16 * 512))
    cow = tmp_path / "disk.cow"
    header = HEADER.pack(
        0x4F4F4F4D,
        3,
        int(backing.stat().st_mtime),
        backing.stat().st_size,
        512,
        4096,
        0,
        str(backing).encode(),
    )
    bitmap_offset = 8192
    data_offset = 12288
    with cow.open("wb") as file:
        file.write(header)
        file.seek(bitmap_offset)
        file.write(bytes([0b10000001, 0b10000000]))
        for sector in (0, 7, 15):
            file.seek(data_offset + sector * 512)
            file.write(bytes([sector]) * 512)
    merged = merge_cow(cow, backing, tmp_path / "snapshot.ext4")
    expected = bytearray(backing.read_bytes())
    for sector in (0, 7, 15):
        expected[sector * 512 : (sector + 1) * 512] = bytes([sector]) * 512
    assert merged.read_bytes() == expected
    assert backing.read_bytes() == b"a" * len(expected)
    with cow.open("r+b") as file:
        file.seek(8)
        file.write(struct.pack(">I", int(backing.stat().st_mtime) - 1))
    with pytest.raises(ValueError, match="verified backing"):
        merge_cow(cow, backing, tmp_path / "invalid.ext4")


def test_truncated_cow_data_cannot_be_published(tmp_path):
    backing = tmp_path / "rootfs.ext4"
    backing.write_bytes(b"a" * 512)
    cow = tmp_path / "disk.cow"
    with cow.open("wb") as file:
        file.write(
            HEADER.pack(
                0x4F4F4F4D,
                3,
                int(backing.stat().st_mtime),
                512,
                512,
                4096,
                0,
                str(backing).encode(),
            )
        )
        file.seek(8192)
        file.write(b"\x01")
    with pytest.raises(ValueError, match="truncated native disk data"):
        merge_cow(cow, backing, tmp_path / "invalid.ext4")


def test_directory_snapshot_rejects_links_and_private_files(tmp_path):
    from lifeworld.time_runtime.snapshot import FrozenFilesystem
    import base64
    import io
    import tarfile
    import pytest

    root = tmp_path / "root"
    directory = root / "home/user/Documents"
    directory.mkdir(parents=True, mode=0o755)
    (directory / "answer.txt").write_text("complete")
    (directory / "empty").mkdir()
    snapshot = object.__new__(FrozenFilesystem)
    snapshot.root, snapshot.mounted = root, True
    result = snapshot.archive("/home/user/Documents")
    with tarfile.open(
        fileobj=io.BytesIO(base64.b64decode(result["data_b64"])), mode="r:gz"
    ) as archive:
        assert archive.extractfile("answer.txt").read() == b"complete"
        assert archive.getmember("empty").isdir()
    (directory / "link").symlink_to("/etc/shadow")
    with pytest.raises(ValueError, match="links or devices"):
        snapshot.archive("/home/user/Documents")
    (directory / "link").unlink()
    (directory / "answer.txt").chmod(0o600)
    with pytest.raises(PermissionError):
        snapshot.archive("/home/user/Documents")


def test_frozen_metadata_uses_inode_type_and_persona_traversal(tmp_path):
    import os
    from lifeworld.time_runtime.snapshot import FrozenFilesystem

    directory = tmp_path / "home/user/Documents.v2"
    directory.mkdir(parents=True)
    (directory / "no-extension").write_text("report")
    (directory / "linked").symlink_to("/etc/passwd")
    os.mkfifo(directory / "pipe")
    snapshot = object.__new__(FrozenFilesystem)
    snapshot.root, snapshot.mounted = tmp_path, True
    assert snapshot.stat("/home/user/Documents.v2") == {"kind": "directory"}
    assert snapshot.stat("/home/user/Documents.v2/no-extension") == {"kind": "file"}
    assert snapshot.stat("/home/user/absent") == {"kind": "missing"}
    for name in ("linked", "pipe"):
        assert snapshot.stat("/home/user/Documents.v2/" + name) == {
            "kind": "unsafe_path"
        }
    directory.chmod(0o700)
    assert snapshot.stat("/home/user/Documents.v2/no-extension") == {
        "kind": "unreadable"
    }
    with pytest.raises(ValueError, match="persona path"):
        snapshot.stat("/etc/shadow")
