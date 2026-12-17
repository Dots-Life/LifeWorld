"""Explicit complete-snapshot exports and small auxiliary JSON journals.

A world snapshot is a plain dict (see World.snapshot). We persist it two ways:

1. **JSON** — human-readable, diff-able, good for small worlds and debugging.
2. **SQLite** — an offline export holding the snapshot blob plus the flat
   event log in queryable tables.

The HTTP Engine saves through WorldStateStore, using complete lifecycle cuts
and periodic checkpoints. Neither full export is its live persistence format.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any


def save_json(snapshot: dict[str, Any], path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(
        snapshot,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def load_json(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def initialize_json_lines(path: str | Path) -> None:
    """Create an empty JSONL journal and durably publish its directory entry."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except FileExistsError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    directory_fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def append_json_lines(values: list[dict[str, Any]], path: str | Path) -> None:
    """Durably append compact JSONL rows; the caller owns concurrency."""
    if not isinstance(values, list) or not all(isinstance(row, dict) for row in values):
        raise TypeError("JSONL append requires a list of objects")
    if not values:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existed = target.exists()
    encoded = "".join(
        json.dumps(
            row,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
        + "\n"
        for row in values
    )
    with target.open("a", encoding="utf-8") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    if not existed:
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def load_json_lines(path: str | Path) -> list[dict[str, Any]]:
    """Load one current JSONL journal and reject partial or malformed rows."""
    target = Path(path)
    if not target.exists():
        return []
    contents = target.read_text(encoding="utf-8")
    if not contents:
        return []
    if not contents.endswith("\n"):
        raise ValueError(f"JSONL journal has an unterminated final row: {target}")
    rows: list[dict[str, Any]] = []
    for line_number, raw_line in enumerate(contents[:-1].split("\n"), start=1):
        if not raw_line:
            raise ValueError(
                f"JSONL journal contains an empty row at line {line_number}: {target}"
            )
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"JSONL journal is malformed at line {line_number}: {target}"
            ) from error
        if not isinstance(row, dict):
            raise ValueError(
                f"JSONL journal row {line_number} is not an object: {target}"
            )
        rows.append(row)
    return rows


def save_sqlite(snapshot: dict[str, Any], path: str | Path) -> None:
    """Write a snapshot and its authoritative Kernel event view to SQLite.

    The current snapshot's commit journal is the only accepted event source.
    EventBus.log is a bounded diagnostics view and is never persisted as truth.

    Schema:
        world_snapshot(id, json)      -- single row, the full snapshot blob
        event_log(seq, event_id, type, category, source, at_sec, datetime,
                  causal_chain_id, parent_event_id, payload_json)
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    try:
        kernel_store = snapshot["kernel"]["event_store"]
    except (KeyError, TypeError) as exc:
        raise ValueError(
            "snapshot must contain the current Kernel event store"
        ) from exc
    if (
        not isinstance(kernel_store, dict)
        or set(kernel_store) != {"schema_id", "next_commit_seq", "commits"}
        or kernel_store["schema_id"] != "lifeworld.event-store"
        or not isinstance(kernel_store["commits"], list)
    ):
        raise ValueError("snapshot contains an invalid Kernel event store")
    event_log = [
        event for commit in kernel_store["commits"] for event in commit["events"]
    ]

    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE world_snapshot (id INTEGER PRIMARY KEY, json TEXT)")
        conn.execute(
            "INSERT INTO world_snapshot (id, json) VALUES (0, ?)",
            (json.dumps(snapshot, ensure_ascii=False),),
        )
        conn.execute(
            """CREATE TABLE event_log (
                seq INTEGER PRIMARY KEY, event_id TEXT, type TEXT, category TEXT,
                source TEXT, at_sec INTEGER, datetime TEXT, causal_chain_id TEXT,
                parent_event_id TEXT, payload_json TEXT
            )"""
        )
        conn.executemany(
            """INSERT INTO event_log VALUES (?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    e["seq"],
                    e["event_id"],
                    e["type"],
                    e["category"],
                    e["source"],
                    e["at_sec"],
                    e["datetime"],
                    e["causal_chain_id"],
                    e["parent_event_id"],
                    json.dumps(e["payload"], ensure_ascii=False),
                )
                for e in event_log
            ],
        )
        conn.commit()
    finally:
        conn.close()


def load_sqlite_snapshot(path: str | Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute("SELECT json FROM world_snapshot WHERE id=0").fetchone()
        return json.loads(row[0])
    finally:
        conn.close()
