"""Read a kernel-frozen UML disk without executing anything in the guest."""

from __future__ import annotations

import base64
import errno
import io
import os
from pathlib import Path
import stat
import struct
import subprocess
import tarfile
import re


HEADER = struct.Struct(">IIIQIII4096s")


def merge_cow(cow: Path, backing: Path, destination: Path):
    """Materialize Linux 6.16's current packed COW format, strictly validated."""
    with cow.open("rb", buffering=0) as source:
        header = source.read(HEADER.size)
        if len(header) != HEADER.size:
            raise ValueError("truncated native disk header")
        magic, version, mtime, size, sector, align, fmt, name = HEADER.unpack(header)
        info = backing.stat()
        if (
            (magic, version, sector, align, fmt) != (0x4F4F4F4D, 3, 512, 4096, 0)
            or size != info.st_size
            or mtime != int(info.st_mtime)
            or name.split(b"\0", 1)[0] != os.fsencode(backing.resolve())
            or size % sector
        ):
            raise ValueError("native disk does not match the verified backing image")
        bitmap_offset = (HEADER.size + align - 1) // align * align
        count = size // sector
        bitmap_size = (count + 7) // 8
        source.seek(bitmap_offset)
        bitmap = source.read(bitmap_size)
        if len(bitmap) != bitmap_size:
            raise ValueError("truncated native disk bitmap")
        data_offset = (bitmap_offset + bitmap_size + align - 1) // align * align
        # Exclusive creation prevents accidental replacement of another run.
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        subprocess.run(
            [
                "cp",
                "--reflink=auto",
                "--sparse=always",
                "--",
                str(backing),
                str(destination),
            ],
            check=True,
            capture_output=True,
        )
        os.chmod(destination, 0o600)
        with destination.open("r+b", buffering=0) as target:
            start = None
            for index in range(count + 1):
                present = index < count and bitmap[index // 8] & (1 << (index % 8))
                if present and start is None:
                    start = index
                if start is not None and (not present or index - start >= 2048):
                    length = (index - start) * sector
                    source.seek(data_offset + start * sector)
                    data = source.read(length)
                    if len(data) != length:
                        raise ValueError("truncated native disk data")
                    target.seek(start * sector)
                    target.write(data)
                    start = index if present else None
            os.fsync(target.fileno())
    return destination


def read_file(root: Path, path: str, maximum: int):
    """No symlink traversal, devices or host paths; retain normal user access."""
    if (
        type(path) is not str
        or not path.startswith(("/home/user/", "/media/user/", "/tmp/"))
        or any(part in ("", ".", "..") for part in path.split("/")[1:])
        or type(maximum) is not int
        or not 0 < maximum <= 64 * 1024 * 1024
    ):
        raise ValueError("snapshot read requires a bounded persona file")
    descriptors = []
    result = {"status": "missing", "size_bytes": None, "data": None}

    def accessible(info, bit):
        shift = 6 if info.st_uid == 1000 else 3 if info.st_gid == 1000 else 0
        return bool(info.st_mode & (bit << shift))

    try:
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(descriptor)
        parts = path.split("/")[1:]
        for part in parts[:-1]:
            descriptor = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            descriptors.append(descriptor)
            if not accessible(os.fstat(descriptor), 1):
                raise PermissionError("persona cannot traverse snapshot directory")
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor
        )
        descriptors.append(descriptor)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            result["status"] = "not_regular"
        elif not accessible(info, 4):
            result["status"] = "unreadable"
        elif info.st_size > maximum:
            result.update(status="too_large", size_bytes=info.st_size)
        else:
            chunks = []
            remaining = info.st_size
            while remaining:
                data = os.read(descriptor, min(remaining, 1024 * 1024))
                if not data:
                    raise RuntimeError("frozen file ended before its inode size")
                chunks.append(data)
                remaining -= len(data)
            result.update(
                status="captured",
                size_bytes=info.st_size,
                data=base64.b64encode(b"".join(chunks)).decode(),
            )
    except FileNotFoundError:
        pass
    except OSError as error:
        result["status"] = (
            "unsafe_path"
            if error.errno in (errno.ELOOP, errno.ENOTDIR)
            else "unreadable"
        )
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    return result


