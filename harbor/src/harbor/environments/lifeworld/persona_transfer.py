from __future__ import annotations

import asyncio
import base64
import logging
import json
import shlex
import tarfile
import tempfile
import uuid
from pathlib import Path, PurePosixPath

from harbor.environments.cua.cua_client import CuaClient
from harbor.environments.cua.shell import ShellDialect

_UPLOAD_CHUNK_BYTES = 3 * 1024 * 1024
_DOWNLOAD_CHUNK_BYTES = 8 * 1024 * 1024
_MISSING_DIRECTORY_RC = 44


class PersonaFileTransport:
    """Move files through a control service without broadening persona access.

    The CUA service owns an agent-inaccessible staging directory. Uploads are
    written there through CUA's native file API and piped into a command running
    as the persona. Downloads reverse that flow. The control account therefore
    never needs direct access to the persona's home, while the persona gains no
    access to Harbor's staging artifacts.
    """

    def __init__(
        self,
        *,
        cua: CuaClient,
        shell: ShellDialect,
        persona_user: str,
        staging_root: str,
        logger: logging.Logger | None = None,
    ) -> None:
        self._cua = cua
        self._shell = shell
        self._persona_user = persona_user
        self._staging_root = staging_root.rstrip("/")
        self._logger = logger or logging.getLogger(__name__)

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        prefix = await self._stage_encoded_file(Path(source_path), kind="upload")
        parent = str(PurePosixPath(target_path).parent)
        persona_command = (
            f"mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(target_path)}"
        )
        try:
            await self._pipe_encoded_stage(prefix, persona_command, timeout_sec=600)
        finally:
            await self._remove_encoded_stage(prefix)

    async def upload_overlay_file(
        self, source_path: Path | str, target_path: str
    ) -> None:
        """Create one validated overlay file without clobbering existing data."""
        target = self._overlay_target(target_path)
        prefix = await self._stage_encoded_file(Path(source_path), kind="overlay")
        parent = str(PurePosixPath(target).parent)
        persona_command = (
            f"mkdir -p {shlex.quote(parent)} && "
            f"if test -e {shlex.quote(target)} || test -L {shlex.quote(target)}; "
            "then exit 45; fi && "
            f"cat > {shlex.quote(target)}"
        )
        try:
            await self._pipe_encoded_stage(prefix, persona_command, timeout_sec=600)
        finally:
            await self._remove_encoded_stage(prefix)

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        source = Path(source_dir)
        if not source.exists():
            raise FileNotFoundError(f"Source directory not found: {source}")
        with tempfile.TemporaryDirectory(prefix="harbor-persona-up-") as directory:
            archive = Path(directory) / "upload.tar.gz"
            await asyncio.to_thread(_make_tar, source, archive)
            prefix = await self._stage_encoded_file(archive, kind="upload-dir")
        persona_command = (
            f"mkdir -p {shlex.quote(target_dir)} && "
            f"tar -xzf - -C {shlex.quote(target_dir)}"
        )
        try:
            await self._pipe_encoded_stage(prefix, persona_command, timeout_sec=900)
        finally:
            await self._remove_encoded_stage(prefix)

    async def trash_overlay_path(self, target_path: str) -> None:
        """Move one validated persona-owned overlay target to the user trash."""
        target = self._overlay_target(target_path)
        command = (
            f"if test -e {shlex.quote(target)} || test -L {shlex.quote(target)}; then "
            f"/usr/bin/gio trash -- {shlex.quote(target)}; fi"
        )
        result = await self._run_control(self._as_persona(command), timeout_sec=120)
        if result.return_code != 0:
            raise RuntimeError(
                f"persona overlay cleanup failed (rc={result.return_code})"
            )

    async def finalize_overlay_file(
        self, target_path: str, *, mode: int, mtime: int, digest: str
    ) -> None:
        """Apply deterministic metadata and verify one uploaded file."""
        target = self._overlay_target(target_path)
        if mode < 0 or mode > 0o777 or mtime < 0:
            raise ValueError("invalid overlay file metadata")
        expected = digest.removeprefix("sha256:")
        if len(expected) != 64 or any(
            char not in "0123456789abcdef" for char in expected
        ):
            raise ValueError("invalid overlay digest")
        command = " && ".join(
            [
                f"test -f {shlex.quote(target)}",
                f"chmod {mode:o} {shlex.quote(target)}",
                f"touch -d @{mtime} {shlex.quote(target)}",
                f"printf '%s  %s\n' {shlex.quote(expected)} {shlex.quote(target)} | sha256sum -c - >/dev/null",
            ]
        )
        result = await self._run_control(self._as_persona(command), timeout_sec=120)
        if result.return_code != 0:
            raise RuntimeError(
                f"persona overlay verification failed (rc={result.return_code})"
            )

    def _overlay_target(self, target_path: str) -> str:
        path = PurePosixPath(target_path)
        home = PurePosixPath("/home") / self._persona_user
        media = PurePosixPath("/media") / self._persona_user
        if (
            not path.is_absolute()
            or path in {home, media}
            or not (home in path.parents or media in path.parents)
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise ValueError("overlay target escapes persona-owned roots")
        return path.as_posix()

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        stage = await self._stage_persona_output(
            f"cat {shlex.quote(source_path)}", kind="download", timeout_sec=600
        )
        assert stage is not None
        try:
            await self._copy_stage_to_local(stage, Path(target_path))
        finally:
            await self._remove_stage(stage)

    async def snapshot_file(self, source_path: str, maximum_bytes: int) -> dict:
        from .file_artifacts import GUEST_READER, ArtifactSnapshotError

        source = self._overlay_target(source_path)
        command = shlex.join(
            ["/usr/bin/python3", "-I", "-c", GUEST_READER, source, str(maximum_bytes)]
        )
        stage = await self._stage_persona_output(
            command, kind="artifact-snapshot", timeout_sec=60
        )
        assert stage is not None
        try:
            # Base64 + JSON envelope; an oversized/partial reply is an owned fault.
            payload = await self._read_stage(
                stage, maximum_bytes=(maximum_bytes * 4 // 3) + 65536
            )
            try:
                return json.loads(payload)
            except (ValueError, UnicodeError) as exc:
                raise ArtifactSnapshotError("invalid staged artifact snapshot") from exc
        finally:
            await self._remove_stage(stage)

    async def discover_files(self, source_path, policy):
        from .file_artifacts import GUEST_DISCOVERER, ArtifactSnapshotError

        source = PurePosixPath(source_path)
        bases = (
            PurePosixPath("/home") / self._persona_user,
            PurePosixPath("/media") / self._persona_user,
        )
        if (
            not source.is_absolute()
            or not any(source == base or base in source.parents for base in bases)
            or any(
                part.startswith(".") or "\\" in part or any(ord(c) < 32 for c in part)
                for part in source.parts[1:]
            )
        ):
            raise ValueError("candidate discovery escaped visible persona directories")
        command = shlex.join(
            [
                "/usr/bin/python3",
                "-I",
                "-c",
                GUEST_DISCOVERER,
                source.as_posix(),
                json.dumps(policy, separators=(",", ":")),
            ]
        )
        stage = await self._stage_persona_output(
            command, kind="artifact-discovery", timeout_sec=60
        )
        assert stage is not None
        try:
            payload = await self._read_stage(stage, maximum_bytes=128 * 8192 + 65536)
            try:
                return json.loads(payload)
            except (ValueError, UnicodeError) as error:
                raise ArtifactSnapshotError(
                    "invalid staged artifact discovery"
                ) from error
        finally:
            await self._remove_stage(stage)

    async def read_file_range(
        self, source_path: str, *, offset: int, length: int
    ) -> bytes:
        if offset < 0 or length <= 0:
            raise ValueError("offset must be non-negative and length must be positive")
        command = (
            f"dd if={shlex.quote(source_path)} iflag=skip_bytes,count_bytes "
            f"skip={offset} count={length} status=none"
        )
        stage = await self._stage_persona_output(command, kind="range", timeout_sec=60)
        assert stage is not None
        try:
            return await self._read_stage(stage, maximum_bytes=length)
        finally:
            await self._remove_stage(stage)

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> bool:
        command = (
            f"if ! test -d {shlex.quote(source_dir)}; then "
            f"exit {_MISSING_DIRECTORY_RC}; fi; "
            f"tar -C {shlex.quote(source_dir)} -czf - ."
        )
        stage = await self._stage_persona_output(
            command,
            kind="download-dir",
            timeout_sec=900,
            missing_return_code=_MISSING_DIRECTORY_RC,
        )
        if stage is None:
            self._logger.warning(
                "persona download directory does not exist: %s", source_dir
            )
            return False
        with tempfile.TemporaryDirectory(prefix="harbor-persona-dl-") as directory:
            archive = Path(directory) / "download.tar.gz"
            try:
                await self._copy_stage_to_local(stage, archive)
            finally:
                await self._remove_stage(stage)
            await asyncio.to_thread(_extract_tar, archive, Path(target_dir))
        return True

    async def _stage_encoded_file(self, source: Path, *, kind: str) -> str:
        prefix = self._new_stage(kind)
        wrote_chunk = False
        with source.open("rb") as file:
            index = 0
            while chunk := await asyncio.to_thread(file.read, _UPLOAD_CHUNK_BYTES):
                encoded = base64.b64encode(chunk).decode("ascii")
                await self._cua.write_text(f"{prefix}.{index:05d}", encoded)
                wrote_chunk = True
                index += 1
        if not wrote_chunk:
            await self._cua.write_text(f"{prefix}.00000", "")
        return prefix

    async def _pipe_encoded_stage(
        self, prefix: str, persona_command: str, *, timeout_sec: float
    ) -> None:
        command = (
            "set -euo pipefail; "
            f"cat {shlex.quote(prefix)}.* | base64 -d | "
            f"{{ {self._as_persona(persona_command)}; }}"
        )
        result = await self._run_control(command, timeout_sec=timeout_sec)
        if result.return_code != 0:
            raise RuntimeError(
                f"persona upload failed (rc={result.return_code}): "
                f"{(result.stderr or result.stdout or '')[-500:]}"
            )

    async def _stage_persona_output(
        self,
        persona_command: str,
        *,
        kind: str,
        timeout_sec: float,
        missing_return_code: int | None = None,
    ) -> str | None:
        stage = self._new_stage(kind)
        command = (
            "set -eu; umask 077; "
            f"{{ {self._as_persona(persona_command)}; }} > {shlex.quote(stage)}"
        )
        result = await self._run_control(command, timeout_sec=timeout_sec)
        if (
            missing_return_code is not None
            and result.return_code == missing_return_code
        ):
            await self._remove_stage(stage)
            return None
        if result.return_code != 0:
            await self._remove_stage(stage)
            raise RuntimeError(
                f"persona download staging failed (rc={result.return_code}): "
                f"{(result.stderr or result.stdout or '')[-500:]}"
            )
        return stage

    async def _copy_stage_to_local(self, stage: str, target: Path) -> None:
        await asyncio.to_thread(_prepare_local_file, target)
        offset = 0
        while True:
            chunk = await self._cua.read_bytes(
                stage, offset=offset, length=_DOWNLOAD_CHUNK_BYTES
            )
            if chunk:
                await asyncio.to_thread(_append_local_file, target, chunk)
            offset += len(chunk)
            if len(chunk) < _DOWNLOAD_CHUNK_BYTES:
                return

    async def _read_stage(self, stage: str, *, maximum_bytes: int) -> bytes:
        parts: list[bytes] = []
        offset = 0
        while offset < maximum_bytes:
            length = min(_DOWNLOAD_CHUNK_BYTES, maximum_bytes - offset)
            chunk = await self._cua.read_bytes(stage, offset=offset, length=length)
            parts.append(chunk)
            offset += len(chunk)
            if len(chunk) < length:
                break
        return b"".join(parts)

    async def _remove_encoded_stage(self, prefix: str) -> None:
        await self._run_control(f"rm -f {shlex.quote(prefix)}.*", timeout_sec=60)

    async def _remove_stage(self, stage: str) -> None:
        await self._run_control(f"rm -f {shlex.quote(stage)}", timeout_sec=60)

    async def _run_control(self, command: str, *, timeout_sec: float):
        return await self._cua.run_command(
            self._shell.wrap(command), timeout_sec=timeout_sec
        )

    def _as_persona(self, command: str) -> str:
        return self._shell.compose(command, cwd=None, env=None, user=self._persona_user)

    def _new_stage(self, kind: str) -> str:
        return f"{self._staging_root}/{kind}-{uuid.uuid4().hex}"


def _make_tar(source: Path, archive: Path) -> None:
    with tarfile.open(archive, "w:gz") as tar:
        for entry in sorted(source.iterdir(), key=lambda item: item.name):
            tar.add(entry, arcname=entry.name)


def _extract_tar(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(target, filter="data")


def _prepare_local_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


def _append_local_file(path: Path, data: bytes) -> None:
    with path.open("ab") as file:
        file.write(data)
