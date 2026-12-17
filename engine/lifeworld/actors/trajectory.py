"""Durable, append-only ledger for controller-projected agent observations."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any

from lifeworld.core.storage import (
    append_json_lines,
    initialize_json_lines,
    load_json_lines,
)


class ActorTrajectoryLedger:
    """Own trajectory ordering, durable append, and external-id deduplication."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._path: Path | None = None
        self._events: list[dict[str, Any]] = []
        self._external_ids: set[str] = set()
        self._external_fingerprints: dict[str, str] = {}
        self._sequence = 0

    @staticmethod
    def validate_observation(value):
        """The shared CUA observation, stamped at its native World source cut."""
        if type(value) is not dict or set(value) != {
            "external_event_id",
            "observed_at",
            "kind",
            "data",
        }:
            raise ValueError(
                "trajectory event must use the current CUA observation fields"
            )
        for key in ("external_event_id", "observed_at", "kind"):
            text = value[key]
            if type(text) is not str or not text or text.strip() != text:
                raise ValueError(f"trajectory event requires canonical {key}")
        try:
            at = datetime.fromisoformat(value["observed_at"].replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError(
                "trajectory observed_at requires a World timestamp"
            ) from error
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError(
                "trajectory observed_at requires an explicit World timezone"
            )
        if type(value["data"]) is not dict:
            raise ValueError("trajectory data must be an object")
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return deepcopy(value)

    @staticmethod
    def _fingerprint(raw: dict[str, Any], source_id: str) -> str:
        payload = {
            key: value
            for key, value in raw.items()
            if key not in {"sequence", "source_id", "ingested_world_sec"}
        }
        encoded = json.dumps(
            {"source_id": source_id, "event": payload},
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._events)

    @property
    def high_water_sequence(self) -> int:
        with self._lock:
            return self._sequence

    def metadata(self) -> dict[str, int]:
        """Return counts from one ledger cut, including during native ingress."""
        with self._lock:
            return {
                "event_count": len(self._events),
                "high_water_sequence": self._sequence,
            }

    def bind(self, path: str | Path, *, validate_restored=None) -> None:
        """Bind once to the current journal and reconstruct its exact state."""
        journal = Path(path)
        with self._lock:
            if self._path is not None:
                if self._path != journal:
                    raise RuntimeError("actor trajectory ledger is already bound")
                return
            if self._events:
                raise RuntimeError(
                    "cannot bind a non-empty in-memory trajectory ledger"
                )
            initialize_json_lines(journal)
            self._load(journal, validate_restored=validate_restored)
            self._path = journal

    def _load(self, path: Path, *, validate_restored=None) -> None:
        try:
            rows = load_json_lines(path)
        except ValueError as error:
            raise RuntimeError(str(error)) from error
        identifiers, fingerprints = set(), {}
        for expected_sequence, row in enumerate(rows, start=1):
            if type(row) is not dict or set(row) != {
                "external_event_id",
                "observed_at",
                "kind",
                "data",
                "sequence",
                "source_id",
                "ingested_world_sec",
            }:
                raise RuntimeError(
                    "actor trajectory journal does not use the current observation contract"
                )
            sequence = row.get("sequence")
            external_id = row["external_event_id"]
            source_id = row["source_id"]
            ingested_world_sec = row.get("ingested_world_sec")
            if (
                type(sequence) is not int
                or sequence != expected_sequence
                or type(source_id) is not str
                or not source_id
                or source_id.strip() != source_id
                or isinstance(ingested_world_sec, bool)
                or not isinstance(ingested_world_sec, int)
                or ingested_world_sec < 0
            ):
                raise RuntimeError(
                    "actor trajectory journal has invalid server-owned metadata"
                )
            try:
                self.validate_observation(
                    {
                        key: row[key]
                        for key in ("external_event_id", "observed_at", "kind", "data")
                    }
                )
                fingerprint = self._fingerprint(row, source_id)
            except (ValueError, TypeError) as error:
                raise RuntimeError("invalid World-stamped Actor observation") from error
            if external_id in identifiers:
                raise RuntimeError(
                    f"actor trajectory journal repeats external id {external_id!r}"
                )
            identifiers.add(external_id)
            fingerprints[external_id] = fingerprint
        if validate_restored is not None:
            validate_restored(rows)
        self._events = rows
        self._external_ids = identifiers
        self._external_fingerprints = fingerprints
        self._sequence = len(rows)

    def append(
        self,
        events: list[dict[str, Any]],
        *,
        source_id: str,
        ingested_world_sec: int,
    ) -> dict[str, int]:
        if not isinstance(events, list):
            raise TypeError("trajectory events must be a list")
        source = source_id
        if type(source) is not str or not source or source.strip() != source:
            raise ValueError("trajectory source_id is required")
        if (
            isinstance(ingested_world_sec, bool)
            or not isinstance(ingested_world_sec, int)
            or ingested_world_sec < 0
        ):
            raise ValueError("ingested_world_sec must be a non-negative integer")
        with self._lock:
            incoming_ids: set[str] = set()
            accepted_raw: list[tuple[str, str, dict[str, Any]]] = []
            for raw in events:
                if not isinstance(raw, dict):
                    raise TypeError("trajectory event must be an object")
                forbidden = {
                    "sequence",
                    "source_id",
                    "ingested_world_sec",
                } & set(raw)
                if forbidden:
                    raise ValueError(
                        "trajectory event contains server-owned fields: "
                        + ", ".join(sorted(forbidden))
                    )
                raw = self.validate_observation(raw)
                external_id = str(raw.get("external_event_id") or "").strip()
                if not external_id:
                    raise ValueError("trajectory event requires external_event_id")
                if external_id in incoming_ids:
                    raise ValueError(
                        f"trajectory request repeats external id {external_id!r}"
                    )
                incoming_ids.add(external_id)
                fingerprint = self._fingerprint(raw, source)
                if external_id in self._external_ids:
                    if self._external_fingerprints[external_id] != fingerprint:
                        raise ValueError(
                            f"trajectory external id {external_id!r} conflicts "
                            "with the durable event"
                        )
                    continue
                accepted_raw.append((external_id, fingerprint, deepcopy(raw)))

            rows = []
            for offset, (external_id, _fingerprint, raw) in enumerate(
                accepted_raw, start=1
            ):
                rows.append(
                    {
                        **raw,
                        "sequence": self._sequence + offset,
                        "external_event_id": external_id,
                        "source_id": source,
                        "ingested_world_sec": ingested_world_sec,
                    }
                )
            if rows and self._path is None:
                raise RuntimeError("actor trajectory ledger is not bound")
            if rows:
                append_json_lines(rows, self._path)
            for row, (_, fingerprint, _) in zip(rows, accepted_raw, strict=True):
                self._events.append(row)
                self._external_ids.add(row["external_event_id"])
                self._external_fingerprints[row["external_event_id"]] = fingerprint
            self._sequence += len(rows)
            return {
                "accepted": len(rows),
                "high_water_sequence": self._sequence,
            }

    def all_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self._events)

    def bounded_context(
        self, *, event_limit: int, character_limit: int
    ) -> dict[str, Any]:
        """Return a bounded suffix plus an auditable digest of omitted history."""
        with self._lock:
            selected: list[dict[str, Any]] = []
            selected_chars = 2
            for row in reversed(self._events):
                encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                added_chars = len(encoded) + (1 if selected else 0)
                if (
                    len(selected) >= event_limit
                    or selected_chars + added_chars > character_limit
                ):
                    break
                selected.append(deepcopy(row))
                selected_chars += added_chars
            selected.reverse()
            omitted_count = len(self._events) - len(selected)
            omitted_digest = ""
            if omitted_count:
                digest = hashlib.sha256()
                for row in self._events[:omitted_count]:
                    digest.update(
                        json.dumps(
                            row,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    )
                    digest.update(b"\n")
                omitted_digest = digest.hexdigest()
            return {
                "events": selected,
                "event_count": len(self._events),
                "included_count": len(selected),
                "omitted_prefix_count": omitted_count,
                "omitted_prefix_sha256": omitted_digest,
                "high_water_sequence": self._sequence,
            }
