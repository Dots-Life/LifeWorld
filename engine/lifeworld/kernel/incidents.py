"""Fail-stop lifecycle and structured incident diagnostics for the World Kernel."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any


_LOGGER = logging.getLogger("lifeworld.kernel.incident")


class WorldFaultedError(RuntimeError):
    """Raised internally when a World instance can no longer be trusted."""

    def __init__(self, incident_id: str):
        self.incident_id = incident_id
        super().__init__(f"world engine faulted; incident={incident_id}")


class IncidentJournal:
    """Non-authoritative diagnostics for failed commit attempts.

    Incident records are deliberately separate from the Event Journal: failed
    attempts are evidence about an engine defect, not facts that happened in
    the simulated world.
    """

    schema_id = "lifeworld.incidents"

    def __init__(self) -> None:
        self._records: list[dict[str, Any]] = []
        self.directory: Path | None = None

    @property
    def next_id(self):
        return f"incident-{len(self._records):06d}"

    def record(
        self,
        *,
        code: str,
        phase: str,
        message: str,
        world_sec: int,
        last_commit_seq: int,
        seed: int,
        request_id: str = "",
        commands: list[dict[str, Any]] | None = None,
        staged_events: list[dict[str, Any]] | None = None,
        details: dict[str, Any] | None = None,
        traceback_text: str = "",
        committed_journal: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        incident_id = f"incident-{len(self._records):06d}"
        value = {
            "schema_id": self.schema_id,
            "incident_id": incident_id,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "code": str(code),
            "phase": str(phase),
            "message": str(message),
            "world_sec": int(world_sec),
            "last_successful_commit_seq": int(last_commit_seq),
            "seed": int(seed),
            "request_id": str(request_id),
            "commands": deepcopy(commands or []),
            "staged_events": deepcopy(staged_events or []),
            "details": deepcopy(details or {}),
            "traceback": str(traceback_text),
        }
        self._records.append(value)
        if self.directory is not None:
            from lifeworld.core.storage import save_json

            path = self.directory / (incident_id + ".json")
            try:
                save_json({**value, "committed_journal": committed_journal}, path)
                value["diagnostic_file"] = str(path)
            except (OSError, ValueError, TypeError) as error:
                value["diagnostic_write_error"] = str(error)
        _LOGGER.critical(
            "WORLD_ENGINE_FAULT %s",
            json.dumps(
                {
                    k: v
                    for k, v in value.items()
                    if k not in {"staged_events", "commands"}
                }
                if "diagnostic_file" in value
                else value,
                ensure_ascii=False,
                sort_keys=True,
                default=repr,
            ),
        )
        return deepcopy(value)

    @property
    def latest(self) -> dict[str, Any] | None:
        return deepcopy(self._records[-1]) if self._records else None

    def records(self) -> tuple[dict[str, Any], ...]:
        return tuple(deepcopy(self._records))
