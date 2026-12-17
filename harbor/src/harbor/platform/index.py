"""SQLite WAL derived index for the LifeWorld local platform (P-1).

Existing JSON files under ``<state>/platform/experiments/`` and ``<state>/trials/``
remain the authoritative source of truth. ``PlatformIndex`` maintains a derived,
reconstructible SQLite index (``<state>/platform/index.sqlite``) with structured
columns and composite indexes so ``/api/experiments``, ``/api/evaluation``, and
``/api/evaluation/experiments`` avoid O(N) filesystem scans and full-tree
``rglob`` walks on every poll.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

_SCHEMA_VERSION = 1

_DDL = """
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    name TEXT PRIMARY KEY,
    submitted_at REAL NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'done',
    trials_count INTEGER NOT NULL DEFAULT 0,
    tasks_count INTEGER NOT NULL DEFAULT 0,
    scored INTEGER NOT NULL DEFAULT 0,
    faulted INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    avg_reward REAL,
    is_terminal INTEGER NOT NULL DEFAULT 0,
    mtime_sig TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_experiments_order
    ON experiments (submitted_at DESC, name ASC);

CREATE INDEX IF NOT EXISTS idx_experiments_state
    ON experiments (state, submitted_at DESC);

CREATE TABLE IF NOT EXISTS trial_attempts (
    row_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    model_name TEXT NOT NULL,
    harness TEXT NOT NULL,
    attempt_index INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL,
    status TEXT,
    reward REAL,
    created_at TEXT NOT NULL,
    trial_dir TEXT NOT NULL,
    is_terminal INTEGER NOT NULL DEFAULT 0,
    mtime_sig TEXT NOT NULL DEFAULT '',
    row_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attempts_composite
    ON trial_attempts (experiment_id, state, model_name, harness, task_id, attempt_index);

CREATE INDEX IF NOT EXISTS idx_attempts_created
    ON trial_attempts (created_at DESC, row_id ASC);
"""


class PlatformIndex:
    """Thread-safe SQLite WAL derived index with monotonic revision tracking."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._revision = 0
        self._open_and_init()

    def _open_and_init(self) -> None:
        with self._lock:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=30.0,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA temp_store=MEMORY;")
                conn.executescript(_DDL)
                row = conn.execute(
                    "SELECT value FROM index_meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is None or int(row["value"]) != _SCHEMA_VERSION:
                    conn.execute("DELETE FROM experiments")
                    conn.execute("DELETE FROM trial_attempts")
                    conn.execute(
                        "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('schema_version', ?)",
                        (str(_SCHEMA_VERSION),),
                    )
                rev_row = conn.execute(
                    "SELECT value FROM index_meta WHERE key = 'revision'"
                ).fetchone()
                if rev_row is None:
                    self._revision = 1
                    conn.execute(
                        "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('revision', '1')"
                    )
                else:
                    self._revision = int(rev_row["value"])
                conn.commit()
                self._conn = conn
            except sqlite3.DatabaseError:
                # Derived index is corrupt: wipe and rebuild cleanly from JSON truth.
                self._close_locked()
                for suffix in ("", "-wal", "-shm"):
                    Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=30.0,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.executescript(_DDL)
                self._revision = 1
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('schema_version', ?)",
                    (str(_SCHEMA_VERSION),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('revision', '1')"
                )
                conn.commit()
                self._conn = conn

    def _close_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def bump_revision(self) -> int:
        with self._lock:
            assert self._conn is not None
            self._revision += 1
            self._conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('revision', ?)",
                (str(self._revision),),
            )
            self._conn.commit()
            return self._revision

    # -- experiment summaries ------------------------------------------------

    def get_experiment_summary(
        self, name: str, *, expected_mtime_sig: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute(
                "SELECT mtime_sig, is_terminal, summary_json FROM experiments WHERE name = ?",
                (name,),
            ).fetchone()
            if row is None:
                return None
            if expected_mtime_sig is not None and row["mtime_sig"] != expected_mtime_sig:
                return None
            return json.loads(row["summary_json"])

    def upsert_experiment_summary(
        self,
        summary: dict[str, Any],
        *,
        mtime_sig: str = "",
        bump: bool = True,
    ) -> None:
        name = str(summary["name"])
        state = str(summary.get("state") or "done")
        is_terminal = 1 if state == "done" else 0
        with self._lock:
            assert self._conn is not None
            self._conn.execute(
                """
                INSERT OR REPLACE INTO experiments (
                    name, submitted_at, state, trials_count, tasks_count,
                    scored, faulted, failed, avg_reward, is_terminal,
                    mtime_sig, summary_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    float(summary.get("submitted_at") or 0.0),
                    state,
                    int(summary.get("trials") or 0),
                    int(summary.get("tasks_count") or 0),
                    int(summary.get("scored") or 0),
                    int(summary.get("faulted") or 0),
                    int(summary.get("failed") or 0),
                    summary.get("avg_reward"),
                    is_terminal,
                    mtime_sig,
                    json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
                    time.time(),
                ),
            )
            if bump:
                self._revision += 1
                self._conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('revision', ?)",
                    (str(self._revision),),
                )
            self._conn.commit()

    def prune_missing_experiments(self, valid_names: set[str]) -> None:
        with self._lock:
            assert self._conn is not None
            existing = {
                r["name"]
                for r in self._conn.execute("SELECT name FROM experiments").fetchall()
            }
            stale = existing - valid_names
            if not stale:
                return
            for name in stale:
                self._conn.execute("DELETE FROM experiments WHERE name = ?", (name,))
            self._revision += 1
            self._conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('revision', ?)",
                (str(self._revision),),
            )
            self._conn.commit()

    def delete_experiment(self, name: str) -> None:
        with self._lock:
            assert self._conn is not None
            self._conn.execute("DELETE FROM experiments WHERE name = ?", (name,))
            self._conn.execute(
                "DELETE FROM trial_attempts WHERE experiment_id = ?", (name,)
            )
            self._revision += 1
            self._conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('revision', ?)",
                (str(self._revision),),
            )
            self._conn.commit()

    def list_experiments(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return indexed experiment summaries ordered by submitted_at DESC, name ASC."""
        with self._lock:
            assert self._conn is not None
            params: list[Any] = []
            where = ""
            if cursor:
                ts_s, sep, cname = cursor.partition("|")
                if sep:
                    try:
                        cts = float(ts_s)
                    except ValueError:
                        cts = None
                    if cts is not None:
                        where = "WHERE (submitted_at < ?) OR (submitted_at = ? AND name > ?)"
                        params.extend([cts, cts, cname])
            sql = (
                f"SELECT name, submitted_at, summary_json FROM experiments {where} "
                "ORDER BY submitted_at DESC, name ASC"
            )
            if limit is not None and limit > 0:
                sql += " LIMIT ?"
                params.append(int(limit) + 1)
            rows = self._conn.execute(sql, params).fetchall()
            next_cursor: str | None = None
            if limit is not None and limit > 0 and len(rows) > limit:
                rows = rows[:limit]
                last = rows[-1]
                next_cursor = f"{last['submitted_at']}|{last['name']}"
            return [json.loads(r["summary_json"]) for r in rows], next_cursor

    # -- trial attempts (terminal frozen cache & indexed query) --------------

    def get_cached_attempt(
        self, row_id: str, *, expected_mtime_sig: str
    ) -> dict[str, Any] | None:
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute(
                "SELECT mtime_sig, is_terminal, row_json FROM trial_attempts WHERE row_id = ?",
                (row_id,),
            ).fetchone()
            if row is None or not row["is_terminal"]:
                return None
            if row["mtime_sig"] != expected_mtime_sig:
                return None
            return json.loads(row["row_json"])

    def upsert_attempt(
        self,
        row: dict[str, Any],
        *,
        mtime_sig: str,
        is_terminal: bool,
        cache_key: str | None = None,
    ) -> None:
        vr = row.get("verifier_result") or {}
        rewards = vr.get("rewards") if isinstance(vr, dict) else None
        reward = rewards.get("lifeworld_score") if isinstance(rewards, dict) else None
        primary_key = cache_key if cache_key is not None else str(row["id"])
        with self._lock:
            assert self._conn is not None
            self._conn.execute(
                """
                INSERT OR REPLACE INTO trial_attempts (
                    row_id, experiment_id, store_id, task_id, model_name,
                    harness, attempt_index, state, status, reward,
                    created_at, trial_dir, is_terminal, mtime_sig, row_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    primary_key,
                    str(row.get("experiment_id") or ""),
                    str(row.get("store_id") or ""),
                    str(row.get("package_id") or ""),
                    str(row.get("model_name") or ""),
                    str(row.get("agent_name") or ""),
                    int(row.get("attempt_index") or 1),
                    str(row.get("state") or ""),
                    row.get("trial_status"),
                    reward if isinstance(reward, (int, float)) else None,
                    str(row.get("created_at") or ""),
                    str(row.get("trial_dir") or ""),
                    1 if is_terminal else 0,
                    mtime_sig,
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            self._conn.commit()

    def query_attempts(
        self,
        *,
        experiment_ids: list[str] | None = None,
        state: str | None = None,
        model_name: str | None = None,
        harness: str | None = None,
        task_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Query trial attempts via composite SQLite index."""
        clauses: list[str] = []
        params: list[Any] = []
        if experiment_ids:
            placeholders = ",".join("?" for _ in experiment_ids)
            clauses.append(f"experiment_id IN ({placeholders})")
            params.extend(experiment_ids)
        if state:
            clauses.append("state = ?")
            params.append(state)
        if model_name:
            clauses.append("model_name = ?")
            params.append(model_name)
        if harness:
            clauses.append("harness = ?")
            params.append(harness)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT row_json FROM trial_attempts {where} ORDER BY created_at DESC, row_id ASC"
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute(sql, params).fetchall()
            return [json.loads(r["row_json"]) for r in rows]


__all__ = ["PlatformIndex"]
