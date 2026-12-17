"""Last real activity of a running Trial, read from its evidence directory.

The catalog's ``last_activity_at`` used to change only on lease/start/terminal
transitions, so a 6-hour agent run looked frozen. Activity is taken as the
latest of three content-bearing signals:

* the last native agent event (``agent/native-events.jsonl`` grows);
* the last completed model request (``completed_requests`` in
  ``model-usage.json`` increases -- the file itself is rewritten every few
  seconds, so its mtime is not activity);
* the last evidence write seen in the Trial directory, ignoring files the
  controller rewrites on a timer (heartbeats, clocks, lifecycle).

Reads are cheap stats plus one small JSON file; callers throttle catalog writes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

# Rewritten periodically whether or not anything happened.
_HEARTBEAT_FILES = frozenset(
    {
        "model-usage.json",
        "world-clock.json",
        "world-money.json",
        "lifecycle.json",
        "native-carrier.json",
        ".archive.lock",
    }
)
_HEARTBEAT_DIRS = frozenset({"native-runtime-logs", "native-runtime-terminal"})


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


class ActivityTracker:
    """Remembers when the model request count last increased."""

    def __init__(self, trial_dir: Path) -> None:
        self.trial_dir = Path(trial_dir)
        self._completed: int | None = None
        self._model_at: float | None = None

    def _model_activity(self, now: float) -> float | None:
        try:
            usage = json.loads((self.trial_dir / "model-usage.json").read_text())
            completed = int(usage.get("completed_requests") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            return self._model_at
        if self._completed is None:
            # First observation: the usage file's mtime bounds the last completion.
            self._completed = completed
            if completed:
                self._model_at = _mtime(self.trial_dir / "model-usage.json")
        elif completed > self._completed:
            self._completed = completed
            self._model_at = now
        return self._model_at

    def _evidence_activity(self) -> float | None:
        latest = None
        try:
            entries = list(self.trial_dir.iterdir())
        except OSError:
            return None
        for entry in entries:
            if entry.name in _HEARTBEAT_FILES or entry.name in _HEARTBEAT_DIRS:
                continue
            # Directory mtimes move with any create/rename inside them
            # (including controller housekeeping); only file writes count.
            if not entry.is_file():
                continue
            value = _mtime(entry)
            if value is not None and (latest is None or value > latest):
                latest = value
        return latest

    def last_activity(self, now: float | None = None) -> datetime | None:
        now = datetime.now(UTC).timestamp() if now is None else now
        candidates = [
            _mtime(self.trial_dir / "agent" / "native-events.jsonl"),
            self._model_activity(now),
            self._evidence_activity(),
        ]
        values = [v for v in candidates if v is not None]
        if not values:
            return None
        return datetime.fromtimestamp(min(max(values), now), UTC)
