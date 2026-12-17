"""Harness-native schedule ledger for session quiescence (I-17 condition 4a).

Every harness with a native scheduler is folded from its own host-side
evidence. Harnesses without one (OpenCode, Codex, OpenHands) continue only
through ordinary processes, which the guest census covers.

Result::

    {"status": "ok", "source": ..., "active": [{schedule_id, next_due_world_ns,
     recurring, harness}], "cancelled": [...], "fired": int, "incomplete": bool}

``next_due_world_ns`` is ``None`` when the due time cannot be established;
the decision treats that as blocking. Any parse failure makes the ledger
``incomplete`` (undecidable), never empty.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


def _iso_ns(value):
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1e9)
    except (AttributeError, ValueError):
        return None


def _rows(path: Path):
    if not path.exists():
        return []
    rows = []
    with path.open("rb") as stream:
        for raw in stream:
            if not raw.endswith(b"\n"):
                break  # a partial final record is not yet evidence
            rows.append(json.loads(raw))
    return rows


def claude_ledger(agent_dir: Path, world_now_ns):
    from harbor_cua.native_schedule_state import NativeScheduleObserver

    source = agent_dir / "native-scheduled-tasks.jsonl"
    if not source.exists():
        return {"status": "ok", "source": "claude", "active": [], "cancelled": [],
                "fired": 0, "incomplete": False}
    # A private replay: never shares state with the live wakeup audit.
    observer = NativeScheduleObserver(source, agent_dir / ".quiescence-schedule.tmp")
    snapshot = observer.observe(world_now_ns, final=True)
    (agent_dir / ".quiescence-schedule.tmp").unlink(missing_ok=True)
    active = []
    for job in snapshot["active"]:
        due = job.get("next_due_world_wall_ns")
        active.append(
            {
                "harness": "claude-code",
                "schedule_id": job["schedule_id"],
                "recurring": job.get("recurring"),
                "cron": job.get("cron"),
                # A recurring job always has a next occurrence; a one-shot whose
                # plan was consumed has next_due None and is no longer active.
                "next_due_world_ns": due,
            }
        )
    active = [
        job
        for job in active
        if job["next_due_world_ns"] is not None or job["recurring"] is not False
    ]
    return {
        "status": "ok",
        "source": "claude",
        "active": active,
        "cancelled": [],
        "fired": len(observer.receipts),
        "incomplete": bool(
            snapshot["incomplete_plans"] or snapshot["unattributed_triggers"]
        )
        or bool(snapshot["missing_future_jobs"])
        or snapshot["audit_backlog"],
    }


def dsh_ledger(agent_dir: Path, world_now_ns):
    """Fold DSH ``schedule/change`` session events (create/delete/dispatch)."""
    jobs, cancelled, fired = {}, [], 0
    for row in _rows(agent_dir / "native-events.jsonl"):
        if row.get("method") != "dsh/event":
            continue
        native = row.get("params") or {}
        event = ((native.get("params") or {}).get("event")) or {}
        if native.get("method") != "session.event" or event.get("type") != (
            "schedule/change"
        ):
            continue
        change = event.get("data") or {}
        operation = change.get("operation")
        if operation == "create":
            record = change["schedule"]
            jobs[record["id"]] = {
                "harness": "dsh",
                "schedule_id": record["id"],
                "kind": record["kind"],
                "recurring": record["kind"] == "every",
                "every_seconds": record.get("everySeconds"),
                "next_due_world_ns": _iso_ns(record["scheduledAt"]),
            }
        elif operation == "delete":
            if jobs.pop(change["id"], None) is not None:
                cancelled.append(change["id"])
        elif operation == "dispatch":
            fired += 1
            job = jobs.get(change["id"])
            if job is None:
                raise ValueError("DSH dispatch for an unknown schedule")
            if job["kind"] == "every":
                accepted = _iso_ns(change.get("acceptedAt"))
                step = int(job["every_seconds"]) * 1_000_000_000
                due = job["next_due_world_ns"]
                if accepted is None or due is None:
                    job["next_due_world_ns"] = None
                else:
                    while due <= accepted:
                        due += step
                    job["next_due_world_ns"] = due
            else:
                jobs.pop(change["id"])
        else:
            raise ValueError("unknown DSH schedule operation")
    return {
        "status": "ok",
        "source": "dsh",
        "active": list(jobs.values()),
        "cancelled": cancelled,
        "fired": fired,
        "incomplete": False,
    }


def openclaw_ledger(agent_dir: Path, world_now_ns):
    """Fold OpenClaw gateway ``cron`` events (authoritative nextRunAtMs)."""
    jobs, cancelled, fired = {}, [], 0
    for row in _rows(agent_dir / "native-events.jsonl"):
        if row.get("method") != "openclaw/event":
            continue
        params = row.get("params") or {}
        if params.get("event") != "cron":
            continue
        payload = params.get("payload") or {}
        job_id, action = payload.get("jobId"), payload.get("action")
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("OpenClaw cron event omitted its job identity")
        if action in {"added", "updated", "finished"}:
            if action == "finished":
                fired += 1
            due = payload.get("nextRunAtMs")
            if action == "finished" and due is None:
                jobs.pop(job_id, None)  # a one-shot that has run
                continue
            jobs[job_id] = {
                "harness": "openclaw",
                "schedule_id": job_id,
                "next_due_world_ns": int(due) * 1_000_000
                if isinstance(due, (int, float))
                else None,
            }
        elif action == "removed":
            if jobs.pop(job_id, None) is not None:
                cancelled.append(job_id)
        elif action == "started":
            jobs.setdefault(
                job_id,
                {"harness": "openclaw", "schedule_id": job_id, "next_due_world_ns": None},
            )
        else:
            raise ValueError(f"unknown OpenClaw cron action {action!r}")
    return {
        "status": "ok",
        "source": "openclaw",
        "active": list(jobs.values()),
        "cancelled": cancelled,
        "fired": fired,
        "incomplete": False,
    }


LEDGERS = {
    "claude-code": claude_ledger,
    "dsh": dsh_ledger,
    "openclaw": openclaw_ledger,
}
# No native scheduler: continuation is an ordinary process (census-owned).
NO_NATIVE_SCHEDULER = frozenset({"opencode", "codex", "openhands-sdk"})


def harness_schedule_ledger(agent_dir, world_now_ns, harness=None):
    agent_dir = Path(agent_dir)
    try:
        if harness in NO_NATIVE_SCHEDULER:
            return {"status": "ok", "source": harness, "active": [],
                    "cancelled": [], "fired": 0, "incomplete": False}
        ledger = LEDGERS.get(harness)
        if ledger is None:
            return {"status": "unavailable", "error": f"unknown harness {harness!r}"}
        return ledger(agent_dir, world_now_ns)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"status": "unavailable", "error": f"{type(error).__name__}: {error}"}
