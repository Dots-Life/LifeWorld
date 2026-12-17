"""Private shared-filesystem task artifacts, owned by individual runs.

Run directories are claimed with atomic mkdir, and archives published by rename.
No cross-node advisory locks, shared reference counts or cache GC are required.
Only the run's file is mounted; the controller releases it after Pod deletion.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import stat
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from harbor.environments.lifeworld.engine_task_artifact import TaskArtifact

_OBJECT = re.compile(r"[0-9a-f]{64}\.tar\.gz")
_DEFAULT_OWNER_LEASE_TTL_SEC = 3600.0


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def artifact_root(value: object) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("engine_task_artifact_root is required")
    root = Path(value)
    if not root.is_absolute() or root == Path("/") or ".." in root.parts:
        raise ValueError(
            "engine_task_artifact_root must be an absolute private directory"
        )
    if root.resolve() != root:
        raise ValueError("engine_task_artifact_root must not traverse symlinks")
    return root


class EngineArtifactStore:
    def __init__(
        self,
        root: Path,
        namespace: str,
        session_id: str,
        *,
        lease_ttl_sec: float = _DEFAULT_OWNER_LEASE_TTL_SEC,
        now_fn: Callable[[], float] | None = None,
        pid_alive_fn: Callable[[int], bool] | None = None,
        hostname: str | None = None,
    ) -> None:
        self.root = root
        self.namespace = namespace
        self.session_id = session_id
        self.lease_ttl_sec = float(lease_ttl_sec)
        self._now = now_fn or time.time
        self._pid_alive = pid_alive_fn or _pid_is_alive
        self._hostname = hostname or socket.gethostname()
        owner = hashlib.sha256(f"{namespace}\0{session_id}".encode()).hexdigest()
        self.run = root / "runs" / owner
        self._owner_file = self.run / ".owner.json"
        self._owns_run = False

    @staticmethod
    def _directory(path: Path) -> None:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
            raise ValueError(
                f"Engine artifact directory must be private (0700): {path}"
            )

    def _read_owner_metadata(self) -> dict[str, Any] | None:
        try:
            raw = json.loads(self._owner_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def _owner_is_stale(self, metadata: dict[str, Any] | None) -> bool:
        now = self._now()
        if metadata is None:
            try:
                return (now - self.run.stat().st_mtime) > self.lease_ttl_sec
            except OSError:
                return True
        expires_at = metadata.get("expires_at")
        if isinstance(expires_at, (int, float)) and now > float(expires_at):
            return True
        if metadata.get("host") == self._hostname:
            pid = metadata.get("pid")
            if isinstance(pid, int) and not self._pid_alive(pid):
                return True
        return False

    def _write_owner_metadata(self) -> None:
        now = self._now()
        payload = {
            "host": self._hostname,
            "pid": os.getpid(),
            "namespace": self.namespace,
            "session_id": self.session_id,
            "acquired_at": now,
            "expires_at": now + self.lease_ttl_sec,
        }
        tmp = self.run / f".owner.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, self._owner_file)

    def recover_if_stale(self) -> bool:
        """Idempotently reclaim an abandoned run directory whose owner is dead/expired."""
        if not self.has_run() or self._owns_run:
            return False
        if not self._owner_is_stale(self._read_owner_metadata()):
            return False
        shutil.rmtree(self.run, ignore_errors=False)
        return True

    def staging_directory(self, environment_dir: Path) -> Path:
        environment = environment_dir.resolve()
        if self.root.is_relative_to(environment) or environment.is_relative_to(
            self.root
        ):
            raise ValueError("Engine artifact store must be separate from task sources")
        self._directory(self.root)
        self._directory(self.root / "runs")
        if not self._owns_run:
            try:
                self.run.mkdir(mode=0o700)
            except FileExistsError as error:
                if self.recover_if_stale():
                    self.run.mkdir(mode=0o700)
                else:
                    raise ValueError(
                        "Engine artifact run already has an owner; recover it before restarting"
                    ) from error
            self._owns_run = True
            self._write_owner_metadata()
        self._directory(self.run)
        return self.run

    @staticmethod
    def _verify(path: Path, artifact: TaskArtifact) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size != artifact.compressed_bytes
                or hashlib.file_digest(source, "sha256").hexdigest() != artifact.sha256
            ):
                raise ValueError("Engine shared task artifact digest mismatch")

    def publish(self, artifact: TaskArtifact) -> TaskArtifact:
        if not self._owns_run:
            raise ValueError("Engine artifact publication requires an owned run")
        target = self.run / f"{artifact.sha256}.tar.gz"
        existing = list(self.run.glob("*.tar.gz"))
        if existing and existing != [target]:
            raise ValueError("Engine session already owns a different task artifact")
        if target.exists() or target.is_symlink():
            self._verify(target, artifact)
        else:
            # Compression runs on local storage. Publish just the completed
            # immutable file to the shared mount; never rename across devices.
            with tempfile.NamedTemporaryFile(
                prefix=".publish-", dir=self.run, delete=False
            ) as output:
                temporary = Path(output.name)
                try:
                    with artifact.path.open("rb") as source:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                    self._verify(temporary, artifact)
                    temporary.chmod(0o444)
                    os.replace(temporary, target)
                    fd = os.open(self.run, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                finally:
                    temporary.unlink(missing_ok=True)
        return replace(artifact, path=target)

    def has_run(self) -> bool:
        return self.run.exists() or self.run.is_symlink()

    def release(self) -> None:
        if not self.has_run():
            return
        for directory in (self.root, self.root / "runs", self.run):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
                raise ValueError("Engine artifact run identity changed")
        for path in self.run.iterdir():
            if (
                (path.name == ".owner.json" or path.name.startswith(".owner."))
                and path.is_file()
                and not path.is_symlink()
            ):
                continue  # Owner lease metadata written by this run.
            if (
                path.name.startswith(".publish-")
                and path.is_file()
                and not path.is_symlink()
            ):
                continue  # A crashed copy never became a published artifact.
            if (
                path.name.startswith(".prepare-")
                and path.is_dir()
                and not path.is_symlink()
            ):
                continue  # Recover an interrupted publication by its run owner.
            if (
                not _OBJECT.fullmatch(path.name)
                or path.is_symlink()
                or not path.is_file()
            ):
                raise ValueError("Invalid Engine artifact; leaving run intact")
        shutil.rmtree(self.run)
        self._owns_run = False
