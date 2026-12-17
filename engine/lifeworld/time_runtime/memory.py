"""Run-owned UML RAM backing, separate from disks and immutable evidence."""

import asyncio
import json
import os
from pathlib import Path
import subprocess

from .channel import complete_transaction


class GuestMemory:
    def __init__(self, directory):
        self.path = Path(directory) / "ram"
        self.created = False
        self.mounted = False
        self._close_task = None

    def _failure_evidence(self, error):
        """Keep the actual mount error and RAM holders in private evidence."""
        evidence = {
            "error": type(error).__name__, "message": str(error),
            "stderr": getattr(error, "stderr", b""),
            "mount_namespace": os.readlink("/proc/self/ns/mnt"),
            "mounts": [], "holders": [], "truncated": False,
        }
        if isinstance(evidence["stderr"], bytes):
            evidence["stderr"] = evidence["stderr"].decode(errors="replace")
        evidence["mounts"] = [
            line for line in Path("/proc/self/mountinfo").read_text().splitlines()
            if str(self.path) in line
        ]
        # The RAM files are normally unlinked immediately after mmap. Check
        # their device identity as well as paths; an fd-only search misses
        # mapped files whose descriptors have already been closed.
        device = self.path.stat().st_dev
        device_text = f"{os.major(device):02x}:{os.minor(device):02x}"
        for process in Path("/proc").iterdir():
            if not process.name.isdecimal():
                continue
            matches = []
            try:
                with (process / "maps").open() as stream:
                    maps = stream.read(8 * 1024 * 1024)
                    if stream.read(1):
                        evidence["truncated"] = True
                for line in maps.splitlines():
                    fields = line.split(None, 5)
                    if str(self.path) in line or (
                        evidence["mounts"] and len(fields) >= 5 and fields[3] == device_text
                    ):
                        if len(matches) < 64:
                            matches.append(line)
                        else:
                            evidence["truncated"] = True
                for descriptor in (process / "fd").iterdir():
                    try:
                        target = os.readlink(descriptor)
                        if target.startswith(str(self.path) + "/") or (
                            evidence["mounts"] and descriptor.stat().st_dev == device
                        ):
                            if len(matches) < 64:
                                matches.append(f"fd {descriptor.name}: {target}")
                            else:
                                evidence["truncated"] = True
                    except (FileNotFoundError, ProcessLookupError):
                        pass
                for name in ("cwd", "root"):
                    entry = process / name
                    if evidence["mounts"] and entry.stat().st_dev == device:
                        matches.append(f"{name}: {os.readlink(entry)}")
                if matches:
                    evidence["holders"].append({
                        "pid": int(process.name),
                        "stat": (process / "stat").read_text(),
                        "references": matches,
                    })
                    if len(evidence["holders"]) >= 256:
                        evidence["truncated"] = True
                        break
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        destination = self.path.parent / "memory-close-failure.json"
        destination.write_text(json.dumps(evidence, indent=2) + "\n")
        error.add_note(f"RAM teardown stderr: {evidence['stderr']}; evidence: {destination}")

    def _start(self, memory_mb):
        if type(memory_mb) is not int or memory_mb < 1024:
            raise ValueError("UML RAM requires an explicit memory budget")
        # The daemon already owns a private mount namespace. Never use the
        # Docker default /dev/shm (64 MiB/noexec) or overlay-backed /tmp.
        self.path.mkdir(mode=0o700)
        self.created = True
        subprocess.run(
            [
                "mount",
                "-t",
                "tmpfs",
                "-o",
                f"size={memory_mb + 64}m,mode=0700,nosuid,nodev,exec",
                "lifeworld-ram",
                str(self.path),
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        self.mounted = True

    async def start(self, memory_mb):
        # Join a started mount before cancellation; cleanup must know whether
        # the mount actually happened. Never silently fall back to a disk file.
        try:
            await complete_transaction(asyncio.to_thread(self._start, memory_mb))
        except BaseException:
            await self.close()
            raise

    def _close(self):
        if self.mounted or self.created and self.path.is_mount():
            try:
                subprocess.run(
                    ["umount", str(self.path)],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
            except Exception as error:
                # Never retry a blind umount, lazy-detach, or label a busy
                # mount released. Keep both the resource and its diagnostics.
                try:
                    self._failure_evidence(error)
                except Exception as diagnostic_error:
                    error.add_note(f"RAM teardown evidence failed: {diagnostic_error}")
                    error.add_note(f"umount stderr: {getattr(error, 'stderr', None)!r}")
                raise
            self.mounted = False
        if self.created:
            self.path.rmdir()
            self.created = False

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(asyncio.to_thread(self._close))
        await complete_transaction(self._close_task)
