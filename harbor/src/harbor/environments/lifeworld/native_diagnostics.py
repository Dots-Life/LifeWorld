"""Continuously retain private native host logs without changing guest time.

Each controller archive is exclusive to one run. Sources stay append-only;
verified byte ranges are appended locally, never replaced by a recent tail.
The final receipt is complete only after stable whole-source SHA256 seals.
"""

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Protocol

from .native_client import _complete


LOG_NAMES = ("host", "kernel", "process", "network")
CHUNK_BYTES = 256 * 1024
POLL_SECONDS = 15
POLL_CHUNKS_PER_LOG = 16
ENABLED = re.compile(rb"(?m)^LWTTDIAG [^\r\n]*\bevent=enabled(?: |\r?$)")


def _now():
    return datetime.now(timezone.utc).isoformat()


class DiagnosticArchiveError(RuntimeError):
    pass


class Digest(Protocol):
    def update(self, value: bytes, /) -> None: ...
    def hexdigest(self) -> str: ...


@dataclass
class LogCursor:
    identity: list[int] | None = None
    offset: int = 0
    source_size: int = 0
    present: bool = False
    sealed: bool = False
    digest: Digest = field(default_factory=hashlib.sha256)
    kernel_line: bytes = b""


class NativeDiagnosticArchive:
    def __init__(self, client, directory, *, run_id, logger):
        self.client = client
        self.directory = Path(directory)
        self.run_id, self.logger = run_id, logger
        self.cursors = {name: LogCursor() for name in LOG_NAMES}
        self.kernel_enabled = False
        self.started = time.monotonic()
        self.stop = asyncio.Event()
        self.task = None
        self.lock = asyncio.Lock()
        self.failed_integrity = False
        self.receipt: dict[str, Any] = {
            "run_id": run_id,
            "started_at": _now(),
            "poll_seconds": POLL_SECONDS,
            "chunk_bytes": CHUNK_BYTES,
            "read_timeout_seconds": 20,
            "seal_timeout_seconds": 60,
            "final_drain_timeout_seconds": 180,
            "complete": False,
            "finalized": False,
            "source_closed": False,
            "seal_boundary": "after_guest_close_before_host_daemon_stop",
            "poll_failures": 0,
            "last_error": None,
            "last_success_at": None,
            "kernel_diagnostics_enabled": False,
            "logs": {},
        }

    def _save(self):
        self.receipt.update(
            updated_at=_now(),
            host_elapsed_seconds=time.monotonic() - self.started,
            kernel_diagnostics_enabled=self.kernel_enabled,
            logs={
                name: {
                    "path": name + ".log",
                    "identity": cursor.identity,
                    "present": cursor.present,
                    "bytes": cursor.offset,
                    "observed_source_bytes": cursor.source_size,
                    "sha256": cursor.digest.hexdigest(),
                    "caught_up": cursor.present and cursor.offset == cursor.source_size,
                    "sealed": cursor.sealed,
                }
                for name, cursor in self.cursors.items()
            },
        )
        path = self.directory / "manifest.pending"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(self.receipt, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        path.replace(self.directory / "manifest.json")

    async def _error(self, error):
        async with self.lock:
            await self._record_error(error)

    async def _record_error(self, error):
        """The caller owns lock, including during error manifest writes."""
        self.failed_integrity |= isinstance(error, DiagnosticArchiveError)
        event = {
            "at": _now(),
            "type": type(error).__name__,
            "message": str(error)
            if isinstance(error, DiagnosticArchiveError)
            else "native diagnostic transport failed",
        }
        self.receipt["poll_failures"] += 1
        self.receipt["last_error"] = event

        def write():
            fd = os.open(
                self.directory / "errors.jsonl",
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(fd, "w") as stream:
                stream.write(json.dumps(event) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            self._save()

        await _complete(asyncio.to_thread(write))
        self.logger.warning(
            "Native diagnostic archive is incomplete: %s", event["type"]
        )

    async def start(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        await _complete(asyncio.to_thread(self._save))
        try:
            status = await self.client.status()
            if "native_diagnostic_logs" not in status.get("capabilities", []):
                raise DiagnosticArchiveError(
                    "native bundle lacks private diagnostic logs capability"
                )
            await self.capture()
        except Exception as error:
            if self.receipt["last_error"] is None:
                await self._error(error)
            raise
        self.task = asyncio.create_task(self._run(), name="native-diagnostic-archive")

    async def _read(self, name, *, seal=False):
        cursor = self.cursors[name]
        async with asyncio.timeout(60 if seal else 20):
            value = await self.client.read_diagnostic_log(
                name,
                cursor.offset,
                0 if seal else CHUNK_BYTES,
                cursor.identity,
                seal=seal,
            )
        required = {
            "name",
            "present",
            "identity",
            "size",
            "offset",
            "content_b64",
            "sha256",
            "sealed",
            "complete_sha256",
        }
        if type(value) is not dict or set(value) != required:
            raise DiagnosticArchiveError("invalid native diagnostic range receipt")
        if (
            value["name"] != name
            or value["offset"] != cursor.offset
            or type(value["offset"]) is not int
            or type(value["present"]) is not bool
            or type(value["size"]) is not int
            or value["size"] < 0
            or type(value["sealed"]) is not bool
            or type(value["content_b64"]) is not str
            or len(value["content_b64"]) > (0 if seal else 4 * ((CHUNK_BYTES + 2) // 3))
        ):
            raise DiagnosticArchiveError("native diagnostic cursor changed")
        try:
            data = base64.b64decode(value["content_b64"], validate=True)
        except (ValueError, TypeError) as error:
            raise DiagnosticArchiveError("invalid diagnostic byte encoding") from error
        if (
            len(data) > (0 if seal else CHUNK_BYTES)
            or hashlib.sha256(data).hexdigest() != value["sha256"]
        ):
            raise DiagnosticArchiveError("native diagnostic chunk digest mismatch")
        if not value["present"]:
            if cursor.identity is not None:
                raise DiagnosticArchiveError("native diagnostic source disappeared")
            if (
                value["identity"] is not None
                or value["size"]
                or data
                or value["sealed"]
                or value["complete_sha256"] is not None
            ):
                raise DiagnosticArchiveError("invalid absent diagnostic source")
            return False
        identity = value["identity"]
        if (
            type(identity) is not list
            or len(identity) != 2
            or any(type(x) is not int or x < 0 for x in identity)
        ):
            raise DiagnosticArchiveError("invalid diagnostic source identity")
        if cursor.identity is not None and identity != cursor.identity:
            raise DiagnosticArchiveError("native diagnostic source was replaced")
        if value["size"] < cursor.offset or cursor.offset + len(data) > value["size"]:
            raise DiagnosticArchiveError("native diagnostic source was truncated")
        if not seal and len(data) != min(CHUNK_BYTES, value["size"] - cursor.offset):
            raise DiagnosticArchiveError("native diagnostic range was incomplete")
        cursor.identity, cursor.present, cursor.source_size = (
            identity,
            True,
            value["size"],
        )
        if data or cursor.offset == 0:

            def append():
                fd = os.open(
                    self.directory / (name + ".log"),
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                    0o600,
                )
                with os.fdopen(fd, "wb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size != cursor.offset:
                        raise DiagnosticArchiveError(
                            "local diagnostic archive cursor changed"
                        )
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                cursor.digest.update(data)
                cursor.offset += len(data)
                if name == "kernel" and data:
                    joined = cursor.kernel_line + data
                    self.kernel_enabled |= bool(ENABLED.search(joined))
                    cursor.kernel_line = joined.rsplit(b"\n", 1)[-1][-4096:]

            await _complete(asyncio.to_thread(append))
        if value["sealed"]:
            if (
                not seal
                or cursor.offset != cursor.source_size
                or value["complete_sha256"] != cursor.digest.hexdigest()
            ):
                raise DiagnosticArchiveError(
                    "native diagnostic complete-source digest mismatch"
                )
            cursor.sealed = True
        elif value["complete_sha256"] is not None:
            raise DiagnosticArchiveError(
                "unsealed diagnostic source supplied a complete digest"
            )
        return cursor.offset < cursor.source_size

    async def capture(self, *, require_kernel=False):
        async with self.lock:
            try:
                if self.failed_integrity:
                    raise DiagnosticArchiveError(
                        "diagnostic archive integrity previously failed"
                    )
                for name in LOG_NAMES:
                    for _ in range(POLL_CHUNKS_PER_LOG):
                        if not await self._read(name):
                            break
                if require_kernel and not self.kernel_enabled:
                    raise DiagnosticArchiveError(
                        "native kernel did not enable required wait diagnostics"
                    )
                self.receipt.update(last_error=None, last_success_at=_now())
                await _complete(asyncio.to_thread(self._save))
            except Exception as error:
                await self._record_error(error)
                raise

    async def _run(self):
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(), POLL_SECONDS)
                break
            except TimeoutError:
                pass
            try:
                await self.capture()
            except asyncio.CancelledError:
                raise
            except Exception:
                if self.failed_integrity:
                    break

    async def finish(self, *, source_closed):
        self.stop.set()
        try:
            if self.task is not None:
                try:
                    async with asyncio.timeout(30):
                        await asyncio.shield(self.task)
                except TimeoutError:
                    self.task.cancel()
                    try:
                        await self.task
                    except asyncio.CancelledError:
                        pass
            async with asyncio.timeout(180):
                async with self.lock:
                    if self.failed_integrity:
                        raise DiagnosticArchiveError(
                            "diagnostic archive integrity previously failed"
                        )
                    for name in LOG_NAMES:
                        while True:
                            while await self._read(name):
                                pass
                            await self._read(name, seal=True)
                            cursor = self.cursors[name]
                            if not cursor.present or cursor.sealed:
                                break
                    if (
                        not source_closed
                        or not self.kernel_enabled
                        or not all(c.sealed for c in self.cursors.values())
                    ):
                        raise DiagnosticArchiveError(
                            "native diagnostic source did not close and seal every log"
                        )
                    self.receipt.update(
                        complete=True, last_error=None, last_success_at=_now()
                    )
        except Exception as error:
            await self._error(error)
        finally:
            async with self.lock:
                self.receipt.update(finalized=True, source_closed=source_closed)
                await _complete(asyncio.to_thread(self._save))
        return self.receipt
