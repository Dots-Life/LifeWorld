"""Crash-safe ordered complete lifecycle cuts and bounded World checkpoints.

The HTTP runtime saves all owners after settlement and before acknowledging a
save. Exactly one current record contract is supported; malformed or incomplete
storage fails closed before a World is exposed.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import RLock
from typing import Any, Final

from .state_cut import (
    WORLD_STATE_CUT_KIND,
    WORLD_STATE_DELTA_KIND,
    validate_state_cut,
    validate_state_delta,
)


JOURNAL_RECORD_SCHEMA: Final = "lifeworld.durability-record"
RECORD_COMMIT_SCHEMA: Final = "lifeworld.durability-record-commit"
CHECKPOINT_SCHEMA: Final = "lifeworld.world-checkpoint"
GENESIS_DIGEST: Final = hashlib.sha256(
    b"lifeworld.world-durability.genesis"
).hexdigest()

_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_TRANSACTION_PATTERN = re.compile(r"^transaction-(?P<sequence>[0-9]{20})$")
_SEALED_SEGMENT_PATTERN = re.compile(
    r"^(?P<first>[0-9]{20})-(?P<last>[0-9]{20})-"
    r"(?P<digest>[0-9a-f]{64})\.segment$"
)
_OPEN_SEGMENT_PATTERN = re.compile(r"^(?P<first>[0-9]{20})\.open$")
_CHECKPOINT_TEMP_PATTERN = re.compile(r"^\.checkpoint\..+\.tmp$")


class DurabilityFormatError(RuntimeError):
    """The current durability store cannot be proven complete and ordered."""


class DurabilityAccessError(RuntimeError):
    """The durability owner cannot safely access its current store."""


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant is forbidden: {value}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _decode_json(raw: bytes, *, source: Path) -> dict[str, Any]:
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise DurabilityFormatError(f"malformed durability JSON: {source}") from error
    if not isinstance(value, dict):
        raise DurabilityFormatError(f"durability JSON is not an object: {source}")
    return value


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise TypeError("durability value must be finite JSON") from error


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _require_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DurabilityFormatError(f"{field_name} must be a non-negative integer")
    return value


def _require_digest(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or _DIGEST_PATTERN.fullmatch(value) is None:
        raise DurabilityFormatError(f"{field_name} must be a lowercase SHA-256 digest")
    return value


def _require_directory(path: Path, field_name: str) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise DurabilityAccessError(f"cannot inspect {field_name}: {path}") from error
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        raise DurabilityFormatError(f"{field_name} is not a real directory: {path}")


def _directory_entries(path: Path, field_name: str) -> tuple[Path, ...]:
    _require_directory(path, field_name)
    try:
        return tuple(path.iterdir())
    except OSError as error:
        raise DurabilityAccessError(f"cannot enumerate {field_name}: {path}") from error


def _require_regular_file(path: Path, field_name: str) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise DurabilityAccessError(f"cannot inspect {field_name}: {path}") from error
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise DurabilityFormatError(f"{field_name} is not a regular file: {path}")


def _read_regular_file(path: Path, field_name: str) -> bytes:
    _require_regular_file(path, field_name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise DurabilityFormatError(
                    f"{field_name} changed type while opening: {path}"
                )
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        finally:
            os.close(descriptor)
    except DurabilityFormatError:
        raise
    except OSError as error:
        raise DurabilityAccessError(f"cannot read {field_name}: {path}") from error


def _write_all(descriptor: int, value: bytes) -> None:
    remaining = memoryview(value)
    while remaining:
        written = os.write(descriptor, remaining)
        if written <= 0:
            raise OSError("durability append made no progress")
        remaining = remaining[written:]


def _fsync_directory(path: Path) -> None:
    _require_directory(path, "durability directory")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as error:
        raise DurabilityAccessError(
            f"cannot fsync durability directory: {path}"
        ) from error


def _normalized_payload(payload, *, world_sec, kind):
    try:
        validator = (
            validate_state_delta
            if kind == WORLD_STATE_DELTA_KIND
            else validate_state_cut
        )
        validator(payload, world_sec=world_sec)
    except (ValueError, TypeError) as error:
        raise DurabilityFormatError(str(error)) from error
    # Canonical JSON is also the detached representation. These cuts can hold
    # days of new commits; do not traverse the same tree again in deepcopy.
    return _decode_json(_canonical_json(payload), source=Path("<world-state-cut>"))


@dataclass(frozen=True)
class DurabilityRecord:
    """One globally ordered, hash-chained committed World mutation."""

    sequence: int
    previous_digest: str
    kind: str
    transaction_id: str
    correlation_id: str
    world_sec: int
    payload: dict[str, Any]
    payload_sha256: str
    record_sha256: str

    @classmethod
    def create(
        cls,
        *,
        sequence: int,
        previous_digest: str,
        kind: str,
        correlation_id: str,
        world_sec: int,
        payload: dict[str, Any],
    ) -> DurabilityRecord:
        _require_non_negative_int(sequence, "record.sequence")
        _require_digest(previous_digest, "record.previous_digest")
        if kind not in {WORLD_STATE_CUT_KIND, WORLD_STATE_DELTA_KIND}:
            raise ValueError(f"unsupported durability record kind: {kind!r}")
        if not isinstance(correlation_id, str) or not correlation_id.strip():
            raise ValueError("durability correlation_id must be a non-empty string")
        transaction_id = f"transaction-{sequence:020d}"
        _require_non_negative_int(world_sec, "record.world_sec")
        if not isinstance(payload, dict):
            raise TypeError("durability payload must be an object")
        normalized_payload = _normalized_payload(
            payload, world_sec=world_sec, kind=kind
        )
        payload_sha256 = _sha256(_canonical_json(normalized_payload))
        body = {
            "schema_id": JOURNAL_RECORD_SCHEMA,
            "sequence": sequence,
            "previous_digest": previous_digest,
            "kind": kind,
            "transaction_id": transaction_id,
            "correlation_id": correlation_id,
            "world_sec": world_sec,
            "payload": normalized_payload,
            "payload_sha256": payload_sha256,
        }
        return cls(
            sequence=sequence,
            previous_digest=previous_digest,
            kind=kind,
            transaction_id=transaction_id,
            correlation_id=correlation_id,
            world_sec=world_sec,
            payload=normalized_payload,
            payload_sha256=payload_sha256,
            record_sha256=_sha256(_canonical_json(body)),
        )

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> DurabilityRecord:
        expected_fields = {
            "schema_id",
            "sequence",
            "previous_digest",
            "kind",
            "transaction_id",
            "correlation_id",
            "world_sec",
            "payload",
            "payload_sha256",
            "record_sha256",
        }
        if not isinstance(value, dict) or set(value) != expected_fields:
            raise DurabilityFormatError("invalid durability record fields")
        if value["schema_id"] != JOURNAL_RECORD_SCHEMA:
            raise DurabilityFormatError("unsupported durability record schema")
        sequence = _require_non_negative_int(value["sequence"], "record.sequence")
        previous_digest = _require_digest(
            value["previous_digest"], "record.previous_digest"
        )
        kind = value["kind"]
        if kind not in {WORLD_STATE_CUT_KIND, WORLD_STATE_DELTA_KIND}:
            raise DurabilityFormatError(f"unsupported durability record kind: {kind!r}")
        transaction_id = value["transaction_id"]
        transaction_match = (
            _TRANSACTION_PATTERN.fullmatch(transaction_id)
            if isinstance(transaction_id, str)
            else None
        )
        if (
            transaction_match is None
            or int(transaction_match.group("sequence")) != sequence
        ):
            raise DurabilityFormatError(
                "record.transaction_id must be uniquely derived from record.sequence"
            )
        correlation_id = value["correlation_id"]
        if not isinstance(correlation_id, str) or not correlation_id.strip():
            raise DurabilityFormatError(
                "record.correlation_id must be a non-empty string"
            )
        world_sec = _require_non_negative_int(value["world_sec"], "record.world_sec")
        payload = value["payload"]
        if not isinstance(payload, dict):
            raise DurabilityFormatError("record.payload must be an object")
        payload = _normalized_payload(payload, world_sec=world_sec, kind=kind)
        payload_sha256 = _require_digest(
            value["payload_sha256"], "record.payload_sha256"
        )
        if payload_sha256 != _sha256(_canonical_json(payload)):
            raise DurabilityFormatError("durability payload checksum mismatch")
        record_sha256 = _require_digest(value["record_sha256"], "record.record_sha256")
        body = {key: value[key] for key in value if key != "record_sha256"}
        if record_sha256 != _sha256(_canonical_json(body)):
            raise DurabilityFormatError("durability record checksum mismatch")
        return cls(
            sequence=sequence,
            previous_digest=previous_digest,
            kind=kind,
            transaction_id=transaction_id,
            correlation_id=correlation_id,
            world_sec=world_sec,
            payload=deepcopy(payload),
            payload_sha256=payload_sha256,
            record_sha256=record_sha256,
        )

    def as_dict(self) -> dict[str, Any]:
        return deepcopy(self._json_fields())

    def _json_fields(self) -> dict[str, Any]:
        """Borrowed fields for synchronous encoding inside the journal owner."""
        return {
            "schema_id": JOURNAL_RECORD_SCHEMA,
            "sequence": self.sequence,
            "previous_digest": self.previous_digest,
            "kind": self.kind,
            "transaction_id": self.transaction_id,
            "correlation_id": self.correlation_id,
            "world_sec": self.world_sec,
            "payload": self.payload,
            "payload_sha256": self.payload_sha256,
            "record_sha256": self.record_sha256,
        }


@dataclass(frozen=True)
class WorldCheckpoint:
    """A bounded canonical state cut anchored to one journal digest."""

    journal_sequence: int
    journal_digest: str
    journal_world_sec: int
    state: dict[str, Any]
    state_sha256: str

    @classmethod
    def create(
        cls,
        *,
        journal_sequence: int,
        journal_digest: str,
        journal_world_sec: int,
        state: dict[str, Any],
    ) -> WorldCheckpoint:
        if (
            isinstance(journal_sequence, bool)
            or not isinstance(journal_sequence, int)
            or journal_sequence < -1
        ):
            raise ValueError("checkpoint journal_sequence must be at least -1")
        _require_digest(journal_digest, "checkpoint.journal_digest")
        _require_non_negative_int(journal_world_sec, "checkpoint.journal_world_sec")
        if not isinstance(state, dict):
            raise TypeError("checkpoint state must be an object")
        normalized_state = _decode_json(
            _canonical_json(state), source=Path("<checkpoint-state>")
        )
        return cls(
            journal_sequence=journal_sequence,
            journal_digest=journal_digest,
            journal_world_sec=journal_world_sec,
            state=normalized_state,
            state_sha256=_sha256(_canonical_json(normalized_state)),
        )

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> WorldCheckpoint:
        expected_fields = {
            "schema_id",
            "journal_sequence",
            "journal_digest",
            "journal_world_sec",
            "state",
            "state_sha256",
        }
        if not isinstance(value, dict) or set(value) != expected_fields:
            raise DurabilityFormatError("invalid World checkpoint fields")
        if value["schema_id"] != CHECKPOINT_SCHEMA:
            raise DurabilityFormatError("unsupported World checkpoint schema")
        sequence = value["journal_sequence"]
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < -1:
            raise DurabilityFormatError(
                "checkpoint journal_sequence must be at least -1"
            )
        digest = _require_digest(value["journal_digest"], "checkpoint.journal_digest")
        journal_world_sec = _require_non_negative_int(
            value["journal_world_sec"], "checkpoint.journal_world_sec"
        )
        state = value["state"]
        if not isinstance(state, dict):
            raise DurabilityFormatError("checkpoint state must be an object")
        state_sha256 = _require_digest(value["state_sha256"], "checkpoint.state_sha256")
        if state_sha256 != _sha256(_canonical_json(state)):
            raise DurabilityFormatError("World checkpoint state checksum mismatch")
        if sequence == -1 and digest != GENESIS_DIGEST:
            raise DurabilityFormatError(
                "empty World checkpoint must use the journal genesis digest"
            )
        return cls(
            sequence,
            digest,
            journal_world_sec,
            deepcopy(state),
            state_sha256,
        )

    def as_dict(self) -> dict[str, Any]:
        return deepcopy(self._json_fields())

    def _json_fields(self) -> dict[str, Any]:
        return {
            "schema_id": CHECKPOINT_SCHEMA,
            "journal_sequence": self.journal_sequence,
            "journal_digest": self.journal_digest,
            "journal_world_sec": self.journal_world_sec,
            "state": self.state,
            "state_sha256": self.state_sha256,
        }


@dataclass(frozen=True)
class DurabilityRecovery:
    checkpoint: WorldCheckpoint
    tail: tuple[DurabilityRecord, ...]
    head_sequence: int
    head_digest: str
    head_world_sec: int


@dataclass(frozen=True)
class _Segment:
    path: Path
    first_sequence: int
    last_sequence: int | None
    file_digest: str | None
    is_open: bool


class WorldDurabilityJournal:
    """Exclusive file-backed writer for the current World durability format."""

    checkpoint_filename = "checkpoint.json"
    journal_directory = "journal"
    lock_filename = "writer.lock"

    def __init__(
        self,
        root: Path,
        *,
        segment_max_bytes: int,
        record_max_bytes: int,
        checkpoint_max_bytes: int,
    ) -> None:
        limits = {
            "segment_max_bytes": segment_max_bytes,
            "record_max_bytes": record_max_bytes,
            "checkpoint_max_bytes": checkpoint_max_bytes,
        }
        for name, value in limits.items():
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if value < 1024:
                raise ValueError(f"{name} must be at least 1024")
        if record_max_bytes > segment_max_bytes:
            raise ValueError("record_max_bytes cannot exceed segment_max_bytes")
        self.root = root
        self.journal_path = root / self.journal_directory
        self.checkpoint_path = root / self.checkpoint_filename
        self.segment_max_bytes = segment_max_bytes
        self.record_max_bytes = record_max_bytes
        self.checkpoint_max_bytes = checkpoint_max_bytes
        self._lock = RLock()
        self._lock_descriptor: int | None = None
        self._checkpoint_sequence: int | None = None
        self._head_sequence = -1
        self._head_digest = GENESIS_DIGEST
        self._head_world_sec = 0
        self._open_segment: _Segment | None = None
        self._segment_digest = hashlib.sha256()
        self._faulted = False
        self.bytes_written = 0

    @classmethod
    def create(
        cls,
        root: str | Path,
        *,
        initial_state: dict[str, Any],
        initial_world_sec: int,
        segment_max_bytes: int = 4 * 1024 * 1024,
        record_max_bytes: int = 1024 * 1024,
        checkpoint_max_bytes: int = 64 * 1024 * 1024,
    ) -> WorldDurabilityJournal:
        path = Path(root)
        try:
            path_mode = path.lstat().st_mode
        except FileNotFoundError:
            try:
                path.mkdir(parents=True)
            except OSError as error:
                raise DurabilityAccessError(
                    f"cannot create durability store: {path}"
                ) from error
        except OSError as error:
            raise DurabilityAccessError(
                f"cannot inspect durability store: {path}"
            ) from error
        else:
            if stat.S_ISLNK(path_mode) or not stat.S_ISDIR(path_mode):
                raise DurabilityFormatError(
                    f"durability store root is not a real directory: {path}"
                )
            if _directory_entries(path, "durability store root"):
                raise DurabilityFormatError(f"durability store is not empty: {path}")
        _require_directory(path, "durability store root")
        journal_path = path / cls.journal_directory
        try:
            journal_path.mkdir()
        except OSError as error:
            raise DurabilityAccessError(
                f"cannot create durability journal directory: {journal_path}"
            ) from error
        _fsync_directory(path)
        store = cls(
            path,
            segment_max_bytes=segment_max_bytes,
            record_max_bytes=record_max_bytes,
            checkpoint_max_bytes=checkpoint_max_bytes,
        )
        try:
            store._acquire_writer_lock()
            checkpoint = WorldCheckpoint.create(
                journal_sequence=-1,
                journal_digest=GENESIS_DIGEST,
                journal_world_sec=initial_world_sec,
                state=initial_state,
            )
            store._publish_checkpoint(checkpoint)
            store._checkpoint_sequence = checkpoint.journal_sequence
            store._head_world_sec = initial_world_sec
            return store
        except Exception:
            store.close()
            raise

    @classmethod
    def open(
        cls,
        root: str | Path,
        *,
        segment_max_bytes: int = 4 * 1024 * 1024,
        record_max_bytes: int = 1024 * 1024,
        checkpoint_max_bytes: int = 64 * 1024 * 1024,
    ) -> WorldDurabilityJournal:
        path = Path(root)
        _require_directory(path, "durability store root")
        store = cls(
            path,
            segment_max_bytes=segment_max_bytes,
            record_max_bytes=record_max_bytes,
            checkpoint_max_bytes=checkpoint_max_bytes,
        )
        try:
            store._acquire_writer_lock()
            store._remove_abandoned_checkpoint_temps()
            store._validate_root_entries()
            recovery = store._load_recovery()
            store._checkpoint_sequence = recovery.checkpoint.journal_sequence
            store._head_sequence = recovery.head_sequence
            store._head_digest = recovery.head_digest
            store._head_world_sec = recovery.head_world_sec
            store._open_segment = store._find_open_segment()
            if store._open_segment is not None:
                store._segment_digest = hashlib.sha256(
                    _read_regular_file(
                        store._open_segment.path, "durability open segment"
                    )
                )
            return store
        except Exception:
            store.close()
            raise

    def _acquire_writer_lock(self) -> None:
        lock_path = self.root / self.lock_filename
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor: int | None = None
        try:
            descriptor = os.open(lock_path, flags, 0o600)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise DurabilityFormatError(
                    f"durability writer lock is not a regular file: {lock_path}"
                )
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            if descriptor is not None:
                os.close(descriptor)
            raise DurabilityAccessError(
                f"durability store already has a writer: {self.root}"
            ) from error
        except DurabilityFormatError:
            if descriptor is not None:
                os.close(descriptor)
            raise
        except OSError as error:
            if descriptor is not None:
                os.close(descriptor)
            raise DurabilityAccessError(
                f"cannot acquire durability writer lock: {lock_path}"
            ) from error
        self._lock_descriptor = descriptor

    def close(self) -> None:
        with self._lock:
            descriptor = self._lock_descriptor
            self._lock_descriptor = None
            if descriptor is None:
                return
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def __enter__(self) -> WorldDurabilityJournal:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    @property
    def head_sequence(self) -> int:
        return self._head_sequence

    @property
    def checkpoint_sequence(self) -> int:
        self._require_open_healthy()
        assert self._checkpoint_sequence is not None
        return self._checkpoint_sequence

    @property
    def head_digest(self) -> str:
        return self._head_digest

    @property
    def head_world_sec(self) -> int:
        return self._head_world_sec

    def recovery(self) -> DurabilityRecovery:
        with self._lock:
            self._require_open_healthy()
            # Recovery/export is infrequent. Do not retain a second in-memory
            # copy of all World history and every previous owner cut while live.
            recovered = self._load_recovery()
            if (
                recovered.head_sequence,
                recovered.head_digest,
                recovered.head_world_sec,
            ) != (self._head_sequence, self._head_digest, self._head_world_sec):
                self._faulted = True
                raise DurabilityFormatError(
                    "durability files changed under the active writer"
                )
            return recovered

    def append(
        self,
        *,
        kind: str,
        correlation_id: str,
        world_sec: int,
        payload: dict[str, Any],
    ) -> DurabilityRecord:
        with self._lock:
            self._require_open_healthy()
            if (
                kind == WORLD_STATE_DELTA_KIND
                and payload.get("base_sequence") != self._head_sequence
            ):
                raise DurabilityFormatError(
                    "World state delta does not own the preceding durable cut"
                )
            if world_sec < self._head_world_sec:
                raise ValueError(
                    "durability record world_sec cannot move backwards: "
                    f"head={self._head_world_sec}, record={world_sec}"
                )
            record = DurabilityRecord.create(
                sequence=self._head_sequence + 1,
                previous_digest=self._head_digest,
                kind=kind,
                correlation_id=correlation_id,
                world_sec=world_sec,
                payload=payload,
            )
            frame = self._record_frame(record)
            if len(frame) > self.record_max_bytes:
                raise ValueError(
                    "durability record exceeds record_max_bytes: "
                    f"{len(frame)} > {self.record_max_bytes}"
                )
            try:
                self._append_record(record, frame)
            except (DurabilityFormatError, DurabilityAccessError):
                self._faulted = True
                raise
            except OSError as error:
                self._faulted = True
                raise DurabilityAccessError(
                    "durability append outcome requires recovery before reuse"
                ) from error
            self.bytes_written += len(frame)
            self._head_sequence = record.sequence
            self._head_digest = record.record_sha256
            self._head_world_sec = record.world_sec
            # No in-memory journal retains this record. Ownership passes to the
            # caller; modifying it cannot change the fsynced source of truth.
            return record

    def write_checkpoint(self, state: dict[str, Any]) -> WorldCheckpoint:
        """Atomically publish a canonical state cut at the current journal head."""
        with self._lock:
            self._require_open_healthy()
            self._seal_open_segment()
            checkpoint = WorldCheckpoint.create(
                journal_sequence=self._head_sequence,
                journal_digest=self._head_digest,
                journal_world_sec=self._head_world_sec,
                state=state,
            )
            self._publish_checkpoint(checkpoint)
            self._checkpoint_sequence = checkpoint.journal_sequence
            self._prune_checkpointed_segments(checkpoint.journal_sequence)
            return checkpoint

    def _require_open_healthy(self) -> None:
        if self._checkpoint_sequence is None or self._lock_descriptor is None:
            raise RuntimeError("durability store is not open")
        if self._faulted:
            raise DurabilityAccessError(
                "durability store is faulted and must be closed and reopened"
            )

    @staticmethod
    def _record_frame(record: DurabilityRecord) -> bytes:
        committed = {
            "schema_id": RECORD_COMMIT_SCHEMA,
            "record_sha256": record.record_sha256,
        }
        return (
            _canonical_json(record._json_fields())
            + b"\n"
            + _canonical_json(committed)
            + b"\n"
        )

    def _append_record(self, record: DurabilityRecord, frame: bytes) -> None:
        expected_first = self._head_sequence + 1
        segment = self._open_segment
        if segment is not None:
            current_size = self._regular_file_size(
                segment.path, "durability open segment"
            )
            if current_size and current_size + len(frame) > self.segment_max_bytes:
                self._seal_open_segment()
                segment = None
        if segment is None:
            path = self.journal_path / f"{expected_first:020d}.open"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(path, flags, 0o600)
            except FileExistsError as error:
                raise DurabilityFormatError(
                    f"unexpected durability open segment: {path}"
                ) from error
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise DurabilityFormatError(
                        f"durability open segment is not regular: {path}"
                    )
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            _fsync_directory(self.journal_path)
            segment = _Segment(path, expected_first, None, None, True)
            self._open_segment = segment
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(segment.path, flags)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise DurabilityFormatError(
                    f"durability open segment is not regular: {segment.path}"
                )
            _write_all(descriptor, frame)
            os.fsync(descriptor)
            self._segment_digest.update(frame)
        finally:
            os.close(descriptor)

    @staticmethod
    def _regular_file_size(path: Path, field_name: str) -> int:
        _require_regular_file(path, field_name)
        try:
            return path.lstat().st_size
        except OSError as error:
            raise DurabilityAccessError(
                f"cannot inspect {field_name} size: {path}"
            ) from error

    def _prune_checkpointed_segments(self, through_sequence: int) -> None:
        removed = False
        for segment in self._segments():
            if (
                not segment.is_open
                and segment.last_sequence is not None
                and segment.last_sequence <= through_sequence
            ):
                segment.path.unlink()
                removed = True
        if removed:
            _fsync_directory(self.journal_path)

    def _seal_open_segment(self) -> None:
        segment = self._open_segment
        if segment is None:
            return
        contents = _read_regular_file(segment.path, "durability open segment")
        if not contents:
            return
        # The exclusive writer validated and fsynced each appended frame.
        # Check the actual bytes against that running digest, without decoding
        # every historical payload again merely to rotate a segment.
        digest = _sha256(contents)
        if digest != self._segment_digest.hexdigest():
            self._faulted = True
            raise DurabilityFormatError(
                "durability open segment changed under the writer"
            )
        last_sequence = self._head_sequence
        if last_sequence < segment.first_sequence:
            raise DurabilityFormatError("durability segment has no acknowledged head")
        sealed_path = self.journal_path / (
            f"{segment.first_sequence:020d}-{last_sequence:020d}-{digest}.segment"
        )
        try:
            sealed_path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise DurabilityFormatError(
                f"sealed durability segment already exists: {sealed_path}"
            )
        os.rename(segment.path, sealed_path)
        _fsync_directory(self.journal_path)
        self._open_segment = None
        self._segment_digest = hashlib.sha256()

    def _publish_checkpoint(self, checkpoint: WorldCheckpoint) -> None:
        encoded = _canonical_json(checkpoint._json_fields())
        if len(encoded) > self.checkpoint_max_bytes:
            raise ValueError(
                "World checkpoint exceeds checkpoint_max_bytes: "
                f"{len(encoded)} > {self.checkpoint_max_bytes}"
            )
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.root,
                prefix=".checkpoint.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                _write_all(stream.fileno(), encoded)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                self.checkpoint_path.lstat()
            except FileNotFoundError:
                pass
            else:
                _require_regular_file(self.checkpoint_path, "World checkpoint")
            os.replace(temporary_path, self.checkpoint_path)
            temporary_path = None
            _fsync_directory(self.root)
            self.bytes_written += len(encoded)
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink()
                except FileNotFoundError:
                    pass

    def _remove_abandoned_checkpoint_temps(self) -> None:
        removed = False
        for entry in _directory_entries(self.root, "durability store root"):
            if _CHECKPOINT_TEMP_PATTERN.fullmatch(entry.name):
                _require_regular_file(entry, "abandoned checkpoint temporary")
                entry.unlink()
                removed = True
        if removed:
            _fsync_directory(self.root)

    def _validate_root_entries(self) -> None:
        allowed = {
            self.checkpoint_filename,
            self.journal_directory,
            self.lock_filename,
        }
        actual = {
            entry.name
            for entry in _directory_entries(self.root, "durability store root")
        }
        if actual != allowed:
            raise DurabilityFormatError(
                "durability store contains unsupported root entries: "
                + ", ".join(sorted(actual - allowed))
            )
        _require_regular_file(self.checkpoint_path, "World checkpoint")
        _require_regular_file(self.root / self.lock_filename, "durability writer lock")
        _require_directory(self.journal_path, "durability journal directory")

    def _load_checkpoint(self) -> WorldCheckpoint:
        raw = _read_regular_file(self.checkpoint_path, "World checkpoint")
        if len(raw) > self.checkpoint_max_bytes:
            raise DurabilityFormatError(
                "World checkpoint exceeds configured size bound"
            )
        value = _decode_json(raw, source=self.checkpoint_path)
        if raw != _canonical_json(value):
            raise DurabilityFormatError("World checkpoint is not canonical JSON")
        return WorldCheckpoint.from_mapping(value)

    def _segments(self) -> list[_Segment]:
        segments: list[_Segment] = []
        open_count = 0
        for entry in _directory_entries(
            self.journal_path, "durability journal directory"
        ):
            try:
                mode = entry.lstat().st_mode
            except OSError as error:
                raise DurabilityAccessError(
                    f"cannot inspect durability journal entry: {entry}"
                ) from error
            if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
                raise DurabilityFormatError(
                    f"unsupported durability journal entry: {entry}"
                )
            sealed = _SEALED_SEGMENT_PATTERN.fullmatch(entry.name)
            if sealed is not None:
                first = int(sealed.group("first"))
                last = int(sealed.group("last"))
                if last < first:
                    raise DurabilityFormatError(
                        f"invalid durability segment range: {entry}"
                    )
                segments.append(
                    _Segment(entry, first, last, sealed.group("digest"), False)
                )
                continue
            opened = _OPEN_SEGMENT_PATTERN.fullmatch(entry.name)
            if opened is not None:
                open_count += 1
                segments.append(
                    _Segment(entry, int(opened.group("first")), None, None, True)
                )
                continue
            raise DurabilityFormatError(
                f"unsupported durability journal filename: {entry.name}"
            )
        if open_count > 1:
            raise DurabilityFormatError("durability journal has multiple open segments")
        segments.sort(key=lambda item: (item.first_sequence, item.is_open))
        if any(item.is_open for item in segments[:-1]):
            raise DurabilityFormatError("open durability segment is not the tail")
        return segments

    def _decode_segment_rows(
        self, segment: _Segment, contents: bytes
    ) -> tuple[list[DurabilityRecord], bytes]:
        if not contents:
            if segment.is_open:
                return [], b""
            raise DurabilityFormatError(
                f"sealed durability segment is empty: {segment.path}"
            )
        if not segment.is_open and _sha256(contents) != segment.file_digest:
            raise DurabilityFormatError(
                f"durability segment checksum mismatch: {segment.path}"
            )
        complete_end = contents.rfind(b"\n") + 1
        complete_lines = (
            contents[:complete_end][:-1].split(b"\n") if complete_end else []
        )
        committed_line_count = len(complete_lines) - len(complete_lines) % 2
        committed_contents = b"".join(
            line + b"\n" for line in complete_lines[:committed_line_count]
        )
        if not segment.is_open and committed_contents != contents:
            raise DurabilityFormatError(
                f"sealed durability segment has an incomplete frame: {segment.path}"
            )
        if segment.is_open and committed_contents != contents:
            self._truncate_uncommitted_tail(segment.path, len(committed_contents))

        rows: list[DurabilityRecord] = []
        committed_lines = complete_lines[:committed_line_count]
        for line_offset in range(0, len(committed_lines), 2):
            raw = committed_lines[line_offset]
            marker_raw = committed_lines[line_offset + 1]
            if not raw or not marker_raw:
                raise DurabilityFormatError(
                    f"empty durability frame at line {line_offset + 1}: {segment.path}"
                )
            value = _decode_json(raw, source=segment.path)
            if raw != _canonical_json(value):
                raise DurabilityFormatError(
                    f"non-canonical durability row {line_offset + 1}: {segment.path}"
                )
            record = DurabilityRecord.from_mapping(value)
            marker = _decode_json(marker_raw, source=segment.path)
            if marker_raw != _canonical_json(marker):
                raise DurabilityFormatError(
                    f"non-canonical commit marker at line {line_offset + 2}: {segment.path}"
                )
            if marker != {
                "schema_id": RECORD_COMMIT_SCHEMA,
                "record_sha256": record.record_sha256,
            }:
                raise DurabilityFormatError(
                    f"invalid durability commit marker at line {line_offset + 2}: "
                    f"{segment.path}"
                )
            if len(raw) + len(marker_raw) + 2 > self.record_max_bytes:
                raise DurabilityFormatError(
                    f"durability record exceeds configured size bound: {segment.path}"
                )
            rows.append(record)
        if rows:
            if rows[0].sequence != segment.first_sequence:
                raise DurabilityFormatError(
                    f"durability segment first sequence mismatch: {segment.path}"
                )
            if segment.last_sequence is not None and (
                rows[-1].sequence != segment.last_sequence
            ):
                raise DurabilityFormatError(
                    f"durability segment last sequence mismatch: {segment.path}"
                )
        if len(committed_contents) > self.segment_max_bytes:
            raise DurabilityFormatError(
                f"durability segment exceeds configured size bound: {segment.path}"
            )
        return rows, committed_contents

    def _truncate_uncommitted_tail(self, path: Path, committed_size: int) -> None:
        flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise DurabilityFormatError(
                    f"durability open segment changed type: {path}"
                )
            os.ftruncate(descriptor, committed_size)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _load_recovery(self) -> DurabilityRecovery:
        checkpoint = self._load_checkpoint()
        segments = self._segments()
        records: list[DurabilityRecord] = []
        for segment in segments:
            size = self._regular_file_size(segment.path, "durability journal segment")
            maximum_size = self.segment_max_bytes
            if segment.is_open:
                maximum_size += self.record_max_bytes
            if size > maximum_size:
                raise DurabilityFormatError(
                    "durability journal segment exceeds configured read bound: "
                    f"{segment.path}"
                )
            contents = _read_regular_file(segment.path, "durability journal segment")
            segment_records, _committed = self._decode_segment_rows(segment, contents)
            if (
                not segment.is_open
                and segment.last_sequence is not None
                and segment.last_sequence <= checkpoint.journal_sequence
            ):
                continue
            if segment.first_sequence <= checkpoint.journal_sequence:
                raise DurabilityFormatError(
                    "durability segment crosses the checkpoint boundary"
                )
            records.extend(segment_records)

        expected_sequence = checkpoint.journal_sequence + 1
        previous_digest = checkpoint.journal_digest
        previous_world_sec = checkpoint.journal_world_sec
        for record in records:
            if record.sequence != expected_sequence:
                raise DurabilityFormatError(
                    "non-contiguous durability journal: "
                    f"expected {expected_sequence}, got {record.sequence}"
                )
            if record.previous_digest != previous_digest:
                raise DurabilityFormatError(
                    f"durability hash-chain mismatch at sequence {record.sequence}"
                )
            if record.world_sec < previous_world_sec:
                raise DurabilityFormatError(
                    f"durability world_sec moved backwards at sequence {record.sequence}"
                )
            previous_digest = record.record_sha256
            previous_world_sec = record.world_sec
            expected_sequence += 1

        head_sequence = expected_sequence - 1
        return DurabilityRecovery(
            checkpoint=checkpoint,
            tail=tuple(records),
            head_sequence=head_sequence,
            head_digest=previous_digest,
            head_world_sec=previous_world_sec,
        )

    def _find_open_segment(self) -> _Segment | None:
        segments = [segment for segment in self._segments() if segment.is_open]
        return segments[0] if segments else None