class FrozenFilesystem:
    def __init__(self, guest, *, checkpoint_id=None):
        if guest.processes.snapshot is None or not guest.processes.terminal:
            raise RuntimeError(
                "filesystem snapshot requires the actual kernel freeze receipt"
            )
        self.guest = guest
        directory = guest.directory
        if checkpoint_id is not None:
            if type(checkpoint_id) is not str or not re.fullmatch(
                r"checkpoint-[a-f0-9]{32}", checkpoint_id
            ):
                raise ValueError("snapshot requires a controller checkpoint identity")
            directory = directory / "checkpoints" / checkpoint_id
            directory.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.root = directory / "snapshot-root"
        self.image = directory / "snapshot.ext4"
        self.mounted = False

    def prepare(self):
        if os.stat("/proc/self/ns/mnt").st_ino == os.stat("/proc/1/ns/mnt").st_ino:
            raise RuntimeError(
                "snapshot mounting requires a private host mount namespace"
            )
        merge_cow(
            self.guest.directory / "disk.cow",
            self.guest.prepared.rootfs.path,
            self.image,
        )
        self.root.mkdir(mode=0o700)
        subprocess.run(
            [
                "mount",
                "-t",
                "ext4",
                "-o",
                "loop,ro,noload,nosuid,nodev,noexec",
                str(self.image),
                str(self.root),
            ],
            check=True,
            capture_output=True,
        )
        self.mounted = True

    def read(self, path, maximum):
        if not self.mounted:
            raise RuntimeError("frozen filesystem is not mounted")
        return read_file(self.root, path, maximum)

    def discover(self, path, policy):
        if not self.mounted:
            raise RuntimeError("frozen filesystem is not mounted")
        from .file_discovery import discover_files

        return discover_files(
            self.root, path, policy, persona_user="user", uid=1000, gid=1000
        )

    def stat(self, path):
        """Classify a persona path without opening file data or following links."""
        if (
            not self.mounted
            or type(path) is not str
            or not (
                path in ("/home/user", "/media/user")
                or path.startswith(("/home/user/", "/media/user/"))
            )
            or any(part in ("", ".", "..") for part in path.split("/")[1:])
        ):
            raise ValueError("snapshot metadata requires a persona path")
        descriptor = os.open(self.root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parts = path.split("/")[1:]
            for index, part in enumerate(parts):
                flags = os.O_PATH | os.O_NOFOLLOW
                if index < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                next_fd = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = next_fd
                info = os.fstat(descriptor)
                if index < len(parts) - 1:
                    shift = (
                        6 if info.st_uid == 1000 else 3 if info.st_gid == 1000 else 0
                    )
                    if not info.st_mode & (1 << shift):
                        return {"kind": "unreadable"}
            if stat.S_ISDIR(info.st_mode):
                return {"kind": "directory"}
            if stat.S_ISREG(info.st_mode):
                return {"kind": "file"}
            return {"kind": "unsafe_path"}
        except FileNotFoundError:
            return {"kind": "missing"}
        except OSError as error:
            return {
                "kind": "unsafe_path"
                if error.errno in (errno.ELOOP, errno.ENOTDIR)
                else "unreadable"
            }
        finally:
            os.close(descriptor)

    def archive(self, path):
        if (
            not self.mounted
            or type(path) is not str
            or not (
                path in ("/home/user", "/media/user")
                or path.startswith(("/home/user/", "/media/user/"))
            )
        ):
            raise ValueError("directory snapshot requires a persona path")
        parts = path.split("/")[1:]
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError("invalid snapshot directory")

        def accessible(info, bits):
            shift = 6 if info.st_uid == 1000 else 3 if info.st_gid == 1000 else 0
            return info.st_mode & (bits << shift) == bits << shift

        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=descriptor,
                )
                os.close(descriptor)
                descriptor = next_fd
                if not accessible(os.fstat(descriptor), 1):
                    raise PermissionError("persona cannot traverse snapshot directory")
            output = io.BytesIO()
            total = 0
            count = 0
            with tarfile.open(fileobj=output, mode="w:gz") as archive:

                def add(directory, relative):
                    nonlocal total, count
                    if not accessible(directory.stat(), 5):
                        raise PermissionError("persona cannot read snapshot directory")
                    for child in sorted(directory.iterdir()):
                        info = child.lstat()
                        name = relative / child.name
                        count += 1
                        if count > 100000:
                            raise ValueError(
                                "native directory snapshot has too many entries"
                            )
                        if stat.S_ISDIR(info.st_mode):
                            archive.add(child, arcname=str(name), recursive=False)
                            add(child, name)
                        elif stat.S_ISREG(info.st_mode):
                            if not accessible(info, 4):
                                raise PermissionError(
                                    "persona cannot read snapshot file"
                                )
                            total += info.st_size
                            if total > 64 * 1024 * 1024:
                                raise ValueError(
                                    "native directory snapshot exceeds 64 MiB"
                                )
                            archive.add(child, arcname=str(name), recursive=False)
                        else:
                            raise ValueError(
                                "snapshot archive cannot contain links or devices"
                            )

                add(Path(f"/proc/self/fd/{descriptor}"), Path("."))
            return {
                "exists": True,
                "data_b64": base64.b64encode(output.getvalue()).decode(),
            }
        except FileNotFoundError:
            return {"exists": False, "data_b64": None}
        finally:
            os.close(descriptor)

    def close(self):
        if self.mounted:
            subprocess.run(
                ["umount", "--", str(self.root)], check=True, capture_output=True
            )
            self.mounted = False
