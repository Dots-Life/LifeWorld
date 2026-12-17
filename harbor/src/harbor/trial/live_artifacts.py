"""Crash-resilient live mirroring for append-only agent artifacts."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harbor.agents.base import LiveArtifact
from harbor.utils.snapshots import append_snapshot as _append_and_sync
from harbor.utils.evidence_executor import evidence_io

_CHUNK_BYTES = 2 * 1024 * 1024
_INTERVAL_SEC = 2.0
_IDLE_INTERVAL_SEC = 10.0
ReadFileRange = Callable[..., Awaitable[bytes]]


async def joined_to_thread(function, *args):
    """Do not retire an artifact owner while its filesystem writer still runs."""
    operation = asyncio.create_task(evidence_io(function, *args))
    cancelled = False
    while not operation.done():
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError:
            cancelled = True
    result = operation.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


def split_complete_jsonl(buffer: bytes) -> tuple[bytes, bytes]:
    """Return newline-complete JSONL bytes and an uncommitted trailing record."""
    boundary = buffer.rfind(b"\n")
    if boundary < 0:
        return b"", buffer
    return buffer[: boundary + 1], buffer[boundary + 1 :]


def _write_partial(path: Path, data: bytes) -> None:
    partial = path.with_name(f".{path.name}.partial")
    partial.write_bytes(data)


def _observed_time_records(
    *, first_line: int, line_count: int, observed_at: datetime
) -> bytes:
    timestamp = observed_at.isoformat().replace("+00:00", "Z")
    return b"".join(
        json.dumps(
            {"line": line, "observed_at": timestamp},
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
        for line in range(first_line, first_line + line_count)
    )


class LiveArtifactMirror:
    """Incrementally mirror remote files without publishing partial JSONL records."""

    def __init__(
        self,
        *,
        artifacts: tuple[LiveArtifact, ...],
        reader: ReadFileRange | None,
        root: Path,
        logger: logging.Logger,
        retry_read_errors: bool = True,
    ):
        self._artifacts = artifacts
        self._reader = reader
        self._root = root.resolve()
        self._logger = logger
        self._retry_read_errors = retry_read_errors
        self._states: dict[LiveArtifact, dict[str, Any]] = {}
        # Monotonic count of mirrored bytes; a drain that still moves this is
        # slow, not stuck, and its owner may extend an idle deadline.
        self.progress = 0
        for artifact in artifacts:
            destination = (self._root / artifact.local_name).resolve()
            try:
                destination.relative_to(self._root)
            except ValueError as error:
                raise ValueError(
                    f"live artifact destination escapes agent logs: {artifact.local_name}"
                ) from error
            timing_destination = None
            if artifact.observed_times_local_name is not None:
                if not artifact.jsonl:
                    raise ValueError(
                        "observed artifact timestamps require a JSONL artifact"
                    )
                timing_destination = (
                    self._root / artifact.observed_times_local_name
                ).resolve()
                try:
                    timing_destination.relative_to(self._root)
                except ValueError as error:
                    raise ValueError(
                        "live artifact timing destination escapes agent logs: "
                        f"{artifact.observed_times_local_name}"
                    ) from error
            self._states[artifact] = {
                "offset": 0,
                "pending": b"",
                "destination": destination,
                "timing_destination": timing_destination,
                "next_line": 1,
            }

    async def run(self, stop_event: asyncio.Event) -> None:
        if not self._artifacts or not callable(self._reader):
            return

        interval = _INTERVAL_SEC
        while not stop_event.is_set():
            changed = await self._poll(max_chunks=4)
            interval = (
                _INTERVAL_SEC if changed else min(_IDLE_INTERVAL_SEC, interval * 2)
            )
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue

        while True:
            before = tuple(state["offset"] for state in self._states.values())
            await self._poll(max_chunks=None, final=True)
            if before == tuple(state["offset"] for state in self._states.values()):
                break
        await self._finalize()

    async def _poll(self, *, max_chunks: int | None, final: bool = False) -> bool:
        assert self._reader is not None
        changed = False
        for artifact, state in self._states.items():
            chunks = 0
            while max_chunks is None or chunks < max_chunks:
                chunks += 1
                try:
                    chunk = await self._reader(
                        artifact.remote_path,
                        offset=state["offset"],
                        length=_CHUNK_BYTES,
                    )
                except Exception as error:  # noqa: BLE001
                    if not self._retry_read_errors:
                        raise
                    if final:
                        raise RuntimeError(
                            f"Final live artifact read failed: {artifact.remote_path}"
                        ) from error
                    self._logger.debug(
                        "Live artifact %s is not readable yet: %s",
                        artifact.remote_path,
                        error,
                    )
                    break
                if not chunk:
                    break
                changed = True
                state["offset"] += len(chunk)
                self.progress += len(chunk)
                if artifact.jsonl:
                    complete, pending = split_complete_jsonl(state["pending"] + chunk)
                    state["pending"] = pending
                else:
                    complete = chunk
                if complete:
                    observed_at = datetime.now(UTC)
                    await joined_to_thread(
                        _append_and_sync, state["destination"], complete
                    )
                    self.progress += 1
                    await self._append_observed_times(
                        state, complete, observed_at=observed_at
                    )
                if len(chunk) < _CHUNK_BYTES:
                    break
        return changed

    async def _finalize(self) -> None:
        for artifact, state in self._states.items():
            pending = state["pending"]
            if not pending:
                continue
            if artifact.jsonl:
                try:
                    json.loads(pending.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    await joined_to_thread(
                        _write_partial, state["destination"], pending
                    )
                    continue
                pending += b"\n"
            await joined_to_thread(_append_and_sync, state["destination"], pending)
            await self._append_observed_times(
                state, pending, observed_at=datetime.now(UTC)
            )

    async def _append_observed_times(
        self, state: dict[str, Any], data: bytes, *, observed_at: datetime
    ) -> None:
        destination = state["timing_destination"]
        if destination is None:
            return
        line_count = data.count(b"\n")
        if line_count == 0:
            return
        records = _observed_time_records(
            first_line=state["next_line"],
            line_count=line_count,
            observed_at=observed_at,
        )
        state["next_line"] += line_count
        await joined_to_thread(_append_and_sync, destination, records)
